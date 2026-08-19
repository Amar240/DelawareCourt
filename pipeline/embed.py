"""Stage 2a: embed the rebuilt corpus and write a row-aligned vector store.

Mirrors the guarantees ingest/embedder.py + ingest/store.py already enforce, because
the output has to be a drop-in for the running system:

  - model discovered at runtime; must be ACTIVE *and* ON_DEMAND invocable
    (a model that only supports INFERENCE_PROFILE cannot be called by bare modelId,
     so it is not "available" to this caller even though Bedrock lists it)
  - bounded concurrency, per-request backoff on throttling only
  - NO rate limit on AWS calls (the 1 req/s courtesy limit is for the court host only)
  - corpus line i <-> vectors row i, enforced on write AND re-verified on read
  - a chunk whose embedding failed is dropped from BOTH artifacts together
  - >50% failure aborts rather than publishing a half-embedded corpus

Usage: python3 embed_build.py <corpus.jsonl> <vectors.npy> [concurrency]
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import boto3
import numpy as np
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

REGION = os.environ.get("AWS_REGION", "us-west-2")
CONCURRENCY = 8
MAX_RETRIES = 3
BACKOFF = 2
ABORT_RATIO = 0.5
DTYPE = np.float32

THROTTLE = frozenset({
    "ThrottlingException", "Throttling", "ThrottledException",
    "TooManyRequestsException", "RequestThrottled", "RequestThrottledException",
    "ProvisionedThroughputExceededException", "SlowDown",
})

_client = None
_lock = threading.Lock()


class EmbeddingError(RuntimeError):
    pass


def runtime():
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                _client = boto3.client(
                    "bedrock-runtime", region_name=REGION,
                    # botocore retries OFF: our 2/4/8 schedule must be the only one.
                    config=Config(retries={"max_attempts": 1, "mode": "standard"}),
                )
    return _client


def discover_model() -> str:
    # An explicit choice beats discovery order. Bedrock lists titan-embed-g1-text-02
    # before titan-embed-text-v2:0, so plain "first ACTIVE + ON_DEMAND" lands on the
    # 2023 model purely by alphabetical accident -- which is how the existing corpus
    # ended up on g1. Honour EMBED_MODEL when set, and match the KB's model exactly.
    forced = os.environ.get("EMBED_MODEL")
    if forced:
        print(f"[embed] using {forced} in {REGION} (explicit, matches the Bedrock KB)")
        return forced
    c = boto3.client("bedrock", region_name=REGION)
    resp = c.list_foundation_models(byOutputModality="EMBEDDING")
    active = [
        m for m in resp.get("modelSummaries", [])
        if (m.get("modelLifecycle") or {}).get("status") == "ACTIVE"
        and "ON_DEMAND" in (m.get("inferenceTypesSupported") or [])
        and m.get("modelId")
    ]
    if not active:
        raise SystemExit(
            f"FATAL: no ACTIVE + ON_DEMAND embedding model enabled in {REGION}. "
            f"Bedrock listed {len(resp.get('modelSummaries', []))}."
        )
    print(f"[embed] candidates: {[m['modelId'] for m in active]}")
    chosen = active[0]["modelId"]
    print(f"[embed] using {chosen} in {REGION}")
    return chosen


def _is_throttle(exc) -> bool:
    r = getattr(exc, "response", None) or {}
    if (r.get("Error") or {}).get("Code") in THROTTLE:
        return True
    return (r.get("ResponseMetadata") or {}).get("HTTPStatusCode") == 429


def _vector_from(payload: dict, model_id: str):
    v = payload.get("embedding")
    if v is None:
        v = payload.get("embeddings")
        if isinstance(v, dict):
            for k in ("float", "int8", "uint8", "binary", "ubinary"):
                if k in v:
                    v = v[k]
                    break
        if isinstance(v, list) and v and isinstance(v[0], list):
            v = v[0]
    if not isinstance(v, list) or not v:
        raise EmbeddingError(f"{model_id}: no usable embedding; keys={sorted(payload)}")
    return [float(x) for x in v]


def embed_one(text: str, model_id: str):
    if not text or not text.strip():
        raise EmbeddingError("refusing to embed empty text")
    body = json.dumps({"inputText": text})
    attempts = MAX_RETRIES + 1
    last = None
    for i in range(attempts):
        try:
            r = runtime().invoke_model(
                modelId=model_id, body=body,
                accept="application/json", contentType="application/json",
            )
        except ClientError as e:
            if not _is_throttle(e):
                raise EmbeddingError(f"Bedrock rejected request to {model_id}: {e}") from e
            last = e
            if i < attempts - 1:
                time.sleep(BACKOFF ** (i + 1))
            continue
        except BotoCoreError as e:
            raise EmbeddingError(f"could not reach Bedrock in {REGION}: {e}") from e
        return _vector_from(json.loads(r["body"].read()), model_id)
    raise EmbeddingError(f"throttled on all {attempts} attempts: {last}")


def main():
    corpus_path = sys.argv[1]
    vectors_path = sys.argv[2]
    workers = int(sys.argv[3]) if len(sys.argv) > 3 else CONCURRENCY

    chunks = [json.loads(l) for l in open(corpus_path, encoding="utf-8") if l.strip()]
    print(f"[embed] {len(chunks)} chunks from {corpus_path}")

    ident = boto3.client("sts", region_name=REGION).get_caller_identity()
    print(f"[embed] identity: {ident['Arn']}")

    model_id = discover_model()
    workers = max(1, min(workers, len(chunks)))
    vectors = [None] * len(chunks)
    failures = []

    t0 = time.monotonic()
    print(f"[embed] embedding with {workers} in flight...")
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="embed") as pool:
        futs = {pool.submit(embed_one, c["text"], model_id): i for i, c in enumerate(chunks)}
        done = 0
        for fut in as_completed(futs):
            i = futs[fut]
            try:
                vectors[i] = fut.result()
            except Exception as e:
                failures.append((chunks[i]["chunk_id"], str(e)[:160]))
                print(f"  FAIL {chunks[i]['chunk_id']}: {str(e)[:120]}")
            done += 1
            if done % 100 == 0:
                print(f"  {done}/{len(chunks)}  ({time.monotonic()-t0:.0f}s)", flush=True)

    n_fail = len(failures)
    if n_fail > ABORT_RATIO * len(chunks):
        raise SystemExit(
            f"FATAL: {n_fail}/{len(chunks)} chunks failed to embed "
            f"({n_fail/len(chunks):.0%}), above the {ABORT_RATIO:.0%} abort threshold. "
            f"Nothing written."
        )

    # Drop failed pairs from BOTH artifacts together -- this is what makes row
    # alignment structural rather than something each caller must remember.
    kept_chunks, kept_vecs = [], []
    for c, v in zip(chunks, vectors):
        if v is not None:
            kept_chunks.append(c)
            kept_vecs.append(v)

    widths = {len(v) for v in kept_vecs}
    if len(widths) != 1:
        raise SystemExit(f"FATAL: ragged embeddings, dims={sorted(widths)}")
    dim = widths.pop()

    matrix = np.asarray(kept_vecs, dtype=DTYPE)
    with open(corpus_path, "w", encoding="utf-8", newline="\n") as fh:
        for c in kept_chunks:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")
    with open(vectors_path, "wb") as fh:
        np.save(fh, matrix, allow_pickle=False)

    # Post-condition: re-read from disk. The writers keep them in step by
    # construction, but the guarantee is about the bytes, not the intent.
    reread = sum(1 for l in open(corpus_path, encoding="utf-8") if l.strip())
    with open(vectors_path, "rb") as fh:
        rows = int(np.load(fh, allow_pickle=False).shape[0])
    if reread != rows:
        raise SystemExit(f"FATAL: row mismatch on disk: corpus={reread} vectors={rows}")

    print(f"\n[embed] OK  {reread} chunks <-> {rows} vectors, dim={dim}, "
          f"{n_fail} failed, {time.monotonic()-t0:.0f}s")
    print(f"[embed] wrote {corpus_path} and {vectors_path}")

    json.dump(
        {"model_id": model_id, "region": REGION, "chunks": reread, "dim": dim,
         "failures": n_fail, "failure_detail": failures[:20],
         "seconds": round(time.monotonic() - t0, 1)},
        open(os.path.join(os.path.dirname(os.path.abspath(vectors_path)) or ".", "embed_report.json"), "w"),
        indent=2,
    )


if __name__ == "__main__":
    main()

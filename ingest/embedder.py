"""Bedrock integration: discover an active, on-demand-invocable embedding model at runtime and embed chunks concurrently with per-request backoff."""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .config import (
    AWS_REGION,
    AWS_TAG,
    EMBED_BACKOFF_BASE,
    EMBED_CONCURRENCY,
    EMBED_FAILURE_ABORT_RATIO,
    EMBED_MAX_RETRIES,
    PREFERRED_EMBEDDING_MODEL_ID,
)
from .models import Chunk, RunContext

# Bedrock reports lifecycle state per model; only ACTIVE models are usable.
# LEGACY models still list but are on a deprecation path, so they are skipped.
_ACTIVE_STATUS = "ACTIVE"

# `list_foundation_models` filter value for models that emit vectors rather than text.
_EMBEDDING_MODALITY = "EMBEDDING"

# The inference type this module's `invoke_model` call actually uses: a bare
# `modelId` against the data plane. A model whose only supported type is
# `INFERENCE_PROFILE` must be invoked through an inference-profile ARN instead, so
# passing its model id straight to `invoke_model` fails on every request — which
# looks like a total embedding outage rather than a discovery mistake.
# In this account that model is cohere.embed-v4:0, which additionally sits behind
# an account policy denying InvokeModel; it is first in the EMBEDDING list, so
# without this condition it is exactly what discovery would return.
_ON_DEMAND_INFERENCE = "ON_DEMAND"

# The tag every taggable AWS resource this pipeline touches must carry (Req 22.1),
# converted from the `{"team": "402"}` config mapping to the key/value list shape
# the Bedrock `tag_resource` API expects.
_TAG_LIST = [{"key": key, "value": value} for key, value in AWS_TAG.items()]

# Model id resolved by the most recent `discover_model()` call, or None before the
# embedding phase runs. Recorded here so the Run_Report can name the model that
# actually produced the vectors (Req 14.2) without the id being threaded through
# every intervening phase.
_resolved_model_id: str | None = None

# Bedrock error codes that all mean "you are sending too fast, try again later".
# The exact code string varies by model provider and SDK version, so throttling is
# detected by membership in this set *or* by an HTTP 429 status on the response —
# either signal triggers the backoff required by Req 15.2.
_THROTTLE_ERROR_CODES = frozenset(
    {
        "ThrottlingException",
        "Throttling",
        "ThrottledException",
        "TooManyRequestsException",
        "RequestThrottled",
        "RequestThrottledException",
        "ProvisionedThroughputExceededException",
        "SlowDown",
    }
)

_TOO_MANY_REQUESTS = 429

# One `bedrock-runtime` client shared by every embedding request. botocore clients
# are safe to *call* from multiple threads, but building one is not, so creation is
# guarded by a lock and happens once. `embed_all` (task 8.3) can therefore hand the
# same client to every worker instead of paying client construction per chunk.
_runtime_client = None
_runtime_client_lock = threading.Lock()


class EmbeddingError(RuntimeError):
    """One chunk could not be embedded.

    Raised rather than exiting, because a single failed chunk is recoverable: the
    caller records it in the Run_Report and continues with the remaining chunks
    (Req 15.3). Only an aggregate failure rate above `EMBED_FAILURE_ABORT_RATIO`
    ends the run, and that decision belongs to `embed_all`, not here.
    """


def _fatal(message: str) -> None:
    """Print a descriptive message to stderr and exit non-zero.

    The embedder's fatal cases are structural: no embedding model is enabled for
    the account (Req 14.3), or a required tag could not be applied (Req 22.2).
    Per-chunk embedding failures are not fatal — those are recorded in
    `RunContext` and the run continues (Req 15.3).
    """
    print(f"FATAL [embed]: {message}", file=sys.stderr)
    raise SystemExit(1)


def bedrock_client(region_name: str = AWS_REGION):
    """Build the Bedrock control-plane client used for model discovery.

    Credentials are never passed in. boto3 resolves them ambiently from the
    environment, an IAM role, or an AWS profile, so no secret ever appears in
    this source tree (Req 23.1, 23.2).
    """
    return boto3.client("bedrock", region_name=region_name)


def bedrock_runtime_client(region_name: str = AWS_REGION):
    """Build the Bedrock data-plane client used to invoke the embedding model.

    Separate from `bedrock_client()`: discovery talks to the `bedrock` control
    plane, invocation talks to `bedrock-runtime`. Credentials are resolved
    ambiently here too (Req 23.1, 23.2).

    Retries are disabled at the botocore layer (`max_attempts=1`). botocore's
    default retry mode would otherwise retry throttled calls with its own timing,
    which would sit underneath — and silently multiply — the 2/4/8 s schedule
    Req 15.2 specifies. With it off, `embed_one_with_backoff` is the only retry
    policy in play, so the observable backoff is exactly the one required.
    """
    return boto3.client(
        "bedrock-runtime",
        region_name=region_name,
        config=Config(retries={"max_attempts": 1, "mode": "standard"}),
    )


def runtime_client():
    """The shared `bedrock-runtime` client, built on first use.

    Lazy so that importing this module never touches AWS, and shared so that a
    pool of embedding workers does not each construct a client.
    """
    global _runtime_client

    if _runtime_client is None:
        with _runtime_client_lock:
            if _runtime_client is None:
                _runtime_client = bedrock_runtime_client()
    return _runtime_client


def tag_aws_resource(client, resource_arn: str) -> None:
    """Apply `team=402` to a taggable AWS resource, or exit non-zero.

    Tagging is treated as part of the operation it belongs to, not a follow-up
    nicety: if the tag cannot be written the resource must not be used, so this
    blocks and exits rather than proceeding untagged (Req 22.2).

    Model discovery itself has nothing to tag — `list_foundation_models` is a
    read-only call against AWS-owned foundation models, which are not taggable
    resources and are not created by this pipeline. This helper exists for the
    resources the embedder does own, and keeps the fatal-on-failure rule in one
    place so later phases cannot accidentally skip it.
    """
    try:
        client.tag_resource(resourceARN=resource_arn, tags=_TAG_LIST)
    except (ClientError, BotoCoreError) as exc:
        _fatal(
            f"could not apply required tag {AWS_TAG} to {resource_arn!r}: {exc}. "
            f"Refusing to continue with an untagged resource."
        )


def resolved_model_id() -> str | None:
    """The model id chosen by the last `discover_model()` call, or None.

    Read by the reporter to populate `RunStats.embedding_model` (Req 14.2).
    """
    return _resolved_model_id


# Expected result in us-west-2 on this account today: an amazon.titan-embed-text
# g1 model — Bedrock's ordering puts g1 ahead of v2 here, so the run lands on g1
# rather than the v2 model one might assume. This comment documents the expected
# outcome of discovery, nothing more: it is not a default, a fallback, an ordering
# preference, or an assertion, and the value is never read by the code below.
def discover_model(client=None) -> str:
    """Find the first active, on-demand-invocable embedding model (Req 14.1).

    Queries Bedrock in `AWS_REGION` for models whose output modality is
    EMBEDDING, keeps the ones that are both ACTIVE and support `ON_DEMAND`
    inference, and returns the first — the account's own model ordering decides,
    so a region or account with a different set of models enabled still works. No
    model id is hardcoded anywhere in this module; the id is whatever Bedrock
    reports.

    **Why the ON_DEMAND condition.** `list_foundation_models` describes the
    Bedrock *catalogue*, not what this caller can invoke: it happily lists models
    that are ACTIVE and yet unusable from here. Some newer embedding models
    support only `INFERENCE_PROFILE` inference, meaning they must be invoked
    through an inference-profile ARN; handing their bare model id to
    `invoke_model` — which is what this module does — is rejected on every single
    request. Req 14.1/14.2 ask for a model that is *enabled and available*, and a
    model that cannot be invoked by bare model id is not available to this
    caller, so it is not a candidate. Without this filter, discovery "succeeds",
    every chunk then fails, and the run dies on the >50% abort in `embed_all`
    with a per-request error that points nowhere near the real cause.

    The chosen id is recorded for the Run_Report (Req 14.2). If the account has
    no embedding model that is both active and on-demand invocable, or Bedrock
    cannot be reached at all, the run exits non-zero with a descriptive message
    (Req 14.3) — there is no fallback, since every downstream artifact depends on
    vectors.

    `client` is injectable for testing; when omitted a real client is built.
    """
    global _resolved_model_id

    if client is None:
        client = bedrock_client()

    try:
        response = client.list_foundation_models(byOutputModality=_EMBEDDING_MODALITY)
    except ClientError as exc:
        _fatal(
            f"Bedrock rejected the embedding-model lookup in {AWS_REGION}: {exc}. "
            f"Check that the caller may call bedrock:ListFoundationModels and that "
            f"credentials resolve for this region."
        )
    except BotoCoreError as exc:
        _fatal(
            f"could not reach Bedrock in {AWS_REGION} to list embedding models: {exc}. "
            f"Credentials are resolved ambiently, so verify the environment, IAM "
            f"role, or AWS profile in use."
        )

    summaries = response.get("modelSummaries") or []

    active = [
        summary
        for summary in summaries
        if (summary.get("modelLifecycle") or {}).get("status") == _ACTIVE_STATUS
        and _ON_DEMAND_INFERENCE in (summary.get("inferenceTypesSupported") or [])
        and summary.get("modelId")
    ]

    if not active:
        _fatal(
            f"no usable embedding model is enabled for this account in "
            f"{AWS_REGION}. Bedrock returned {len(summaries)} embedding model(s), "
            f"none of them both {_ACTIVE_STATUS} and invocable with "
            f"{_ON_DEMAND_INFERENCE} inference. A model that supports only "
            f"INFERENCE_PROFILE inference has to be called through an "
            f"inference-profile ARN and cannot be invoked by bare model id, so it "
            f"does not count as available here. Request access to an on-demand "
            f"embedding model (for example a Titan Text Embeddings model) in the "
            f"Bedrock console, then re-run."
        )

    # A pinned preference wins over catalogue order, but only if this account can
    # actually invoke it — the pin narrows a choice, it never widens one. Every
    # filter above still applies, so a pinned model that is LEGACY, absent, or
    # INFERENCE_PROFILE-only is simply not in `active` and is ignored here.
    #
    # Without this, selection is `active[0]`: whichever model Bedrock happens to
    # list first. That is how this corpus came to be embedded with the 2023 g1
    # model rather than Titan v2 — an ordering accident, not a decision. Pinning
    # also keeps retrieval reproducible if AWS reorders the catalogue.
    model_id = None
    if PREFERRED_EMBEDDING_MODEL_ID:
        for summary in active:
            if summary["modelId"] == PREFERRED_EMBEDDING_MODEL_ID:
                model_id = summary["modelId"]
                break
        else:
            print(
                f"[embed] pinned model {PREFERRED_EMBEDDING_MODEL_ID!r} is not "
                f"invocable in this account; falling back to discovery order.",
                file=sys.stderr,
            )

    if model_id is None:
        model_id = active[0]["modelId"]

    _resolved_model_id = model_id
    print(f"[embed] using embedding model {model_id} in {AWS_REGION}")
    return model_id


def _is_throttle(exc: ClientError) -> bool:
    """True when a Bedrock error is a throttle and the call is worth repeating.

    Checks the error code against `_THROTTLE_ERROR_CODES` and, independently, the
    HTTP status for 429. Both are checked because the two do not always travel
    together: some responses carry a 429 with a provider-specific code, and some
    carry `ThrottlingException` with a 400. Either one means "retry" (Req 15.2).
    """
    response = getattr(exc, "response", None) or {}
    code = (response.get("Error") or {}).get("Code")
    if code in _THROTTLE_ERROR_CODES:
        return True
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return status == _TOO_MANY_REQUESTS


def _vector_from_payload(payload: dict, model_id: str) -> list[float]:
    """Pull the embedding out of a decoded `invoke_model` response body.

    The request body this module sends — `{"inputText": text}` — and the
    `"embedding"` response key are the Titan text-embedding contract, which is
    what discovery lands on in this account today. But `discover_model()`
    deliberately hardcodes no model id, so the id can change under us without
    this module being edited, and other providers word the response differently:
    Cohere returns `"embeddings"` holding a *list* of vectors (one per input), and
    its v3 models can nest that under an embedding-type key such as `"float"`.

    So the shape is unwrapped defensively — single vector, list of vectors, or
    dict of typed vector lists — and anything else raises `EmbeddingError` naming
    the keys that were actually present, so a model swap surfaces as one readable
    message instead of a `KeyError` per chunk. Note this only covers the response
    side: a provider that also renames the *request* field would need a real
    per-provider request adapter, which is out of scope until a second model is
    actually in use.
    """
    vector = payload.get("embedding")

    if vector is None:
        vector = payload.get("embeddings")
        # Cohere v3: {"embeddings": {"float": [[...]]}} — prefer float32-style output.
        if isinstance(vector, dict):
            for key in ("float", "int8", "uint8", "binary", "ubinary"):
                if key in vector:
                    vector = vector[key]
                    break
        # Batch shape: a list of vectors for a list of inputs. We send one input,
        # so the first row is ours.
        if isinstance(vector, list) and vector and isinstance(vector[0], list):
            vector = vector[0]

    if not isinstance(vector, list) or not vector:
        raise EmbeddingError(
            f"model {model_id!r} returned no usable embedding; response keys were "
            f"{sorted(payload)}. Expected an 'embedding' or 'embeddings' key holding "
            f"a non-empty list of numbers."
        )

    try:
        return [float(value) for value in vector]
    except (TypeError, ValueError) as exc:
        raise EmbeddingError(
            f"model {model_id!r} returned an embedding with non-numeric values: {exc}."
        ) from exc


def embed_one_with_backoff(
    text: str,
    model_id: str,
    client=None,
    max_retries: int = EMBED_MAX_RETRIES,
) -> list[float]:
    """Embed one chunk of text, retrying only when Bedrock throttles us.

    Makes a single `bedrock-runtime` `invoke_model` call per attempt and returns
    the vector as a `list[float]`.

    Retry policy (Req 15.2): on HTTP 429 or a throttling error code, sleep 2 s,
    then 4 s, then 8 s (`EMBED_BACKOFF_BASE ** n`), for up to `max_retries`
    retries — 4 attempts total by default. No sleep follows the final attempt,
    which would only delay a result nobody is waiting on. The sleep happens in the
    calling thread, so when `embed_all` runs this inside a worker pool a throttled
    request holds up nothing but its own worker; the other in-flight requests keep
    going. There is no shared lock, semaphore, or global backoff clock in this
    function, which is what makes that true.

    **No rate limiter here.** The 1.0 s courtesy interval lives in `fetcher.py`
    and is scoped to `courts.delaware.gov`; it must never be applied to AWS calls
    (Req 3.2). Nothing in this module imports it.

    Any other error — validation, access denied, an unreachable endpoint, a model
    that has gone away — is not retried. Repeating a settled failure just burns
    14 s per chunk to reach the same answer, so it fails fast as `EmbeddingError`
    and the caller records it and moves on (Req 15.3).

    `client` is injectable for testing and so `embed_all` can share one client
    across workers; when omitted the shared module client is used.
    """
    if not text or not text.strip():
        raise EmbeddingError(
            "refusing to embed empty text: Bedrock rejects a blank inputText, and a "
            "blank chunk should not have reached the embedder."
        )

    if client is None:
        client = runtime_client()

    body = json.dumps({"inputText": text})
    attempts = max_retries + 1
    last_throttle: ClientError | None = None

    for attempt in range(attempts):
        try:
            response = client.invoke_model(
                modelId=model_id,
                body=body,
                accept="application/json",
                contentType="application/json",
            )
        except ClientError as exc:
            if not _is_throttle(exc):
                raise EmbeddingError(
                    f"Bedrock rejected an embedding request to {model_id!r}: {exc}. "
                    f"Not retried — this failure will not change on a repeat."
                ) from exc

            last_throttle = exc
            if attempt < attempts - 1:
                # Per-request, in-thread backoff: 2s, 4s, 8s.
                time.sleep(EMBED_BACKOFF_BASE ** (attempt + 1))
            continue
        except BotoCoreError as exc:
            raise EmbeddingError(
                f"could not reach Bedrock in {AWS_REGION} to embed a chunk with "
                f"{model_id!r}: {exc}."
            ) from exc

        try:
            payload = json.loads(response["body"].read())
        except (KeyError, AttributeError, ValueError, TypeError) as exc:
            raise EmbeddingError(
                f"could not decode the embedding response from {model_id!r}: {exc}."
            ) from exc

        return _vector_from_payload(payload, model_id)

    raise EmbeddingError(
        f"Bedrock throttled all {attempts} attempts to embed a chunk with "
        f"{model_id!r}; last error: {last_throttle}."
    )


def _record_embedding_failure(
    ctx: RunContext | None,
    chunk_id: str,
    reason: str,
) -> None:
    """Note one chunk that never embedded, without ever raising (Req 15.3, 15.4).

    The whole body is guarded: Req 15.4 says a failure to *record* a failure must
    not stop the remaining chunks, so bookkeeping can never be the thing that
    ends the run. `ctx` may legitimately be None (a caller that does not want a
    Run_Report entry), and even a `ctx` whose `embedding_failures` has been
    replaced with something unappendable degrades to a stderr line.

    The recorded entry is `(chunk_id, reason)` per `RunContext`. Note the *count*
    that drives the abort decision in `embed_all` is tracked separately from this
    list, so a swallowed recording error cannot quietly lower the failure rate.

    Called from the thread collecting results, not from the workers, so no lock
    is needed around the append.
    """
    print(f"[embed] chunk {chunk_id} failed to embed: {reason}", file=sys.stderr)

    if ctx is None:
        return

    try:
        ctx.embedding_failures.append((chunk_id, reason))
    except Exception as exc:  # noqa: BLE001 - recording must never be fatal (Req 15.4)
        print(
            f"[embed] could not record the embedding failure for chunk {chunk_id} "
            f"in the run context: {exc}. Continuing with the remaining chunks.",
            file=sys.stderr,
        )


def embed_all(
    chunks: list[Chunk],
    model_id: str,
    concurrency: int = EMBED_CONCURRENCY,
    ctx: RunContext | None = None,
    client=None,
) -> list[list[float] | None]:
    """Embed every chunk through a bounded worker pool, preserving input order.

    Returns one slot per input chunk, in input order: the vector, or None for a
    chunk that failed after all its retries. **The returned list is always the
    same length as `chunks` and positionally aligned with it** — that is the
    contract `store.write_corpus`/`write_vectors` rely on to keep `corpus.jsonl`
    line *i* matched to `vectors.npy` row *i* (Req 17.3). Order is guaranteed by
    writing each result into its submission index rather than appending as
    futures complete, so completion order is irrelevant.

    Concurrency (Req 15.1): up to `concurrency` requests in flight, default
    `EMBED_CONCURRENCY` (8), overridable per call — `__main__` passes
    `--embed-concurrency N` straight through. The pool is capped at
    `len(chunks)` so a short run does not spin up idle threads. Retry and backoff
    are entirely `embed_one_with_backoff`'s business and happen inside the worker
    thread (Req 15.2), so a throttled chunk stalls only its own worker. No rate
    limiter is involved anywhere on this path (Req 3.2).

    Failure handling (Req 15.3): a chunk that exhausts its retries leaves a None
    slot and an entry in `ctx.embedding_failures`, and the remaining chunks keep
    going. A failure while *recording* that is swallowed too (Req 15.4).

    Abort (Req 15.5): when more than `EMBED_FAILURE_ABORT_RATIO` (50%) of chunks
    fail, the run exits non-zero — at that point the corpus would be less than
    half embedded, which is not a knowledge base worth publishing. Exactly 50%
    does not abort; the requirement says *more than*.

    `client` is injectable for testing; when omitted every worker shares the one
    module-level `bedrock-runtime` client, which is built here (once, before any
    work is submitted) rather than raced for by 8 threads on first use.
    """
    if not chunks:
        # No chunks means nothing to embed and, deliberately, no AWS client built.
        return []

    try:
        workers = int(concurrency)
    except (TypeError, ValueError):
        workers = EMBED_CONCURRENCY
    if workers < 1:
        print(
            f"[embed] concurrency {concurrency!r} is not usable; falling back to "
            f"{EMBED_CONCURRENCY}.",
            file=sys.stderr,
        )
        workers = EMBED_CONCURRENCY
    workers = min(workers, len(chunks))

    if client is None:
        client = runtime_client()

    vectors: list[list[float] | None] = [None] * len(chunks)
    # Counted independently of `ctx.embedding_failures` so the abort ratio holds
    # even if recording a failure was itself swallowed (Req 15.4 vs 15.5).
    failure_count = 0

    print(
        f"[embed] embedding {len(chunks)} chunk(s) with {model_id} "
        f"({workers} request(s) in flight)"
    )

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="embed") as pool:
        futures = {
            pool.submit(embed_one_with_backoff, chunk.text, model_id, client): index
            for index, chunk in enumerate(chunks)
        }

        for future in as_completed(futures):
            index = futures[future]
            try:
                vectors[index] = future.result()
                continue
            except EmbeddingError as exc:
                reason = str(exc)
            except Exception as exc:  # noqa: BLE001 - one bad chunk must not end the run
                # Anything the worker did not anticipate (a malformed Chunk, a
                # botocore edge case) is still just one chunk's problem.
                reason = f"unexpected {type(exc).__name__}: {exc}"

            failure_count += 1
            _record_embedding_failure(
                ctx, getattr(chunks[index], "chunk_id", f"index-{index}"), reason
            )

    if failure_count > EMBED_FAILURE_ABORT_RATIO * len(chunks):
        _fatal(
            f"{failure_count} of {len(chunks)} chunks failed to embed with "
            f"{model_id!r} "
            f"({failure_count / len(chunks):.0%}), above the "
            f"{EMBED_FAILURE_ABORT_RATIO:.0%} abort threshold. "
            f"The corpus would be less than half embedded, so no artifacts were "
            f"written. Check Bedrock model access and throttling limits in "
            f"{AWS_REGION}, then re-run."
        )

    embedded = len(chunks) - failure_count
    print(f"[embed] embedded {embedded}/{len(chunks)} chunk(s), {failure_count} failed")
    return vectors

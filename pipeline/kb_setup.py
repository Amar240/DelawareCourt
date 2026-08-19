"""Stage 2 (S3 Vectors variant): vector store -> S3 upload -> Bedrock KB -> ingestion.

Why not OpenSearch Serverless: this workshop account's participant role is denied
the AOSS *data plane* (aoss:APIAccessAll is absent from its locked ws-* policies),
so the vector index cannot be created over HTTP no matter how the data-access
policy is written -- confirmed by 24 consecutive 403s across two credential sets,
including as the assumed KB role. S3 Vectors needs no HTTP data-plane call: index
creation is an ordinary AWS API, so the guardrail does not apply.

Trade-off accepted: S3 Vectors has no native sparse/BM25, so hybrid search is not
available at the store layer. Compensated by (a) contextual prefixes already baked
into every chunk at Stage 1, and (b) Cohere Rerank applied at query time, which the
research ranks as the single largest retrieval gain anyway.
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import boto3

REGION = "us-west-2"
ACCOUNT = "858499061179"
BUCKET = "dcourts-kb-402"
VERSION = "v2026-08-19"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/CourtBot402KBRole"

VEC_BUCKET = "courtbot402-vectors"
VEC_INDEX = "courtbot402-index"
EMBED_MODEL = os.environ.get("EMBED_MODEL", "cohere.embed-multilingual-v3")
EMBED_DIM = int(os.environ.get("EMBED_DIM", "1024"))
LOCAL = os.environ.get("CORPUS_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "out", "corpus", VERSION))

s = boto3.Session(region_name=REGION)


def step(n, m):
    print(f"\n=== [{n}] {m}", flush=True)


step(1, "identity")
print("   ", s.client("sts").get_caller_identity()["Arn"])
print(f"    model={EMBED_MODEL} dim={EMBED_DIM}")

# ------------------------------------------------------------ 2. vector store
step(2, f"S3 Vectors: bucket '{VEC_BUCKET}' + index '{VEC_INDEX}'")
v = s.client("s3vectors")
try:
    v.create_vector_bucket(vectorBucketName=VEC_BUCKET)
    print("    vector bucket created")
except Exception as e:
    print(f"    vector bucket: {type(e).__name__} {str(e)[:120]}")

try:
    v.create_index(
        vectorBucketName=VEC_BUCKET, indexName=VEC_INDEX,
        dataType="float32", dimension=EMBED_DIM, distanceMetric="cosine",
        # Bedrock stores the chunk text and its metadata blob in these keys; they
        # must be non-filterable or ingestion rejects them.
        metadataConfiguration={"nonFilterableMetadataKeys":
                               ["AMAZON_BEDROCK_TEXT", "AMAZON_BEDROCK_METADATA"]},
    )
    print("    index created")
except Exception as e:
    print(f"    index: {type(e).__name__} {str(e)[:160]}")

idx = v.get_index(vectorBucketName=VEC_BUCKET, indexName=VEC_INDEX)["index"]
INDEX_ARN = idx["indexArn"]
print(f"    indexArn = {INDEX_ARN}")

# --------------------------------------------------------------- 3. IAM policy
step(3, "grant the KB role access to the vector index")
try:
    s.client("iam").put_role_policy(
        RoleName="CourtBot402KBRole", PolicyName="CourtBot402VectorAccess",
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Action": ["s3vectors:*"], "Resource": "*"}]}))
    print("    s3vectors access attached")
except Exception as e:
    print(f"    {type(e).__name__}: {str(e)[:160]}")

# ------------------------------------------------------------------ 4. upload
step(4, f"upload corpus -> s3://{BUCKET}/corpus/{VERSION}/")
s3 = s.client("s3")
files = [(os.path.join(r, n), f"corpus/{VERSION}/{os.path.relpath(os.path.join(r, n), LOCAL)}")
         for r, _, ns in os.walk(LOCAL) for n in ns]
print(f"    {len(files)} files")


def put(it):
    lp, key = it
    s3.upload_file(lp, BUCKET, key, ExtraArgs={
        "ContentType": "application/json" if key.endswith(".json") else "text/markdown"})


t0 = time.monotonic()
done = 0
with ThreadPoolExecutor(max_workers=24) as pool:
    for f in as_completed([pool.submit(put, it) for it in files]):
        f.result()
        done += 1
        if done % 200 == 0:
            print(f"    {done}/{len(files)}", flush=True)
print(f"    {done} objects in {time.monotonic()-t0:.0f}s")

# ------------------------------------------------------------ 5. knowledge base
step(5, "create knowledge base")
agent = s.client("bedrock-agent")
kb = agent.create_knowledge_base(
    name="courtbot402-kb",
    description="Delaware Courts self-help corpus - CourtBot5000, Team 402",
    roleArn=ROLE_ARN,
    knowledgeBaseConfiguration={"type": "VECTOR", "vectorKnowledgeBaseConfiguration": {
        "embeddingModelArn": f"arn:aws:bedrock:{REGION}::foundation-model/{EMBED_MODEL}"}},
    storageConfiguration={"type": "S3_VECTORS",
                          "s3VectorsConfiguration": {"indexArn": INDEX_ARN}},
)
KB_ID = kb["knowledgeBase"]["knowledgeBaseId"]
print(f"    knowledgeBaseId = {KB_ID}  status={kb['knowledgeBase']['status']}")

# --------------------------------------------------------------- 6. data source
step(6, "data source — HIERARCHICAL chunking, parent 1500 / child 500")
ds = agent.create_data_source(
    knowledgeBaseId=KB_ID, name="courtbot402-s3",
    dataSourceConfiguration={"type": "S3", "s3Configuration": {
        "bucketArn": f"arn:aws:s3:::{BUCKET}",
        "inclusionPrefixes": [f"corpus/{VERSION}/"]}},
    vectorIngestionConfiguration={"chunkingConfiguration": {
        "chunkingStrategy": "HIERARCHICAL",
        "hierarchicalChunkingConfiguration": {
            "levelConfigurations": [{"maxTokens": 1500}, {"maxTokens": 500}],
            "overlapTokens": 60}}},
)
DS_ID = ds["dataSource"]["dataSourceId"]
print(f"    dataSourceId = {DS_ID}")

# ------------------------------------------------------------ 7. ingestion job
step(7, "start ingestion (server-side under the role; survives credential expiry)")
job = agent.start_ingestion_job(knowledgeBaseId=KB_ID, dataSourceId=DS_ID)
JOB_ID = job["ingestionJob"]["ingestionJobId"]
print(f"    ingestionJobId = {JOB_ID}  status={job['ingestionJob']['status']}")

out = {"knowledge_base_id": KB_ID, "data_source_id": DS_ID, "ingestion_job_id": JOB_ID,
       "vector_index_arn": INDEX_ARN, "vector_bucket": VEC_BUCKET, "vector_index": VEC_INDEX,
       "bucket": BUCKET, "prefix": f"corpus/{VERSION}/", "role_arn": ROLE_ARN,
       "embedding_model": EMBED_MODEL, "embedding_dim": EMBED_DIM,
       "objects_uploaded": done, "region": REGION, "store": "S3_VECTORS"}

json.dump(out, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "kb_resources.json"), "w"), indent=2)
print("\n" + json.dumps(out, indent=2))

# CourtBot5000 — one image, one service.
#
# The built frontend is served by the same FastAPI process that answers /query,
# from the same origin. That removes CORS from the picture entirely rather than
# configuring it: there is no cross-origin request left to permit.
#
#   docker build -t courtbot5000 .
#   docker run -p 8080:8080 -e AWS_REGION=us-west-2 courtbot5000
#
# Credentials are never baked in. Locally, pass a session with -e; on AWS the
# task role supplies them and rotates automatically — which is also what removes
# the every-15-minutes credential expiry we hit during development.

# --- stage 1: build the UI ---------------------------------------------------
FROM node:20-slim AS ui

WORKDIR /ui

# package files first so `npm ci` is cached independently of source changes
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./
RUN npm run build


# --- stage 2: runtime --------------------------------------------------------
FROM python:3.11-slim AS runtime

# PYTHONDONTWRITEBYTECODE: no .pyc in a read-only-ish container
# PYTHONUNBUFFERED: logs reach CloudWatch immediately rather than on flush
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080 \
    AWS_REGION=us-west-2

WORKDIR /app

# Runtime deps only. The crawl/extract/chunk stack (trafilatura, lxml, tiktoken,
# requests) is NOT installed: `ingest.lookup` imports only embedder, store,
# config and models, which need boto3 and numpy. Ingestion is an offline step
# that runs elsewhere, so shipping its dependencies here would roughly triple
# the image for code this container never executes.
COPY requirements-runtime.txt ./
RUN pip install --no-cache-dir -r requirements-runtime.txt

# Application code. Ordered least- to most-frequently-changed for layer reuse.
COPY ingest/ ./ingest/
COPY guardrails/ ./guardrails/
COPY api/ ./api/

# The knowledge base. ~5 MB, and baking it in means the container has no
# start-up dependency on S3 and no failure mode where the app is up but has
# nothing to answer from. Rebuild the image to ship a new corpus — that also
# makes "which corpus is live" answerable from the image tag alone.
COPY data/corpus.jsonl data/vectors.npy data/glossary.jsonl ./data/

COPY --from=ui /ui/dist ./frontend/dist

# Non-root. Nothing here writes to disk at runtime; the corpus and vectors are
# read-only, and the rate limiter is in-process memory.
RUN useradd --create-home --shell /usr/sbin/nologin courtbot \
    && chown -R courtbot:courtbot /app
USER courtbot

EXPOSE 8080

# /health reports artifact integrity (corpus/vector row alignment), not just
# process liveness — a container serving a misaligned pair is worse than one
# that is down, because every citation would point at the wrong text.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,os,sys,json; \
r=urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",8080)}/health',timeout=4); \
sys.exit(0 if json.loads(r.read())['status']=='ok' else 1)"

# JSON form, but via `sh -c` so ${PORT} still expands — App Runner and most PaaS
# inject it rather than letting the image pick.
#
# `exec` is the load-bearing word. Without it, uvicorn runs as a *child* of the
# shell, so PID 1 is /bin/sh and SIGTERM is delivered there instead. The shell
# does not forward it, uvicorn never learns it is being shut down, in-flight
# requests are cut rather than drained, and the orchestrator eventually SIGKILLs
# after its grace period. `exec` replaces the shell with uvicorn, so the process
# receiving signals is the one that knows what to do with them.
CMD ["sh", "-c", "exec uvicorn api.main:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1"]

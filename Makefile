-include .env

PY      ?= python3
HOST    ?= 127.0.0.1
PORT    ?= 8000
REGION  ?= us-west-2

.DEFAULT_GOAL := help
.PHONY: help install install-py install-ui test test-fast api ui build eval aws-check health rebuild validate clean

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN{FS=":.*?## "};{printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

# --- setup -------------------------------------------------------------------

install: install-py install-ui  ## Install everything (python + frontend)

install-py:  ## Install python dependencies
	$(PY) -m pip install -r requirements.txt -r requirements-api.txt
	$(PY) -m pip install pytest

install-ui:  ## Install frontend dependencies
	cd frontend && npm install

# --- quality -----------------------------------------------------------------

test:  ## Run the full test suite
	$(PY) -m pytest -q

test-fast:  ## Run tests, stop at first failure
	$(PY) -m pytest -x -q

validate:  ## Check corpus/vector alignment and schema without starting anything
	@$(PY) -c "import json, numpy as np; \
from ingest import store; \
lines=[json.loads(l) for l in open('data/corpus.jsonl') if l.strip()]; \
v=np.load(open('data/vectors.npy','rb'), allow_pickle=False); \
ok=len(lines)==v.shape[0]; \
print(f'corpus  : {len(lines)} chunks, {len({x[\"page_id\"] for x in lines})} pages'); \
print(f'vectors : {v.shape}'); \
print(f'aligned : {ok}'); \
print(f'schema  : {tuple(lines[0].keys())==store.CORPUS_FIELDS}'); \
raise SystemExit(0 if ok else 1)"

# --- run ---------------------------------------------------------------------

api:  ## Start the API (needs live AWS credentials in this shell)
	API_HOST=$(HOST) API_PORT=$(PORT) $(PY) -m api

ui:  ## Start the frontend dev server
	cd frontend && npm run dev

build:  ## Build the frontend for production
	cd frontend && npm run build

health:  ## Ask the running API whether its artifacts are healthy
	@curl -s http://$(HOST):$(PORT)/health | $(PY) -m json.tool

purge:  ## Delete question-log and content-gap records past their retention window
	@$(PY) -c "from guardrails import retention; import json; print(json.dumps(retention.sweep(), indent=2))"

# --- aws ---------------------------------------------------------------------

aws-check:  ## Verify credentials are live and show which embedding model is selected
	@$(PY) -c "import boto3; \
from ingest import embedder; \
print('identity:', boto3.client('sts', region_name='$(REGION)').get_caller_identity()['Arn']); \
print('model   :', embedder.discover_model()); \
print(); print('Credentials are LIVE. Non-definition queries will work.')" \
	|| (echo; echo '>>> AWS credentials are NOT live.'; \
	    echo '>>> Definition/glossary questions still work; everything else will'; \
	    echo '>>> return service_unavailable. Refresh with:'; \
	    echo '>>>   aws configure export-credentials --format env'; exit 1)

eval:  ## Run the 22-question evaluation set against the live system
	$(PY) eval/run_eval.py

# --- corpus ------------------------------------------------------------------

rebuild:  ## Re-crawl the Courts site and rebuild the corpus end to end (slow, needs AWS)
	@echo ">>> This re-crawls 308 URLs at 1 req/sec (~6 min) and re-embeds everything."
	@echo ">>> Your current corpus will be replaced. Ctrl-C now to abort."
	@sleep 5
	$(PY) pipeline/crawl.py data/assigned_urls.txt
	$(PY) pipeline/chunk.py pipeline/out/pages.jsonl
	cp pipeline/out/corpus.jsonl data/corpus.jsonl
	$(PY) pipeline/embed.py data/corpus.jsonl data/vectors.npy
	$(MAKE) validate

clean:  ## Remove caches and build artifacts (never touches data/)
	rm -rf .pytest_cache **/__pycache__ frontend/dist
	@echo "cleaned (data/ untouched)"

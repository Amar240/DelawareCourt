"""Unit tests for `ingest.embedder` (Req 14.3, 15.1, 15.2, 15.3, 15.4, 15.5, 22.1, 22.2).

Every test here runs against a stub Bedrock client. `boto3.client` is replaced by
an autouse fixture that raises on call, so no test can build a real client, reach
the network, or need credentials — a test that forgets to inject a stub fails
loudly instead of quietly trying to talk to AWS.

Backoff is asserted on *recorded* sleep durations rather than by waiting: the
retry schedule Req 15.2 specifies is 2/4/8 s, and a suite that actually slept
through it would cost 14 s per throttled chunk. `time.sleep` is replaced through
`monkeypatch.setattr(time, ...)` on the stdlib module itself so pytest restores
the real function at teardown — assigning through `embedder.time` would mutate
the shared `time` module for the rest of the session.
"""

import json
import pathlib
import threading
import time

import pytest
from botocore.exceptions import BotoCoreError, ClientError

from ingest import embedder
from ingest.config import (
    AWS_TAG,
    EMBED_BACKOFF_BASE,
    EMBED_CONCURRENCY,
    EMBED_MAX_RETRIES,
)
from ingest.models import Chunk, RunContext

# The backoff Req 15.2 requires: 2s, 4s, 8s before the 2nd, 3rd, and 4th attempts.
EXPECTED_BACKOFF = [EMBED_BACKOFF_BASE ** n for n in range(1, EMBED_MAX_RETRIES + 1)]

# Nothing may wait on a real thread for longer than this. Every gate in the
# concurrency tests is bounded so a regression that deadlocks fails the test
# instead of hanging the suite.
GATE_TIMEOUT = 10.0


# --- Test doubles ------------------------------------------------------------

class FakeBody:
    """Stand-in for the streaming body `invoke_model` returns."""

    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


class FakeBedrockClient:
    """Control-plane stub for `discover_model()`.

    `summaries` is returned verbatim, so a test decides exactly what Bedrock
    "reports" — including model ids that exist nowhere in the source tree, which
    is how we prove discovery hardcodes nothing.
    """

    def __init__(self, summaries=None, error=None):
        self.summaries = summaries or []
        self.error = error
        self.calls = []

    def list_foundation_models(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {"modelSummaries": self.summaries}


class FakeRuntimeClient:
    """Data-plane stub for `invoke_model`.

    `responder(text, attempt)` decides each call's outcome: return a response
    payload, or raise. `attempt` is 1-based per distinct text, which is what lets
    a test say "throttle the first two attempts, then succeed".

    Calls are recorded under a lock because `embed_all` drives this from a worker
    pool, but the responder itself runs outside the lock so concurrent requests
    stay genuinely concurrent.
    """

    def __init__(self, responder):
        self.responder = responder
        self.lock = threading.Lock()
        self.calls = []

    def invoke_model(self, *, modelId, body, accept, contentType):
        text = json.loads(body)["inputText"]
        with self.lock:
            self.calls.append((modelId, text))
            attempt = sum(1 for _, seen in self.calls if seen == text)
        return {"body": FakeBody(self.responder(text, attempt))}

    def texts(self):
        with self.lock:
            return [text for _, text in self.calls]


class ExplodingFailureList(list):
    """A `RunContext.embedding_failures` whose `append` always raises (Req 15.4)."""

    def __init__(self):
        super().__init__()
        self.attempts = 0

    def append(self, item):
        self.attempts += 1
        raise RuntimeError("run context is not writable")


# --- Helpers -----------------------------------------------------------------

def summary(model_id, status="ACTIVE", inference_types=("ON_DEMAND",)):
    """One `modelSummaries` entry as Bedrock shapes it.

    `inference_types` defaults to `["ON_DEMAND"]` because that is the ordinary
    case and the one every test that is *not* about inference types wants. Pass
    `["INFERENCE_PROFILE"]` for a model that must be reached through an
    inference-profile ARN, or `None`/`()` for a summary that omits the key
    entirely — both are models `discover_model()` must skip, since this module
    invokes by bare model id.
    """
    entry = {"modelId": model_id, "modelLifecycle": {"status": status}}
    if inference_types is not None:
        entry["inferenceTypesSupported"] = list(inference_types)
    return entry


def client_error(code, status=400, operation="InvokeModel"):
    return ClientError(
        {
            "Error": {"Code": code, "Message": "stub error"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        operation,
    )


def vector_for(text):
    """A deterministic per-text vector, so a misplaced result is detectable."""
    return [float(len(text)), float(ord(text[-1])), 0.5]


def embedding_response(text):
    return {"embedding": vector_for(text)}


def always_ok(text, attempt):
    return embedding_response(text)


def make_chunk(seq, text=None, page_id="9816bc39121d"):
    """A Chunk carrying only the fields the embedder reads (`text`, `chunk_id`)."""
    return Chunk(
        chunk_id=f"{page_id}-{seq:03d}",
        page_id=page_id,
        url="https://courts.delaware.gov/help/fees/jpfees.aspx",
        title="Justice of the Peace Court Fees",
        heading="Civil Fees",
        court="jp",
        section="help",
        topic="fees",
        page_type="fee_schedule",
        language="en",
        text=text if text is not None else f"chunk number {seq} body text",
        token_estimate=600,
        content_sha1="0" * 40,
        scraped_by="amarnath",
        fetched_at="2026-04-01T00:00:00Z",
    )


# --- Fixtures ----------------------------------------------------------------

@pytest.fixture(autouse=True)
def reset_embedder_state():
    """Clear module-level state so tests cannot leak a model id or a client.

    `_resolved_model_id` and `_runtime_client` outlive a single test, so a stale
    value would make `resolved_model_id()` assertions meaningless and could hand
    one test's stub client to another.
    """
    embedder._resolved_model_id = None
    embedder._runtime_client = None
    yield
    embedder._resolved_model_id = None
    embedder._runtime_client = None


@pytest.fixture(autouse=True)
def no_real_aws(monkeypatch):
    """Make any attempt to build a real AWS client an immediate test failure."""

    def deny(*args, **kwargs):
        raise AssertionError(
            f"a test tried to build a real boto3 client {args!r}; "
            f"inject a stub instead"
        )

    monkeypatch.setattr(embedder.boto3, "client", deny)


@pytest.fixture
def sleeps(monkeypatch):
    """Record backoff durations instead of sleeping them.

    Patched on the stdlib `time` module (which is what `embedder.time` is), so
    pytest restores the real `time.sleep` at teardown.
    """
    recorded = []
    monkeypatch.setattr(time, "sleep", recorded.append)
    return recorded


# --- Req 14.1/14.2: discovery returns whatever Bedrock reports ---------------

def test_discover_model_returns_the_first_active_model_bedrock_reports():
    """The id comes from the response, not from this codebase (Req 14.1, 14.2).

    The stub reports model ids that appear nowhere in `ingest/`, so a hardcoded
    default or fallback could not produce this result.
    """
    client = FakeBedrockClient(
        [
            summary("stub-provider.first-embed-v1:0"),
            summary("stub-provider.second-embed-v9:9"),
        ]
    )

    assert embedder.discover_model(client=client) == "stub-provider.first-embed-v1:0"
    # Filtered to embedding models on the API side, per Req 14.1.
    assert client.calls == [{"byOutputModality": "EMBEDDING"}]
    # Recorded for the Run_Report (Req 14.2).
    assert embedder.resolved_model_id() == "stub-provider.first-embed-v1:0"


def test_discover_model_skips_non_active_models():
    """LEGACY models still list but must not be selected (Req 14.1)."""
    client = FakeBedrockClient(
        [
            summary("stub-provider.retired-embed:0", status="LEGACY"),
            {"modelId": "stub-provider.no-lifecycle:0"},
            summary("stub-provider.usable-embed:0"),
        ]
    )

    assert embedder.discover_model(client=client) == "stub-provider.usable-embed:0"


def test_no_model_id_is_hardcoded_in_the_embedder_source():
    """Req 14.1: discovery is real. A model id may appear only in a comment.

    Guards the one thing a stub client cannot: someone adding a literal default
    that discovery never has to reach.
    """
    source = pathlib.Path(embedder.__file__).read_text(encoding="utf-8")
    code_lines = [
        line for line in source.splitlines() if not line.lstrip().startswith("#")
    ]
    for marker in ("titan-embed", "cohere.embed", "amazon.titan"):
        assert marker not in "\n".join(code_lines), (
            f"{marker!r} appears in executable code; the model id must come from "
            f"Bedrock at runtime (Req 14.1)"
        )


# --- Req 14.3: no usable model is fatal --------------------------------------

def test_no_active_embedding_model_exits_non_zero(capsys):
    """An account with only non-ACTIVE embedding models cannot run (Req 14.3)."""
    client = FakeBedrockClient([summary("stub-provider.retired:0", status="LEGACY")])

    with pytest.raises(SystemExit) as exit_info:
        embedder.discover_model(client=client)

    assert exit_info.value.code == 1
    stderr = capsys.readouterr().err
    assert "no usable embedding model" in stderr
    assert "FATAL [embed]" in stderr


def test_no_embedding_models_at_all_exits_non_zero(capsys):
    """An empty model list is the same fatal condition (Req 14.3)."""
    with pytest.raises(SystemExit) as exit_info:
        embedder.discover_model(client=FakeBedrockClient([]))

    assert exit_info.value.code == 1
    assert "no usable embedding model" in capsys.readouterr().err


def test_discover_model_skips_inference_profile_only_models():
    """An ACTIVE model that cannot be invoked by bare model id is not a candidate.

    `list_foundation_models` returns the catalogue, not what this caller can
    invoke. A model supporting only `INFERENCE_PROFILE` inference has to be
    called through an inference-profile ARN, so passing its model id to
    `invoke_model` — what this module does — fails on every request. Req 14.1
    asks for a model that is enabled *and available*, so discovery must walk past
    it to the next on-demand model even though it is first and ACTIVE.
    """
    client = FakeBedrockClient(
        [
            summary(
                "stub-provider.profile-only-embed:0",
                inference_types=["INFERENCE_PROFILE"],
            ),
            summary("stub-provider.on-demand-embed:0"),
        ]
    )

    assert embedder.discover_model(client=client) == "stub-provider.on-demand-embed:0"
    assert embedder.resolved_model_id() == "stub-provider.on-demand-embed:0"


@pytest.mark.parametrize(
    "inference_types",
    [None, []],
    ids=["key-absent", "key-empty"],
)
def test_discover_model_skips_models_not_declaring_on_demand(inference_types):
    """A summary with no usable `inferenceTypesSupported` is skipped, not assumed.

    Bedrock may omit the key or return it empty. Treating either as "probably
    on-demand" is the optimistic guess that produced the original failure, so the
    absence of an explicit ON_DEMAND is read as "not invocable from here".
    """
    client = FakeBedrockClient(
        [
            summary("stub-provider.unknown-inference:0", inference_types=inference_types),
            summary("stub-provider.on-demand-embed:0"),
        ]
    )

    assert embedder.discover_model(client=client) == "stub-provider.on-demand-embed:0"


def test_all_inference_profile_models_exits_non_zero(capsys):
    """A catalogue of ACTIVE but profile-only models is fatal (Req 14.3).

    Nothing here is invocable by bare model id, so there is no model to fall back
    to and no partial run worth attempting — the message has to name the
    ON_DEMAND requirement, because "no model" is misleading when the console
    plainly shows two enabled ones.
    """
    client = FakeBedrockClient(
        [
            summary(
                "stub-provider.profile-only-a:0", inference_types=["INFERENCE_PROFILE"]
            ),
            summary(
                "stub-provider.profile-only-b:0",
                inference_types=["INFERENCE_PROFILE", "PROVISIONED"],
            ),
        ]
    )

    with pytest.raises(SystemExit) as exit_info:
        embedder.discover_model(client=client)

    assert exit_info.value.code == 1
    stderr = capsys.readouterr().err
    assert "FATAL [embed]" in stderr
    assert "no usable embedding model" in stderr
    assert "ON_DEMAND" in stderr
    assert "INFERENCE_PROFILE" in stderr
    assert embedder.resolved_model_id() is None


@pytest.mark.parametrize(
    "error",
    [
        client_error("AccessDeniedException", operation="ListFoundationModels"),
        BotoCoreError(),
    ],
    ids=["access-denied", "unreachable"],
)
def test_unusable_bedrock_exits_non_zero(error, capsys):
    """A rejected or unreachable lookup exits non-zero, never falls back (Req 14.3)."""
    with pytest.raises(SystemExit) as exit_info:
        embedder.discover_model(client=FakeBedrockClient(error=error))

    assert exit_info.value.code == 1
    assert "FATAL [embed]" in capsys.readouterr().err
    assert embedder.resolved_model_id() is None


# --- Req 22.1/22.2: the team=402 tag ----------------------------------------

class TaggingClient:
    """Stub exposing just `tag_resource`."""

    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def tag_resource(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error


def test_tag_aws_resource_sends_team_402_in_the_bedrock_tag_shape():
    """Req 22.1: the tag is `team=402`, in the key/value list Bedrock expects."""
    client = TaggingClient()
    arn = "arn:aws:bedrock:us-west-2:000000000000:stub-resource/abc"

    embedder.tag_aws_resource(client, arn)

    assert client.calls == [
        {"resourceARN": arn, "tags": [{"key": "team", "value": "402"}]}
    ]
    # Sourced from config, not retyped here.
    assert AWS_TAG == {"team": "402"}


@pytest.mark.parametrize(
    "error",
    [client_error("AccessDeniedException", operation="TagResource"), BotoCoreError()],
    ids=["rejected", "unreachable"],
)
def test_tagging_failure_is_fatal(error, capsys):
    """Req 22.2: a resource that cannot be tagged is not used — the run exits."""
    with pytest.raises(SystemExit) as exit_info:
        embedder.tag_aws_resource(TaggingClient(error=error), "arn:aws:bedrock:::x")

    assert exit_info.value.code == 1
    stderr = capsys.readouterr().err
    assert "could not apply required tag" in stderr
    assert "team" in stderr and "402" in stderr


# --- Req 15.2: throttle backoff ---------------------------------------------

def test_throttled_request_retries_with_the_2_4_8_backoff(sleeps):
    """A 429 is retried on the 2/4/8 s schedule and the vector still comes back.

    Throttles every attempt but the last, so all three sleeps are observable in
    one call. Req 15.2.
    """
    text = "throttled chunk text"

    def responder(_text, attempt):
        if attempt <= EMBED_MAX_RETRIES:
            raise client_error("ThrottlingException", status=429)
        return embedding_response(_text)

    client = FakeRuntimeClient(responder)

    vector = embedder.embed_one_with_backoff(text, "stub.model:0", client=client)

    assert vector == vector_for(text)
    assert sleeps == EXPECTED_BACKOFF == [2, 4, 8]
    assert len(client.calls) == EMBED_MAX_RETRIES + 1


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("ThrottlingException", 400),
        ("SomeProviderSpecificCode", 429),
        ("TooManyRequestsException", 429),
    ],
    ids=["throttling-code-only", "http-429-only", "both"],
)
def test_either_throttle_signal_triggers_backoff(code, status, sleeps):
    """A throttling code *or* an HTTP 429 counts as throttling (Req 15.2)."""

    def responder(text, attempt):
        if attempt == 1:
            raise client_error(code, status=status)
        return embedding_response(text)

    client = FakeRuntimeClient(responder)

    assert embedder.embed_one_with_backoff("t", "stub.model:0", client=client)
    assert sleeps == [2]


def test_exhausted_retries_raise_embedding_error_without_a_trailing_sleep(sleeps):
    """After 4 throttled attempts the chunk fails; no sleep follows the last one."""
    client = FakeRuntimeClient(
        lambda text, attempt: (_ for _ in ()).throw(client_error("Throttling", 429))
    )

    with pytest.raises(embedder.EmbeddingError) as exc_info:
        embedder.embed_one_with_backoff("t", "stub.model:0", client=client)

    assert "throttled all 4 attempts" in str(exc_info.value)
    assert sleeps == EXPECTED_BACKOFF
    assert len(client.calls) == EMBED_MAX_RETRIES + 1


def test_max_retries_is_overridable(sleeps):
    """`max_retries=1` means one retry and one sleep, not the config default."""
    client = FakeRuntimeClient(
        lambda text, attempt: (_ for _ in ()).throw(client_error("Throttling", 429))
    )

    with pytest.raises(embedder.EmbeddingError):
        embedder.embed_one_with_backoff("t", "stub.model:0", client=client, max_retries=1)

    assert sleeps == [2]
    assert len(client.calls) == 2


def test_non_throttle_error_is_not_retried(sleeps):
    """A settled failure fails fast rather than burning 14 s to repeat itself."""
    client = FakeRuntimeClient(
        lambda text, attempt: (_ for _ in ()).throw(
            client_error("ValidationException", 400)
        )
    )

    with pytest.raises(embedder.EmbeddingError) as exc_info:
        embedder.embed_one_with_backoff("t", "stub.model:0", client=client)

    assert "Not retried" in str(exc_info.value)
    assert sleeps == []
    assert len(client.calls) == 1


def test_blank_text_never_reaches_bedrock():
    """A blank chunk is rejected locally; Bedrock rejects a blank inputText anyway."""
    client = FakeRuntimeClient(always_ok)

    for blank in ("", "   \n\t"):
        with pytest.raises(embedder.EmbeddingError):
            embedder.embed_one_with_backoff(blank, "stub.model:0", client=client)

    assert client.calls == []


def test_unusable_response_payload_raises_embedding_error():
    """A model whose response shape is unrecognised fails one chunk, readably."""
    client = FakeRuntimeClient(lambda text, attempt: {"outputText": "not a vector"})

    with pytest.raises(embedder.EmbeddingError) as exc_info:
        embedder.embed_one_with_backoff("t", "stub.model:0", client=client)

    assert "no usable embedding" in str(exc_info.value)
    assert "outputText" in str(exc_info.value)


# --- Req 15.1: order and concurrency ----------------------------------------

def test_output_order_matches_input_order_when_responses_finish_backwards():
    """Vectors are positionally aligned with `chunks` regardless of completion order.

    Chunk *i* is gated on chunk *i+1* finishing, so the pool completes in exactly
    reverse order — the worst case for an implementation that appended results as
    futures resolved. This alignment is what keeps `corpus.jsonl` line *i* matched
    to `vectors.npy` row *i*.
    """
    count = 6
    chunks = [make_chunk(i, text=f"body of chunk {i}") for i in range(count)]
    done = [threading.Event() for _ in range(count)]
    completion_order = []
    order_lock = threading.Lock()

    def responder(text, attempt):
        index = int(text.rsplit(" ", 1)[1])
        if index + 1 < count:
            assert done[index + 1].wait(GATE_TIMEOUT), (
                f"chunk {index + 1} never completed; is the pool running "
                f"{count} requests concurrently?"
            )
        with order_lock:
            completion_order.append(index)
        done[index].set()
        return embedding_response(text)

    client = FakeRuntimeClient(responder)
    ctx = RunContext()

    vectors = embedder.embed_all(
        chunks, "stub.model:0", concurrency=count, ctx=ctx, client=client
    )

    assert completion_order == list(reversed(range(count))), (
        "the gating did not produce out-of-order completion, so this test would "
        "not have caught append-as-completed"
    )
    assert vectors == [vector_for(chunk.text) for chunk in chunks]
    assert len(vectors) == len(chunks)
    assert ctx.embedding_failures == []


def test_default_concurrency_puts_eight_requests_in_flight():
    """Req 15.1: 8 in-flight requests by default, and never more.

    A `Barrier(8)` only trips when eight workers are inside `invoke_model` at the
    same instant, so this fails for a serial implementation instead of merely
    being slower.
    """
    assert EMBED_CONCURRENCY == 8
    chunks = [make_chunk(i) for i in range(EMBED_CONCURRENCY * 3)]
    barrier = threading.Barrier(EMBED_CONCURRENCY)
    state = {"in_flight": 0, "peak": 0}
    lock = threading.Lock()

    def responder(text, attempt):
        with lock:
            state["in_flight"] += 1
            state["peak"] = max(state["peak"], state["in_flight"])
        barrier.wait(timeout=GATE_TIMEOUT)
        with lock:
            state["in_flight"] -= 1
        return embedding_response(text)

    client = FakeRuntimeClient(responder)
    vectors = embedder.embed_all(chunks, "stub.model:0", client=client)

    assert state["peak"] == EMBED_CONCURRENCY
    assert vectors == [vector_for(chunk.text) for chunk in chunks]


def test_concurrency_is_overridable_and_is_an_upper_bound():
    """`--embed-concurrency N` is honoured exactly: N in flight, never N+1 (Req 15.1)."""
    limit = 3
    chunks = [make_chunk(i) for i in range(limit * 3)]
    barrier = threading.Barrier(limit)
    state = {"in_flight": 0, "peak": 0}
    lock = threading.Lock()

    def responder(text, attempt):
        with lock:
            state["in_flight"] += 1
            state["peak"] = max(state["peak"], state["in_flight"])
            observed = state["in_flight"]
        assert observed <= limit, f"{observed} requests in flight, limit was {limit}"
        barrier.wait(timeout=GATE_TIMEOUT)
        with lock:
            state["in_flight"] -= 1
        return embedding_response(text)

    vectors = embedder.embed_all(
        chunks, "stub.model:0", concurrency=limit, client=FakeRuntimeClient(responder)
    )

    assert state["peak"] == limit
    assert all(vector is not None for vector in vectors)


def test_one_throttled_chunk_does_not_stall_the_others(sleeps):
    """Req 15.2: backoff is per-request, so other in-flight requests keep going.

    The throttled chunk's retry is gated on every other chunk having finished. If
    backoff held a shared lock or a global clock, that gate could never open.
    """
    chunks = [make_chunk(i, text=f"body of chunk {i}") for i in range(4)]
    others_done = threading.Event()
    finished = []
    lock = threading.Lock()

    def responder(text, attempt):
        index = int(text.rsplit(" ", 1)[1])
        if index == 0 and attempt == 1:
            raise client_error("ThrottlingException", 429)
        if index == 0:
            assert others_done.wait(GATE_TIMEOUT), (
                "the throttled chunk's backoff blocked the other requests"
            )
        else:
            with lock:
                finished.append(index)
                if len(finished) == len(chunks) - 1:
                    others_done.set()
        return embedding_response(text)

    vectors = embedder.embed_all(
        chunks, "stub.model:0", concurrency=4, client=FakeRuntimeClient(responder)
    )

    assert vectors == [vector_for(chunk.text) for chunk in chunks]
    assert sleeps == [2]


def test_empty_chunk_list_needs_no_client():
    """No chunks means no work and, deliberately, no AWS client built."""
    assert embedder.embed_all([], "stub.model:0") == []
    assert embedder._runtime_client is None


# --- Req 15.3/15.4: failures are recorded and survivable --------------------

def test_failed_chunk_leaves_a_none_slot_and_a_recorded_failure(capsys):
    """Req 15.3: one bad chunk yields None in place, an entry in the context, and
    no interruption to the rest."""
    chunks = [make_chunk(i, text=f"body of chunk {i}") for i in range(4)]
    ctx = RunContext()

    def responder(text, attempt):
        if text.endswith(" 2"):
            raise client_error("ValidationException", 400)
        return embedding_response(text)

    vectors = embedder.embed_all(
        chunks, "stub.model:0", concurrency=4, ctx=ctx, client=FakeRuntimeClient(responder)
    )

    assert vectors[2] is None
    assert [v is None for v in vectors] == [False, False, True, False]
    for index in (0, 1, 3):
        assert vectors[index] == vector_for(chunks[index].text)

    assert len(ctx.embedding_failures) == 1
    chunk_id, reason = ctx.embedding_failures[0]
    assert chunk_id == chunks[2].chunk_id
    assert "ValidationException" in reason
    assert "failed to embed" in capsys.readouterr().err


def test_a_failure_without_a_run_context_still_continues():
    """`ctx=None` is legitimate: the chunk fails, the run does not (Req 15.3)."""
    chunks = [make_chunk(i, text=f"body of chunk {i}") for i in range(3)]

    def responder(text, attempt):
        if text.endswith(" 0"):
            raise client_error("ValidationException", 400)
        return embedding_response(text)

    vectors = embedder.embed_all(
        chunks, "stub.model:0", concurrency=3, client=FakeRuntimeClient(responder)
    )

    assert vectors[0] is None
    assert vectors[1] == vector_for(chunks[1].text)
    assert vectors[2] == vector_for(chunks[2].text)


def test_a_raising_failure_recorder_does_not_stop_the_remaining_chunks(capsys):
    """Req 15.4: if the failure cannot be recorded, the run still finishes.

    Bookkeeping is never allowed to be the thing that ends a run, so an
    `embedding_failures` that raises on append degrades to a stderr line.
    """
    chunks = [make_chunk(i, text=f"body of chunk {i}") for i in range(4)]
    ctx = RunContext()
    ctx.embedding_failures = ExplodingFailureList()

    def responder(text, attempt):
        if text.endswith(" 1"):
            raise client_error("ValidationException", 400)
        return embedding_response(text)

    vectors = embedder.embed_all(
        chunks, "stub.model:0", concurrency=4, ctx=ctx, client=FakeRuntimeClient(responder)
    )

    assert ctx.embedding_failures.attempts == 1
    assert vectors[1] is None
    for index in (0, 2, 3):
        assert vectors[index] == vector_for(chunks[index].text)
    assert "could not record the embedding failure" in capsys.readouterr().err


def test_unrecordable_failures_still_count_toward_the_abort_ratio(capsys):
    """Req 15.4 vs 15.5: a swallowed recording error cannot hide the failure rate."""
    chunks = [make_chunk(i, text=f"body of chunk {i}") for i in range(4)]
    ctx = RunContext()
    ctx.embedding_failures = ExplodingFailureList()

    def responder(text, attempt):
        if text.endswith(" 3"):
            return embedding_response(text)
        raise client_error("ValidationException", 400)

    with pytest.raises(SystemExit) as exit_info:
        embedder.embed_all(
            chunks,
            "stub.model:0",
            concurrency=4,
            ctx=ctx,
            client=FakeRuntimeClient(responder),
        )

    assert exit_info.value.code == 1
    assert list(ctx.embedding_failures) == []  # nothing was recordable
    assert "3 of 4 chunks failed to embed" in capsys.readouterr().err


# --- Req 15.5: the >50% abort ----------------------------------------------

def test_more_than_half_failing_aborts_the_run(capsys):
    """Req 15.5: 6 of 10 chunks failing ends the run non-zero, with numbers."""
    chunks = [make_chunk(i, text=f"body of chunk {i}") for i in range(10)]
    failing = {f"body of chunk {i}" for i in range(6)}
    ctx = RunContext()

    def responder(text, attempt):
        if text in failing:
            raise client_error("ValidationException", 400)
        return embedding_response(text)

    with pytest.raises(SystemExit) as exit_info:
        embedder.embed_all(
            chunks, "stub.model:0", ctx=ctx, client=FakeRuntimeClient(responder)
        )

    assert exit_info.value.code == 1
    stderr = capsys.readouterr().err
    assert "6 of 10 chunks failed to embed" in stderr
    assert "60%" in stderr and "50% abort threshold" in stderr
    assert len(ctx.embedding_failures) == 6


def test_exactly_half_failing_does_not_abort():
    """Req 15.5 says *more than* 50%, so 5 of 10 is the passing boundary."""
    chunks = [make_chunk(i, text=f"body of chunk {i}") for i in range(10)]
    failing = {f"body of chunk {i}" for i in range(5)}
    ctx = RunContext()

    def responder(text, attempt):
        if text in failing:
            raise client_error("ValidationException", 400)
        return embedding_response(text)

    vectors = embedder.embed_all(
        chunks, "stub.model:0", ctx=ctx, client=FakeRuntimeClient(responder)
    )

    assert len(vectors) == 10
    assert [v is None for v in vectors] == [True] * 5 + [False] * 5
    assert len(ctx.embedding_failures) == 5


def test_every_chunk_failing_aborts(capsys):
    """The 100% case is the same abort, not a silent empty vector list (Req 15.5)."""
    chunks = [make_chunk(i) for i in range(3)]

    with pytest.raises(SystemExit) as exit_info:
        embedder.embed_all(
            chunks,
            "stub.model:0",
            client=FakeRuntimeClient(
                lambda text, attempt: (_ for _ in ()).throw(
                    client_error("ValidationException", 400)
                )
            ),
        )

    assert exit_info.value.code == 1
    assert "3 of 3 chunks failed to embed" in capsys.readouterr().err


def test_a_single_failing_chunk_does_not_abort():
    """One failure out of many is under the threshold and must not end the run."""
    chunks = [make_chunk(i, text=f"body of chunk {i}") for i in range(5)]
    ctx = RunContext()

    def responder(text, attempt):
        if text.endswith(" 4"):
            raise client_error("ValidationException", 400)
        return embedding_response(text)

    vectors = embedder.embed_all(
        chunks, "stub.model:0", ctx=ctx, client=FakeRuntimeClient(responder)
    )

    assert vectors[4] is None
    assert len([v for v in vectors if v is not None]) == 4
    assert len(ctx.embedding_failures) == 1


# --- Credential safety (Req 23.1, 23.2) -------------------------------------

def test_clients_are_built_without_credentials(monkeypatch):
    """No key, secret, token, or profile is ever passed to boto3 (Req 23.1, 23.2)."""
    captured = []

    def record(service, **kwargs):
        captured.append((service, kwargs))
        return object()

    monkeypatch.setattr(embedder.boto3, "client", record)

    embedder.bedrock_client()
    embedder.bedrock_runtime_client()

    assert [service for service, _ in captured] == ["bedrock", "bedrock-runtime"]
    forbidden = {
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
        "profile_name",
    }
    for service, kwargs in captured:
        assert forbidden.isdisjoint(kwargs), (
            f"{service} client was passed credentials: {sorted(kwargs)}"
        )
        assert kwargs["region_name"] == "us-west-2"


def test_runtime_client_is_built_once_and_shared(monkeypatch):
    """Workers share one client instead of each constructing one."""
    built = []

    def record(service, **kwargs):
        client = object()
        built.append(client)
        return client

    monkeypatch.setattr(embedder.boto3, "client", record)

    first = embedder.runtime_client()
    second = embedder.runtime_client()

    assert first is second
    assert len(built) == 1

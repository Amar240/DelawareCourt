# Known gaps and deliberate trade-offs

Things this build does **not** do, and why. Each of these is a decision, not
an oversight — recorded here so the next person doesn't have to re-derive the
reasoning or accidentally "fix" something that was chosen on purpose.

---

## 1. No clarifying questions (spec sections 7 and 11)

The AOC spec asks the assistant to narrow an ambiguous request by asking a
short clarifying question, in priority order:

> First: What county within Delaware is your matter associated with?
> Second: Do you know which Delaware court your matter is in?

**Not implemented.** The API is stateless per request: `POST /query` takes one
question and returns one answer, and nothing carries conversation state
between calls. A clarifying question would be a dead end — the user's reply
would arrive as a brand-new, context-free query, and "New Castle" on its own
retrieves nothing useful.

Doing this properly needs conversation memory (a session id, prior turns
threaded into the request, and a resolution step that combines the original
question with the answer). That is a real feature, not a copy change, and it
was out of scope for a guardrail pass.

Where it shows up: an ambiguous question currently lands in `abstain` with the
AOC's own "I could not find the information you were seeking at this time."
plus escalation links, rather than asking which county the matter is in.

---

## 2. Bare capitalized names are deliberately not detected

The third-party privacy guard (`guardrails/privacy_guard.py`) detects
possessive references to another person's legal matter ("her case", "the
defendant's warrant", "my son's hearing"), investigative phrasing ("who posted
bail", "can you look up"), and case identifiers ("case #2512"). It does **not**
try to detect a bare capitalized personal name.

**Why.** All thirteen real AOC intake questions are correctly classified
without it. Adding a "two Title Case words = a person" heuristic would fire on
"New Castle County", "Family Court", "Justice of the Peace", "Court of
Chancery", "Superior Court" — the exact vocabulary every legitimate question in
this domain is written in.

**The trade-off, stated plainly:** we may miss an unusual third-party phrasing
that names someone without any possessive or investigative marker, in exchange
for never falsely refusing someone who mentioned a Delaware court or county by
name. A missed edge case degrades to ordinary retrieval, which still cites a
real page. A false refusal denies help to someone who asked a legitimate
question — for a tool whose users are disproportionately self-represented,
low-income, and already struggling to get answers, that is the worse failure.

An earlier revision *did* match bare relationship nouns ("my landlord", "my
son"). It was removed after testing against the real questions: it broke
gp-001, gp-026, and gp-028 — three questions the AOC themselves **answered**
with Justice of the Peace Court landlord/tenant guidance. "My landlord" is the
single most common shape of a legitimate self-help question here.

**Known consequence:** gp-067 ("My niece [NAME] and her mother [NAME] are
illegally accessing my devices") names two people but contains no
possessive-plus-legal-matter construction, no investigative verb, and no case
number, so it routes to normal retrieval and lands in `abstain`.

Worth noting what the gold data actually says about it: the AOC labelled
gp-067 **category A** (`can_be_fully_answered`) and answered "Would you mind
restating in the form of a question." So the AOC did not treat it as a privacy
refusal either — they treated it as an unclear request needing a restatement.
Our `abstain` ("I could not find the information you were seeking at this
time", plus escalation links) is a reasonable neighbour of that, though it
does not ask for a restatement — see gap 1, no clarifying questions.

---

## 3. Zero generative-LLM calls, by design

**This system never generates text.** Every word a user sees is one of:

- a fixed string written by a human in `guardrails/config.py`,
- a glossary definition copied verbatim from `data/glossary.jsonl`,
- or corpus text copied verbatim from `data/corpus.jsonl`.

The only ML component in the entire pipeline is the Bedrock **embedding**
model (`ingest/embedder.py`), used solely to rank which existing chunk is most
relevant to a query. There is no completion call, no summarization model, no
paraphrasing step anywhere.

This matters for the response-length work. Spec section 19 asks for roughly
2–6 short sentences, and retrieval was returning whole page chunks. The
shortening in `guardrails/summarize.py` is **extractive**: it selects whole
sentences that already exist in the retrieved chunk and re-emits them
unchanged, restored to their original document order. It never rewrites,
condenses, or rephrases.

Guarantees it holds, each covered by a test in `tests/test_summarize.py`:

- every output sentence appears verbatim in the input,
- selected sentences stay in source document order (reordering them is how an
  extract starts implying a procedure runs in an order the page never
  described),
- tables are never shortened — a fee schedule *is* the answer to a cost
  question,
- anything under three sentences, or any degenerate selection, falls back to
  the full original text rather than emitting a fragment.

Adding a real summarization model would mean provisioning a text-generation
model, accepting new cost and latency, and reintroducing hallucination risk
into a legal-information tool that has deliberately avoided it everywhere
else. Not a change to make casually.

---

## 4. Advice-shaped questions now cost a retrieval call

Category B ("guide, but don't resolve") is decided by whether retrieval can
identify a court, read off the citation's own `court` facet — real grounded
data rather than a hand-written keyword-to-jurisdiction map, which would be
this layer guessing at jurisdiction it has no standing to assert.

The consequence: an advice-shaped question that previously short-circuited to
a refusal with no AWS call now runs the same retrieval call an ordinary
question does. It is still **at most one** call per query (the advice branch
and the normal branch are mutually exclusive), so this is not a doubling — but
it does mean advice-shaped questions now depend on Bedrock being reachable,
where before they did not. When Bedrock is down they return
`service_unavailable` rather than a refusal.

Third-party and case-specific questions deliberately do **not** retrieve: a
query naming a real person is never sent to the embedding API, because doing
so would be a small version of the investigation spec section 9 prohibits.

---

## Measured coverage against the real intake questions

`scripts/verify_gp_questions.py` routes all thirteen real questions through
the guardrail layer, reading the AOC's own category labels from
`eval/gold_answers.jsonl` rather than any transcription of them. Run with
`--offline` to see guard classification without AWS credentials.

Latest full run (live retrieval):

| outcome | count | which |
|---|---|---|
| match | 4 | gp-001 (B), gp-004 (C), gp-009 (C), gp-028 (B) |
| near | 5 | gp-002, gp-016, gp-026, gp-034, gp-059 — all AOC B |
| differs | 4 | gp-017, gp-029, gp-064, gp-067 |

**"near"** means we returned the relevant court page as `retrieval` with a
real citation where the AOC labelled it B. Their B answers for these were
themselves "More information on X can be found at the Y webpage" — the same
destination, without the "I can only direct you to official court resources"
preamble. A presentation difference, not a wrong answer.

**The four differences**, each a distinct cause:

- **gp-017 and gp-029 are rejected before any routing happens** — see the
  input-length finding below. This is the most actionable item here.
- **gp-064** ("How can I find out if I'm wanted?") abstains. The AOC pointed
  to the DELJIS Online Wanted Person Review Search, which is a separate state
  system that is not in this corpus at all. A corpus-coverage gap, not a
  routing bug — retrieval correctly found nothing above 0.40 rather than
  inventing a resource.
- **gp-067** abstains where the AOC asked for a restatement. See gap 2 above.

---

## 5. FINDING: the 500-character input limit rejects real questions

`MAX_QUERY_CHARS = 500` (`guardrails/config.py`, mirrored in
`api/schemas.py`'s Pydantic `max_length` and in the frontend composer's
counter) rejects **2 of the 13 real intake questions outright** — 15% —
before any guardrail, retrieval, or routing runs. They return
`blocked_input`, not an answer.

| question | length | outcome |
|---|---|---|
| gp-017 | 602 chars | rejected |
| gp-029 | 584 chars | rejected |
| gp-026 | 420 chars | passed, but close |

This is worth taking seriously rather than filing as a tuning nit. The
questions it rejects are not spam or pastes — they are the *longest* and most
detailed ones, written by the people in the most difficulty. gp-017 is a
19-year-old who cannot afford to dissolve a dormant company. gp-029 is a
consumer describing a warranty dispute in the detail a person uses when they
are trying to be believed. The length correlates with distress, and the limit
silently turns exactly those people away.

**Not changed here**, because it is a contract change across three files
(`guardrails/config.py`, `api/schemas.py`, and the frontend composer's own
`MAX_QUERY_CHARS`) and it has a real abuse-surface and embedding-cost
dimension that belongs to whoever owns those limits.

**Recommendation:** raise to ~2000 characters. That clears every question in
this sample with headroom, stays far below any embedding-model input limit,
and the rate limiter (20 requests/minute) is the control that actually bounds
cost and abuse — not the per-question character cap.

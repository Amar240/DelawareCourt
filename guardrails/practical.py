"""F1: practical courthouse basics, ADA accommodations and interpreters.

Requirements 13, 14 and 15 of the v2 spec. The whole feature is one idea applied
consistently: **retrieval similarity is not support.**

`ingest.lookup.answer()` returns the best-scoring chunk above a 0.40 cosine
floor. For "what is a definition" that is the right test. For "can I bring my
phone into the Kent County Courthouse" it is not, because cosine search always
returns *something* — a page about courthouse amenities scores respectably
against a question about phones without saying one word about them. Answering
from that record would produce a fluent, cited, wrong statement about a security
policy, which is the specific failure this system exists to avoid.

So a record counts as support only if it matches the topic's `evidence` patterns
in `config.PRACTICAL_TOPICS` — it has to actually contain the topic. Everything
else here follows from that:

    no record contains the topic            -> abstain, log a gap   (13.3, 14.5, 15)
    records disagree for the same court     -> abstain, log a gap   (13.5, 14.6)
    topic varies by courthouse, none named  -> ask which            (13.4)
    otherwise                               -> answer from the record, court labelled

Two topics come out of this at or near zero support against the 306-page indexed
corpus — courtroom conduct (1 page, Justice of the Peace only) and building
access (effectively none). That is the point rather than a problem: those are
questions people ask that Delaware's site does not answer, and the system now
says so and records it instead of improvising.

**No generation.** Every word a user sees is either a fixed string from
`config` or a sentence lifted verbatim from a retrieved chunk. Same contract as
the rest of the answer path.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import (
    COURTHOUSE_ALIASES,
    PRACTICAL_ABSTAIN_TEXT,
    PRACTICAL_CLARIFY_TEXT,
    PRACTICAL_CONFLICT_TEXT,
    PRACTICAL_TOPICS,
)

# Compiled once at import. Each topic keeps its query and evidence patterns
# separate — see the config comment for why that distinction is the feature.
_TOPIC_RES = {
    name: {
        "query": re.compile(spec["query"], re.IGNORECASE),
        "evidence": re.compile(spec["evidence"], re.IGNORECASE),
    }
    for name, spec in PRACTICAL_TOPICS.items()
}

_COURT_RES = tuple(
    (re.compile(pattern, re.IGNORECASE), court)
    for pattern, court in COURTHOUSE_ALIASES.items()
)

# A sentence that tells the reader to do something. Requirements 14.2 and 14.3
# ask for "the first supported action" ahead of any other supported step, and
# this is how one is identified without a model: the earliest sentence in the
# supporting record that contains an instruction verb.
_ACTION_RE = re.compile(
    r"\b(?:call|contact|email|e-mail|submit|complete|file|request|ask|notify|"
    r"visit|apply|bring|arrive|inform|tell|speak (?:to|with)|reach out)\b",
    re.IGNORECASE,
)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")

# Content words, for matching a sentence against what was actually asked.
_WORD_RE = re.compile(r"[a-z][a-z'-]{3,}")
_QUERY_STOPWORDS = frozenset("""
about been before come does going have here into just know like make many more
most much need only over same some take tell than that them then there these
they this those want what when where which while will with your
""".split()) | frozenset("""
court delaware justice peace common plea superior supreme chancery family
county courthouse kent sussex castle leonard william
""".split())
# The second group is court and building names. They are stopwords HERE and
# nowhere else: `identify_court()` already handles which courthouse was meant,
# so leaving them in would mean "what are the Justice of the Peace Court hours"
# demands a sentence containing "justice" and "peace" — which the page stating
# the hours has no reason to repeat.

# Times, for the one topic where a conflict is mechanically checkable.
_TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\s*([ap])\.?m\.?", re.IGNORECASE)

# Polarity, for the rest. A record saying a thing is permitted and another
# saying it is prohibited is a conflict any reader would recognise; anything
# subtler than this is not detectable without a model and is not claimed.
_PERMIT_RE = re.compile(
    r"\b(?:are|is) (?:permitted|allowed)\b|\bmay (?:bring|carry|use|wear)\b|\byou can bring\b",
    re.IGNORECASE,
)
_PROHIBIT_RE = re.compile(
    r"\b(?:are|is) not (?:permitted|allowed)\b|\b(?:are|is) prohibited\b|"
    r"\bmay not (?:bring|carry|use|wear)\b|\bno (?:cell ?phones?|weapons?|cameras?) \b|"
    r"\bnot allowed\b",
    re.IGNORECASE,
)


@dataclass
class PracticalResult:
    """What F1 decided, and everything the caller needs to act on it.

    `decision` is one of:
      `not_practical`  — leave the query to the normal path, F1 has no opinion
      `answer`         — a supporting record was found; `text` is extracted from it
      `clarify`        — varies by courthouse and none was named (13.4)
      `abstain`        — no support, or sources conflict (13.3 / 13.5 / 14.5 / 14.6)
    """

    decision: str
    topic: str | None = None
    family: str | None = None
    text: str = ""
    citations: list = field(default_factory=list)
    court: str | None = None
    gap_reason: str | None = None
    searched_courts: list = field(default_factory=list)
    confidence: float | None = None


def classify(query: str) -> tuple[str, str] | None:
    """`(topic, family)` if the query reads as an F1 question, else `None`.

    First match wins, and `PRACTICAL_TOPICS` is ordered most specific first for
    exactly that reason. "Can I bring my service dog" matches both
    `items_to_bring` (on "bring") and `ada_accommodation` (on "service dog"),
    and the accommodation reading is the one that gets the person through the
    door — so ADA sits above the topic whose trigger word is the generic verb.
    `items_to_bring` is last for the same reason: "bring" is the loosest trigger
    in the set and would otherwise swallow half the others.

    A query matching several topics is answered on one, which requirement 13.2
    requires anyway ("answer only the supported requested topic").
    """
    for name, spec in PRACTICAL_TOPICS.items():
        if _TOPIC_RES[name]["query"].search(query):
            return name, spec["family"]
    return None


def identify_court(query: str) -> str | None:
    """The court facet named in the query, or `None` if the user named none."""
    for compiled, court in _COURT_RES:
        if compiled.search(query):
            return court
    return None


def supporting_records(topic: str, records: list) -> list:
    """The retrieved records that actually contain `topic`.

    The whole difference between this feature and "hope the top hit is right".
    A record that scores well but never mentions the topic is not support, and
    dropping it here is what makes an abstention truthful rather than a
    threshold artefact.
    """
    evidence = _TOPIC_RES[topic]["evidence"]
    return [r for r in records if evidence.search(r.get("text") or "")]


def _sentences(text: str) -> list:
    """Prose sentences only — markdown table rows are excluded.

    The chunker keeps tables atomic, so a chunk can be mostly `| label | value |`
    rows. Those are answers to a reader scanning a table and gibberish as a
    quoted sentence: the ADA page's accommodation form yields "| (Optional)
    Please identify any potential resources | |" as its best-scoring line. A
    table cell needs its header to mean anything, and a single extracted row
    has lost it.
    """
    return [
        s.strip() for s in _SENTENCE_SPLIT.split(text or "")
        if s.strip() and not s.strip().startswith("|")
    ]


def _stem(word: str) -> str:
    """Three suffix rules, and deliberately no more.

    Only enough to make a question meet the page that answers it:

        "cell phones are not permitted"  <-  "can I bring my cell phone"
        "parking is in the visitor lot"  <-  "where do I park"

    Without the plural rule the first pair never matches; without `-ing` the
    second never does. Both failures show up as an abstention on a question the
    corpus plainly answers.

    Everything stronger is left out on purpose. A real stemmer collapses
    "filing", "filed" and "file", and this module's whole premise is that loose
    matching is how a system ends up citing a page about police reports at
    someone asking about their phone. `-ed` is absent for the same reason —
    "permitted" would stem to "permitt" and match nothing anyway.

    The minimum-stem-length guards stop the rules eating short words: "bring"
    would otherwise become "br".
    """
    if word.endswith("ies") and len(word) > 5:
        return word[:-3] + "y"
    if word.endswith("ing") and len(word) > 6:
        return word[:-3]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _content_words(text: str) -> set:
    """Words worth matching a question against, singularised."""
    return {
        _stem(w) for w in _WORD_RE.findall((text or "").lower())
        if _stem(w) not in _QUERY_STOPWORDS and w not in _QUERY_STOPWORDS
    }


def extract_support(topic: str, record: dict, query: str,
                    action_first: bool = False) -> str:
    """The sentences of `record` that carry `topic` AND answer what was asked.

    Extractive, never generative — the same contract as `summarize.py`. Only
    sentences already present in the chunk are re-emitted, so a claim can always
    be traced to the cited page by searching for it.

    The topic test alone is not enough, and the failure is worth naming because
    it is subtle. "Can I bring my cell phone into Family Court" is an
    `items_to_bring` question, and a Family Court criminal-procedure page
    genuinely contains "a person must bring with him/her a copy of a police
    report" — real topic evidence, correctly cited, and a completely wrong
    answer to the question asked. Requirement 13.2 says answer only the
    supported *requested* topic, so a sentence also has to overlap what the user
    actually asked about.

    The rule: rank evidence sentences by how many of the query's content words
    they contain, and require the best one to share at least two (or one, if the
    question only had one content word to share). A sentence overlapping only on
    "bring" is not an answer about phones.

    A heuristic, and a shallow one — it has no idea that "phone" and "device"
    are related. It errs toward abstention, which is the direction this system
    should err in: a missed answer becomes a logged content gap, while a wrong
    one becomes a person turned away at a security desk.

    `action_first` implements requirements 14.2 and 14.3: for an ADA or
    interpreter question, the first supported *action* leads. Someone who needs
    an interpreter needs to know what to do first, not to read the program's
    history and find the instruction in paragraph four.
    """
    evidence = _TOPIC_RES[topic]["evidence"]
    hits = [s for s in _sentences(record.get("text") or "") if evidence.search(s)]
    if not hits:
        return ""

    asked = _content_words(query)
    if asked:
        scored = sorted(
            ((len(_content_words(s) & asked), -i, s) for i, s in enumerate(hits)),
            reverse=True,
        )
        floor = min(2, len(asked))
        if scored[0][0] < floor:
            return ""
        # Every sentence kept has to clear the same bar the best one did.
        # Keeping near-misses instead drags the wrong sentence back in: the page
        # above would answer "Cell phones are not permitted..." and then add "A
        # person must bring a copy of the police report", which is the sentence
        # the bar existed to exclude. Document order is restored so the answer
        # reads the way the page does.
        keep = {s for overlap, _, s in scored if overlap >= floor}
        hits = [s for s in hits if s in keep]

    if action_first:
        actions = [s for s in hits if _ACTION_RE.search(s)]
        if actions:
            lead = actions[0]
            hits = [lead] + [s for s in hits if s is not lead]

    # Three sentences is the ceiling the AOC spec sets for a display answer, and
    # a practical answer that runs longer stops being read on a phone.
    return " ".join(hits[:3])


def _hours_signature(text: str) -> frozenset:
    return frozenset(
        f"{int(h) % 12}:{m}{ampm.lower()}" for h, m, ampm in _TIME_RE.findall(text or "")
    )


def detect_conflict(topic: str, records: list, query: str = "") -> bool:
    """Do these same-court records contradict each other, detectably?

    Narrow on purpose, and the narrowness is the honest part. Two checks:

      * `courthouse_hours` — the records name disjoint, non-empty sets of times.
        Two pages giving different opening hours for the same court is a real
        conflict and a mechanical one.
      * everything else — one record says a thing is permitted and another says
        it is prohibited.

    Semantic disagreement beyond that needs a model to detect, and this system
    does not have one on the answer path by design. So this catches the
    conflicts that are checkable and does not pretend to catch the rest; the
    residual risk is a subtly inconsistent pair answered from one of them, which
    is the same risk the corpus itself carries.
    """
    if len(records) < 2:
        return False

    # Only records that actually yielded a supporting sentence can conflict.
    # Falling back to the whole chunk here produced false positives that were
    # worse than useless: an ADA page mentioning both "service animals are
    # permitted" and "weapons are not allowed" reads as self-contradictory to a
    # polarity check, and abstaining on it would withhold a correct answer over
    # two unrelated sentences.
    texts = [t for t in (extract_support(topic, r, query) for r in records) if t]
    if len(texts) < 2:
        return False

    if topic == "courthouse_hours":
        signatures = [s for s in (_hours_signature(t) for t in texts) if s]
        if len(signatures) < 2:
            return False
        return any(a.isdisjoint(b) for a, b in zip(signatures, signatures[1:]))

    permits = any(_PERMIT_RE.search(t) for t in texts)
    prohibits = any(_PROHIBIT_RE.search(t) for t in texts)
    return permits and prohibits


def _citation_of(record: dict) -> dict:
    return {
        "url": record.get("url", ""),
        "title": record.get("title", ""),
        "court": record.get("court", "general"),
    }


def evaluate(query: str, records: list) -> PracticalResult:
    """Apply requirements 13 and 14 to one query and its retrieved records.

    Order matters and mirrors the requirements' own precedence: identify the
    topic, keep only records that support it, ask about the courthouse when the
    answer would depend on one, abstain on conflict, and only then answer.
    """
    classified = classify(query)
    if classified is None:
        return PracticalResult(decision="not_practical")

    topic, family = classified
    spec = PRACTICAL_TOPICS[topic]
    searched = sorted({r.get("court") or "general" for r in records})

    supporting = supporting_records(topic, records)
    if not supporting:
        # 13.3 / 14.5. Nothing indexed contains this topic, whatever the top
        # hit's score was.
        return PracticalResult(
            decision="abstain", topic=topic, family=family,
            text=PRACTICAL_ABSTAIN_TEXT, gap_reason="no_supporting_source",
            searched_courts=searched,
        )

    named_court = identify_court(query)
    courts = sorted({r.get("court") or "general" for r in supporting})

    if named_court:
        scoped = [r for r in supporting if (r.get("court") or "general") == named_court]
        if not scoped:
            # 13.1: the claim must apply to the identified courthouse. We have
            # pages on the topic, but none for the building they asked about,
            # and answering from another court's page is precisely the
            # misattribution this requirement forbids.
            return PracticalResult(
                decision="abstain", topic=topic, family=family,
                text=PRACTICAL_ABSTAIN_TEXT,
                gap_reason="no_source_for_identified_court",
                searched_courts=searched, court=named_court,
            )
        supporting, courts = scoped, [named_court]

    elif spec["varies_by_courthouse"] and len(courts) > 1:
        # 13.4. Statewide topics (ADA, interpreters) skip this by configuration,
        # because there is no building-specific answer to disambiguate.
        return PracticalResult(
            decision="clarify", topic=topic, family=family,
            text=PRACTICAL_CLARIFY_TEXT, searched_courts=searched,
            citations=[_citation_of(r) for r in supporting[:3]],
        )

    if detect_conflict(topic, supporting, query):
        # 13.5 / 14.6. Both citations ride along so the operator — and the user
        # — can see the two pages that disagree.
        return PracticalResult(
            decision="abstain", topic=topic, family=family,
            text=PRACTICAL_CONFLICT_TEXT, gap_reason="source_conflict",
            searched_courts=searched, court=courts[0] if len(courts) == 1 else None,
            citations=[_citation_of(r) for r in supporting[:2]],
        )

    best = supporting[0]
    text = extract_support(topic, best, query,
                           action_first=family in {"ada", "interpreter"})
    if not text:
        # The record matched on evidence but no single sentence carried it —
        # the match was in a table row or a fragment. Abstaining beats quoting
        # a whole chunk and calling it an answer.
        return PracticalResult(
            decision="abstain", topic=topic, family=family,
            text=PRACTICAL_ABSTAIN_TEXT, gap_reason="no_extractable_sentence",
            searched_courts=searched,
        )

    return PracticalResult(
        decision="answer", topic=topic, family=family, text=text,
        citations=[_citation_of(best)],
        # 14.4: label the applicable court. `general` means a statewide page,
        # which is a real answer to "which court does this apply to".
        court=best.get("court") or "general",
        searched_courts=searched,
        confidence=best.get("score"),
    )

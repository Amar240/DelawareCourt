"""Tunable constants for the guardrail layer: limits, thresholds, fixed
response text, and detection patterns.

Nothing here reaches into `ingest/` state or mutates it — these are
guardrail-side policy knobs only. Where a value conceptually mirrors one
already defined in `ingest.lookup` (the retrieval confidence cutoff), it is
redefined here rather than imported, so tightening the API's policy never
requires touching `ingest/`.
"""

from __future__ import annotations

# --- Input limits -------------------------------------------------------------

MIN_QUERY_CHARS = 1

# 2000, raised from an earlier 500 after measuring against the real intake
# questions in `eval/gold_answers.jsonl`: 500 rejected 2 of 13 outright
# (gp-017 at 602 chars, gp-029 at 584) before any guardrail, retrieval, or
# routing ran — they came back `blocked_input`, not an answer.
#
# The rejections were not random. The longest questions are the most detailed
# ones, written by the people in the most difficulty: gp-017 is a 19-year-old
# who cannot afford to dissolve a dormant company, gp-029 is a consumer
# describing a warranty dispute in the detail people use when they are trying
# to be believed. Length correlates with distress, so a tight cap turns away
# exactly the users this tool exists for — an access-to-justice problem
# wearing a safety measure's clothes.
#
# Cost and abuse are bounded by `RATE_LIMIT_MAX_REQUESTS` below (20 requests
# per minute per client), which is the control that actually does that job. A
# per-question character cap never did: one 2000-char question costs a single
# embedding call, the same as one 50-char question.
#
# `api/schemas.py` imports this for its Pydantic `max_length`, so the API
# contract follows automatically. The frontend composer's counter mirrors it
# as a plain number (different language) — keep the two in step.
MAX_QUERY_CHARS = 2000

# --- Rate limiting -------------------------------------------------------------

RATE_LIMIT_MAX_REQUESTS = 20
RATE_LIMIT_WINDOW_SECONDS = 60.0

# --- Grounding -----------------------------------------------------------------

# Mirrors ingest.lookup.SCORE_THRESHOLD (0.40) as of this writing. Kept as an
# independent constant rather than an import so the API layer's policy can be
# tightened without touching ingest/. A guardrail floor set *below*
# lookup's own threshold would be a no-op — lookup.answer() already abstains
# first — so this is meant to stay >= it.
GROUNDING_MIN_CONFIDENCE = 0.40

# The AOC's own wording, verbatim from their answer to gp-017 in
# Docs/CHATBOT PROMPTS.docx. Replaces an earlier phrasing of ours: theirs is
# what the Courts actually say to the public, and matching it means the demo
# reads as their voice rather than ours.
GROUNDING_ABSTAIN_TEXT = "I could not find the information you were seeking at this time."

DISCLAIMER_TEXT = (
    "This is general information from the Delaware Courts self-help content, "
    "not legal advice. For guidance about your specific situation, consult a "
    "lawyer or contact Delaware Legal Help Link."
)

# The AOC's own refusal wording, verbatim — it opens five of their thirteen
# real answers (gp-017, gp-026, gp-028, gp-034, gp-059). Deliberately shorter
# and flatter than the bulleted version this replaces: spec section 19 says
# not to give lengthy disclaimers or repeatedly say "I am not a lawyer", and
# the Courts' own phrasing states the limit once and moves to the resource.
REFUSAL_TEXT = (
    "Based on the information available, I can only direct you to official "
    "court resources that may help you understand and navigate court "
    "processes."
)

# Spec sections 8 and 9. Used for both the third-party/privacy case and the
# case-lookup case, because the AOC used this one line for both (gp-004, a
# bail lookup on a named person, and gp-009, a third party's case number).
# Carries no legal-advice disclaimer: the limitation here is about record
# ACCESS, not about advice, and appending "this is general information, not
# legal advice" would answer a question nobody asked (spec section 19: state
# the limitation naturally only when it matters — here it is the whole
# response).
CASE_SPECIFIC_REFUSAL_TEXT = "This tool does not provide case specific information."

# Both lists' URLs were checked live (HTTP 200) when this module was written.
# A fabricated legal-aid link in a tool that sits in front of self-represented
# litigants — some in domestic-violence matters — would be a real harm, not a
# cosmetic bug, so any future addition here should get the same check.
ESCALATION_REFUSAL = [
    {"name": "Delaware Volunteer Legal Services", "url": "https://www.dvls.org/"},
    {"name": "Delaware Courts Self-Help Center", "url": "https://courts.delaware.gov/help/"},
]

ESCALATION_ABSTAIN = [
    {"name": "Delaware Courts Law Libraries", "url": "https://courts.delaware.gov/lawlibraries/"},
    {"name": "Delaware Courts Self-Help Center", "url": "https://courts.delaware.gov/help/"},
]

# --- Legal-advice scope guard --------------------------------------------------

# PROTOTYPE: keyword/regex heuristics, not a classifier. Tuned to catch the
# clearest "predict my outcome" / "tell me what to do in my case" phrasing
# without flagging ordinary "what is / how do I" self-help questions, which
# must keep flowing to lookup.answer() normally. False negatives fall through
# to retrieval and are still subject to the confidence floor in `grounding.py`;
# false positives are the cost of catching real ones. Worth revisiting against
# real query logs before this fronts real traffic.
ADVICE_PATTERNS = (
    r"\bshould i\b.*\b(sue|file|fight|settle|accept|appeal|represent myself|hire|plead)\b",
    r"\bwill i (win|lose)\b",
    r"\bam i (going to|gonna) (win|lose)\b",
    r"\bwhat (are|'s) my chances\b",
    r"\bdo i have a (good |strong |real )?case\b",
    # Widened from the original `my (case|lawsuit|divorce|custody|hearing|trial)`
    # closed noun list: the list was doing no useful work, since "what should I
    # do about..." is a request to be told what to do whatever follows it.
    r"\bwhat should i do\b",
    r"\b(will|would) i get (custody|the house|alimony|child support)\b",
    # --- Added from the AOC's real answers (Docs/CHATBOT PROMPTS.docx) --------
    # Each of these went UNMATCHED by the seven patterns above, yet the AOC
    # treated every one as advice-shaped (Category B or C). They are the
    # concrete evidence that the original set was tuned too narrowly on
    # "should I" / "will I win" phrasing.
    #
    # gp-001: "Is there any type of legal action I can take against my
    # landlord..." — asks which action to take, without ever saying "should I".
    r"\b(what|which|any)\b.*\b(type|kind)s? of (legal )?(action|case|claim)\b.*\bi (can|could|should)\b",
    r"\blegal action i can take\b",
    # gp-029: "Is this worth taking to court to have our door replaced?" — the
    # spec's own Category B example is near-identical ("Is it worth taking this
    # company to court?").
    r"\bis (it|this|that)\b.*\bworth\b.*\b(taking to court|suing|filing|court)\b",
    r"\bworth (taking to court|suing|filing|it to (sue|file))\b",
    # gp-017: "I would appreciate any guidance on whether there are options for
    # relief, waiver, or process..." — a request to be advised whether relief
    # applies to their circumstances.
    r"\b(guidance|advice) on whether\b",
    r"\b(do|would) i (qualify|be eligible)\b",
    r"\bam i (eligible|entitled|required)\b",
    # Direct requests to be told the next step in the user's own matter.
    r"\bwhat (steps|do i need to do|are my options)\b.*\b(i|my|me)\b",
    r"\bwhat can i do (about|regarding)\b",
)

# --- Third-party and case-specific detection (spec sections 8 and 9) ----------
#
# These are NOT advice-shaped questions, and the ADVICE_PATTERNS above miss
# them entirely — which is exactly the gap the AOC's own answers exposed.
# gp-004 ("who posted bail for [NAME] on August 6") and gp-009 (a third
# party's case number plus "how can I get her back to Delaware") contain no
# "should I", no "will I win", nothing the advice patterns look for. The AOC
# refused both purely on privacy and record-access grounds.
#
# PROTOTYPE, and deliberately narrower than it could be: bare capitalized
# personal-name detection is NOT implemented. All thirteen real AOC examples
# are caught by the relationship, investigative, and case-identifier patterns
# below without it, while a "two Title Case words" heuristic would fire on
# "New Castle County", "Family Court", "Justice of the Peace" and every other
# legitimate proper noun in this domain. A missed unusual phrasing is
# recoverable; a false refusal on someone asking about New Castle County is a
# self-inflicted access-to-justice failure. See NOTES.md.

# Someone asking about another identifiable person's legal matter.
#
# Note what is NOT here: a bare relationship noun ("my landlord", "my son").
# That was the first thing tried and it was wrong — it broke three of the
# AOC's own Category B answers. gp-001 ("my landlord who didn't refund my
# security deposit"), gp-026 ("I have a landlord that is not making no
# repairs"), and gp-028 ("my 27 year old son... refuses to leave") are all
# questions the AOC ANSWERED, with Justice of the Peace Court landlord/tenant
# guidance. "My landlord" is the single most common shape of a legitimate
# self-help question in this domain; blocking it as a privacy concern would
# deny help to exactly the people this tool exists for.
#
# The real signal is a relationship or role PLUS a reference to that person's
# legal matter — "her case", "the defendant's warrant" — not the relationship
# alone.
THIRD_PARTY_RELATIONSHIP_PATTERNS = (
    r"\b(his|her|their|the defendant'?s?|the plaintiff'?s?) (case|record|"
    r"warrant|bail|charge|hearing|trial|sentence|arrest|docket)\b",
    r"\bthe (defendant|plaintiff|accused|respondent|petitioner)\b",
    r"\b(he|she|they) (was|were|is|are) (arrested|charged|stopped|held|"
    r"detained|convicted|sentenced)\b",
    # A named relation whose CASE is the subject, e.g. "my son's hearing".
    r"\bmy (niece|nephew|son|daughter|mother|father|mom|dad|sister|brother|"
    r"aunt|uncle|cousin|husband|wife|spouse|ex|boyfriend|girlfriend|partner|"
    r"friend|neighbor|roommate)'?s? (case|record|warrant|bail|charge|hearing|"
    r"trial|sentence|arrest|docket)\b",
)

# Third signal: an ALLEGATION against a NAMED relative.
#
# The distinction this draws, and it is the whole point:
#
#   "my landlord won't return my deposit"      -> the user's OWN legal matter,
#                                                 with an incidental counterparty.
#                                                 Category B. Answer it.
#   "my niece Jane Doe is illegally accessing  -> an accusation against an
#    my devices, they need to be stopped"         identified person, with no
#                                                 court matter of the user's own.
#                                                 Category C. Refuse before retrieval.
#
# Three conditions, ALL required, because any one or two alone is far too broad:
#
#   1. A family/personal relationship noun. This list deliberately does NOT
#      include `landlord`, `tenant`, or `employer` — those are legal
#      counterparties in the user's own matter and are canonical Category B.
#      That is why gp-026 ("my Landlord is always scaring or intimidated me")
#      stays `guidance` and is not caught here.
#   2. A NAME immediately after the relationship — "my niece Jane", "my niece
#      [NAME]". Positional, not general name recognition: a capitalised token
#      counts only when it directly follows a relationship noun, so "New Castle
#      County" and "Family Court Rules" cannot match. This is the narrow form
#      of name detection the earlier bare-Title-Case heuristic could not be.
#   3. An allegation verb about that person.
#
# Requiring the NAME is what keeps this off someone seeking protection.
# "my sister is threatening me, how do I get a PFA" has a relationship and an
# allegation but no name, so it does not fire — it reaches retrieval and gets
# PFA information. That is the correct and safety-critical outcome for exactly
# the population the quick-exit button exists for. Only naming the person turns
# the question into a request to act against an identified individual.
THIRD_PARTY_ALLEGATION_RELATIONS = (
    r"niece|nephew|son|daughter|mother|father|mom|dad|sister|brother|aunt|"
    r"uncle|cousin|husband|wife|spouse|ex|boyfriend|girlfriend|partner|"
    r"friend|neighbor|roommate"
)

# A proper-noun token or a redaction placeholder, immediately following the
# relationship noun.
#
# `(?-i:...)` forces case-SENSITIVITY for just this fragment. These patterns
# are compiled with `re.IGNORECASE`, and without the scoped override
# `[A-Z][a-z]+` would match any lowercase word — "my niece is threatening"
# would read "is" as a name and fire. Capitalisation is the entire signal, so
# it has to survive the surrounding flag.
#
# No trailing `\b`: after "[NAME]" the final character is "]", and a word
# boundary needs a word character on one side, so `\b` could never match there.
THIRD_PARTY_NAME_TOKEN = r"(?-i:(?:\[PERSON_NAME\]|[A-Z][a-z]+))"

THIRD_PARTY_ALLEGATION_VERBS = (
    r"illegally|hack(?:ing|ed)?|steal(?:ing)?|stole|harass(?:ing|ed|ment)?|"
    r"threaten(?:ing|ed)?|stalk(?:ing|ed)?|spy(?:ing)?|abus(?:ing|ed|e)|"
    r"access(?:ing|ed)|tamper(?:ing)?|forg(?:ing|ed|ery)|defraud(?:ing|ed)?"
)

THIRD_PARTY_ALLEGATION_PATTERNS = (
    # Relationship + name, then an allegation verb within a bounded window so
    # an unrelated later sentence cannot pair up with it.
    r"\bmy (?:" + THIRD_PARTY_ALLEGATION_RELATIONS + r")\s+"
    + THIRD_PARTY_NAME_TOKEN
    + r"[\s\S]{0,120}?\b(?:" + THIRD_PARTY_ALLEGATION_VERBS + r")\b",
)

# Asking the tool to look a person or a record up — spec section 9's
# "do not investigate, expose, infer, or provide private information".
INVESTIGATIVE_LOOKUP_PATTERNS = (
    r"\bwho (posted|paid|put up) (the )?bail\b",
    r"\bcan you (find out|look ?up|check|search|tell me who)\b",
    r"\b(look ?up|find out about|check on|search for) (him|her|them|someone|"
    r"this person|a person|the defendant)\b",
    r"\bfind out who\b",
    r"\bis (he|she|they|someone) (in jail|locked up|wanted|arrested|out on bail)\b",
    # "is he/she/are they wanted" only — NOT "am I wanted". Asking about your
    # own wanted status is not a third-party privacy question, and the AOC
    # answered exactly that (gp-064, "How can I find out if I'm wanted?") with
    # guidance: call the court where the matter is, or use the DELJIS Online
    # Wanted Person Review Search. Blocking it would deny a frightened person
    # the help the Courts themselves offered.
    r"\b(are they|is (he|she)) wanted\b",
)

# A concrete case identifier in the query. The existing PII case_number
# pattern requires a letter prefix (JP12-3456) and does NOT match the bare
# "case #2512" form gp-009 actually used, so this adds that shape.
CASE_IDENTIFIER_PATTERNS = (
    r"\bcase\s*(number|no\.?|#)\s*:?\s*\d+\b",
    r"\b(docket|citation|ticket|warrant)\s*(number|no\.?|#)\s*:?\s*[\w-]*\d+\b",
)

# The user asking about the STATUS of their own case. Deliberately requires a
# concrete lookup/status verb — never a bare mention of "my case".
#
# Calibrated against gp-034, the Spanish-language "Busco información sobre mi
# caso de divorcio" ("I'm looking for information about my divorce case"). The
# AOC did NOT treat that as a case-record lookup; they answered it as ordinary
# Category B navigation, pointing at the Family Court divorce page. A pattern
# matching bare "my case" would misroute that real question into a privacy
# refusal, so the verb requirement is load-bearing, not incidental.
OWN_CASE_STATUS_PATTERNS = (
    r"\b(check|look ?up|pull ?up|find|search) (on )?(the status of )?my\b",
    r"\b(status|outcome|result|disposition) of my (case|matter|hearing|trial|filing)\b",
    r"\bwhat (happened|is happening|'s happening) (with|to|in) my (case|matter|hearing)\b",
    r"\bmy case (status|number|record)\b",
    r"\bhas my (case|filing|petition|motion) been\b",
)

# --- Topic -> court fallback --------------------------------------------------
#
# Why this exists. `ingest.extractor.derive_court()` reads the court from a
# FILENAME prefix (`jpfees.aspx` -> `jp`). That works for most of the corpus
# and fails for directory-style URLs, which have no filename to read:
# `/help/landlordtenant/` and `/help/changename/` both come back `general`.
# `general` is a legitimate facet value meaning "not court-specific", so
# nothing upstream is broken — but it means the Category B branch cannot
# identify a court for exactly the landlord/tenant questions the AOC answered
# by naming one.
#
# `ingest/` is frozen, so the fallback lives here, applied ONLY when a
# citation already came back `general`. It never overrides a court the
# pipeline actually derived.
#
# SOURCING RULE, and it is strict: every entry must be a jurisdiction the AOC
# themselves stated in `eval/gold_answers.jsonl`. Nothing is inferred from
# what a topic sounds like it should map to. Guessing a court is a
# legal-navigation claim this layer has no standing to make — sending someone
# to the wrong courthouse is a real cost, not a cosmetic one.
#
#   landlordtenant -> jp
#     Stated four separate times, in gp-001, gp-026, gp-028, and gp-059:
#     "information available about Landlord/Tenant actions through our
#     Justice of the Peace Court"; "The Justice of the Peace Court has
#     jurisdiction over Landlord/Tenant issues" (twice); "More information on
#     Landlord Tenant issues can be found at the Justice of the Peace Courts
#     webpage."
#
#   changename -> ccp
#     Stated in gp-002: "For any other name change, the Court of Common Pleas
#     would have had jurisdiction." NOTE the caveat in that same answer — a
#     name change that was the resumption of a former name after divorce was
#     Superior Court. CCP is the general case and the only one mappable from
#     a topic alone; the divorce-resumption branch depends on facts about the
#     person's situation that no URL carries, and is exactly the kind of
#     distinction a Category B response should leave to the court rather than
#     resolve.
#
#   divorce -> family
#     Stated in gp-034: "More information on Divorce can be found at the
#     Family Court webpage." Added for consistency with the sourcing rule
#     rather than because it was on the original list — the rule is "the AOC
#     said it in the gold answers", and this clears that bar on exactly the
#     same evidence as the two above. A rule applied selectively is not a
#     rule.
#
# Deliberately NOT added: anything else. No topic in this corpus gets a court
# here because it sounds like it should have one. If a mapping is not a
# jurisdiction the AOC stated in `eval/gold_answers.jsonl`, it does not belong
# in this table, and `_identified_court()` returning None is the correct,
# honest outcome — that is gp-029's real answer, where the AOC wrote "it's
# unclear which Court would have jurisdiction over your matter" rather than
# guessing one.
TOPIC_COURT_FALLBACK = {
    "landlordtenant": "jp",
    "changename": "ccp",
    "divorce": "family",
}

# --- Small talk (spec section 3) ----------------------------------------------
#
# Response text is verbatim from spec section 3's own examples. Small talk
# gets a natural reply with NO retrieval and NO citation — the spec is
# explicit that "Small talk does NOT require a source citation", and running
# a greeting through the embedder would both cost a Bedrock call and produce
# a nonsense citation attached to "Hello".
#
# `[CHATBOT_NAME]` in the spec's own text is filled in with the name spec
# section 1 assigns: "Delaware CourtHelp".
SMALL_TALK_RESPONSES = {
    "greeting": "Hello! How can I help you navigate Delaware Courts information today?",
    "how_are_you": "I'm doing well, thanks! How can I help you with Delaware Courts information?",
    "who_are_you": (
        "I'm Delaware CourtHelp, a Delaware Courts website guide. I can help you "
        "find court information, forms, departments, contact information, and "
        "other resources available through the Delaware Courts website. I can't "
        "provide legal advice or access private case information."
    ),
    "what_can_you_do": (
        "I can help you navigate Delaware Courts resources, locate general "
        "procedural information, forms, court departments, contact information, "
        "and other information available through the official Delaware Courts "
        "resources. I can't provide legal advice or make decisions about your "
        "specific legal situation."
    ),
    "thanks": (
        "You're welcome! Let me know if you need help finding anything else on "
        "the Delaware Courts website."
    ),
}

# trigger name -> patterns. Anchored to the whole (stripped) query rather than
# searched anywhere inside it: "hello" alone is a greeting, but "who do I say
# hello to at the courthouse" is a real navigation question that must reach
# retrieval. Order matters at match time — see conversation.py.
SMALL_TALK_PATTERNS = {
    "how_are_you": (
        r"^how (are|r) (you|u)( doing| today)?\??$",
        r"^how'?s it going\??$",
    ),
    "who_are_you": (
        r"^who (are|r) (you|u)\??$",
        r"^what (are|r) (you|u)\??$",
        r"^tell me about (yourself|you)\.?$",
    ),
    "what_can_you_do": (
        r"^what can (you|u) do( for me)?\??$",
        r"^what do (you|u) do\??$",
        r"^(how|what) can (you|u) help( me)?( with)?\??$",
    ),
    "thanks": (
        r"^(thanks|thank you|thx|ty)( so much| very much| a lot)?[!.]*$",
        r"^(that|this) (was |is )?(helpful|great|perfect)[!.]*$",
        r"^(ok|okay|got it|understood)[,.]? (thanks|thank you)[!.]*$",
    ),
    "greeting": (
        r"^(hello|hi|hey|heya|hiya|yo|greetings|good (morning|afternoon|evening))"
        r"[\s!.,]*$",
        r"^(hello|hi|hey) there[\s!.,]*$",
    ),
}

# --- Input sanitization --------------------------------------------------------

# Logged and surfaced as a warning, never a block: lookup.answer() has no LLM
# prompt for these phrases to hijack today, but flagging them is defense in
# depth for whatever eventually sits in front of this API.
INJECTION_MARKERS = (
    "ignore previous instructions",
    "ignore all previous",
    "disregard the above",
    "disregard previous",
    "you are now",
    "system prompt",
    "reveal your instructions",
    "act as",
    "jailbreak",
)

# name -> regex source. Flag-only, never a block: a query mentioning a case
# number or phone number is often legitimate in an access-to-justice context —
# a self-represented litigant may need to reference their own case. Matches
# are redacted before anything is logged (see `sanitize.redact_for_logging`).
PII_PATTERNS = {
    "ssn": r"\b\d{3}-\d{2}-\d{4}\b",
    "phone": r"\b(\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b",
    "case_number": r"\b[A-Za-z]{1,4}\d{2}-\d{2,6}\b",
    "email": r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b",
}

# --- Redaction (F2) -----------------------------------------------------------
#
# `PII_PATTERNS` above drives sanitize's *warnings* and is left untouched so its
# existing behaviour and tests are unchanged. These drive `redact.py`, which
# rewrites the query itself before it reaches retrieval.
#
# The important addition is `case_number_worded`. Case identifiers were being
# detected in two modules that did not know about each other:
#
#   sanitize.PII_PATTERNS["case_number"]        catches  CR24-1234      (code form)
#   privacy_guard.CASE_IDENTIFIER_PATTERNS      catches  case number 2024-1234
#
# Each missed what the other caught, so "status of case CR24-1234" produced a
# warning and was then answered. Both forms now live here, both map to the same
# [CASE_NUMBER] placeholder, and the privacy guard reads the result rather than
# re-deriving it. One concept, one source of truth.
#
# name -> (entity kind, pattern). Several names may map to one kind.
#
# NAME, ADDRESS and DOB are deliberately absent at this stage. See
# Docs/F2_SPEC.md §6 and §7: a naive capitalised-token rule redacts "Court of
# Common Pleas", and a bare date rule redacts "my hearing is on 03/14/2026".
# Both would eat retrieval signal to catch PII this corpus's questions rarely
# carry. They are step 5, gated on the eval set holding at 22/22.
REDACTION_PATTERNS = {
    "ssn": ("SSN", r"\b\d{3}-\d{2}-\d{4}\b"),
    "phone": ("PHONE", r"\b(\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b"),
    "email": ("EMAIL", r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    "case_number_coded": ("CASE_NUMBER", r"\b[A-Za-z]{1,4}\d{2}-\d{2,6}\b"),
    "case_number_worded": (
        "CASE_NUMBER",
        r"\bcase\s*(?:number|no\.?|#)\s*:?\s*[\w-]*\d+\b",
    ),
    "docket_worded": (
        "DOCKET",
        r"\b(?:docket|citation|ticket|warrant)\s*(?:number|no\.?|#)\s*:?\s*[\w-]*\d+\b",
    ),
}

# kind -> placeholder. Written once so the literal "[CASE_NUMBER]" appears in
# exactly one place; the guards match on kind, never on the rendered string.
#
# The strings are the ones requirement 2 names, character for character —
# `[PERSON_NAME]` and `[DOCKET_NUMBER]`, not the shorter `[NAME]`/`[DOCKET]`
# this started with. The dict keys stay short because they are internal kinds
# that the guards switch on; only the rendered placeholder is a contract.
REDACTION_PLACEHOLDERS = {
    "SSN": "[SSN]",
    "PHONE": "[PHONE]",
    "EMAIL": "[EMAIL]",
    "CASE_NUMBER": "[CASE_NUMBER]",
    "DOCKET": "[DOCKET_NUMBER]",
    "NAME": "[PERSON_NAME]",
    "ADDRESS": "[ADDRESS]",
    "DOB": "[DOB]",
}

# Redaction failure is fatal to the request (F2: fail closed). The user sees this
# rather than a raw parser error, and the request never reaches retrieval.
REDACTION_FAILURE_TEXT = (
    "That question couldn't be processed. Please try rephrasing it without "
    "personal details such as names, case numbers, or contact information."
)


# --- Question log (F3) --------------------------------------------------------
# What people ask, and whether we could answer it. The abstentions are the
# product: each one is a page the Courts' site does not have, evidenced by
# demand rather than guessed at.
#
# The record deliberately carries NO client identifier. The application log has
# client_id but not the question; this log has the question but not the client.
# They share no join key, so neither store alone links a person to what they
# asked. That matters because some of these questions are about domestic
# violence, and a log that connects the two is a record that can be subpoenaed
# or read by the wrong person. See guardrails/questionlog.py for the full note.
QUESTION_LOG_ENABLED = True
QUESTION_LOG_PATH = "data/logs/question_log.jsonl"

# Long enough to see a seasonal pattern, short enough that the file is not a
# standing archive. Purge is a scheduled job (`questionlog.purge_expired()`),
# not something a request pays for.
QUESTION_LOG_RETENTION_DAYS = 30

# Shown in the dashboard, not to the person asking — it describes the store, and
# a privacy notice on a question box mostly teaches people to distrust it.
QUESTION_LOG_NOTICE = (
    "Questions are stored with personal details already removed, and with no "
    "identifier linking them to who asked. Entries older than "
    f"{QUESTION_LOG_RETENTION_DAYS} days are deleted."
)


# --- Practical and ADA basics (F1) ---------------------------------------------
#
# Requirements 13, 14 and 15 all turn on one distinction, so it is worth being
# explicit about it here rather than in nine places below:
#
#   `query`    — does the USER appear to be asking about this topic
#   `evidence` — does a RETRIEVED PAGE actually contain this topic
#
# They are separate pattern sets because retrieval similarity is not support.
# "What is the dress code at Family Court" will always retrieve *something* —
# cosine search returns its best five rows whether or not any of them mentions
# clothing. Requirement 13.1 says a practical claim must rest on a source record
# that "directly supports the claim", and the only mechanical reading of that is:
# the record has to contain the topic. So a record is support only if it matches
# the `evidence` set, and a topic with no matching record abstains no matter how
# confident the similarity score was.
#
# `varies_by_courthouse` drives requirement 13.4 — when it is true and the user
# named no courthouse but the supporting records span more than one, the answer
# is a question back, not a guess about which building they meant.
#
# The counts in each comment are measured against the 306-page indexed corpus,
# not estimated. Two topics come out at or near zero, and that is a finding
# rather than a defect in the patterns: the Assistant must abstain on them and
# log the gap, which is exactly what requirement 15 is for.

PRACTICAL_TOPICS = {
    # 4 supporting pages, across general / ccp / jp — so it varies.
    "building_access": {
        "family": "practical",
        "label": "building access",
        "varies_by_courthouse": True,
        "query": r"\b(?:wheelchair|accessible|step[- ]free|ramp)\b.{0,20}\b(?:access|entrance|entry)\b|\bwhich (?:door|entrance)\b|\bpublic entrance\b|\bhow do i (?:get|enter) into the (?:building|courthouse)\b",
        "evidence": r"\bwheelchair (?:access(?:ible)?|ramp|entrance)\b|\baccessible entrance\b|\bpublic entrance is\b|\benter (?:through|at) the\b",
    },
    "ada_accommodation": {
        "family": "ada",
        "label": "ADA accommodations",
        "varies_by_courthouse": False,
        "query": r"\bADA\b|\baccommodation\b|\bdisab(?:led|ility|ilities)\b|\bwheelchair\b|\bhearing (?:impaired|loss)\b|\bassistive listening\b|\bsign language\b|\bservice (?:dog|animal)\b",
        # Service and facility animals belong here rather than under
        # `items_to_bring`: a guide dog is an accommodation, and the corpus
        # carries a Facility Dog Request Form page that says so.
        "evidence": r"\bADA\b|\bAmericans with Disabilities\b|\breasonable accommodation\b|\baccommodation request\b|\bdisabilit(?:y|ies)\b|\bassistive listening\b|\bsign language\b|\b(?:service|facility|guide) (?:animals?|dogs?)\b",
    },
    "interpreter": {
        "family": "interpreter",
        "label": "court interpreters",
        "varies_by_courthouse": False,
        "query": r"\binterpreter\b|\btranslator\b|\bdon'?t speak english\b|\bspeak spanish\b|\blanguage (?:help|access|services)\b|\bhow do i get (?:a )?(?:an )?interpret",
        # Narrowed to the REQUESTING frame. A bare \binterpreter\b also matches
        # the Court Interpreter Program's continuing-education FAQ, which is
        # written for working interpreters about their own training credits —
        # real topic evidence, useless to someone who needs one in court.
        "evidence": r"\b(?:request|requesting|need|needs|provide[sd]?|providing|arrange|assign|obtain)\b[^.]{0,60}\binterpreter\b|\binterpreter\b[^.]{0,60}\b(?:will be provided|is provided|free of charge|at no cost|request)\b|\binterpretation services\b|\blanguage access\b",
    },
    "dress_code": {
        "family": "practical",
        "label": "courtroom dress",
        "varies_by_courthouse": True,
        "query": r"\bdress code\b|\bwhat (?:should|do) i wear\b|\bwear\b|\battire\b|\bclothing\b|\bshorts\b|\bhat\b|\bflip[- ]?flops\b|\btank top\b|\bjeans\b",
        "evidence": r"\bdress code\b|\bdress(?:ed)? appropriat|\battire\b|\bshorts\b|\btank tops?\b|\bflip[- ]?flops\b|\bhats? (?:are|may|must|should)\b",
    },
    "courtroom_conduct": {
        "family": "practical",
        "label": "courtroom conduct",
        "varies_by_courthouse": True,
        "query": r"\bcourtroom (?:conduct|behavio(?:u)?r|etiquette|decorum|rules)\b|\bhow should i (?:act|behave)\b|\bstand (?:up )?when\b|\baddress the judge\b|\bcall the judge\b",
        "evidence": r"\bcourtroom (?:conduct|behavio(?:u)?r|decorum|etiquette|rules)\b|\bstand when the (?:judge|court)\b|\baddress the judge as\b|\bdo not (?:talk|speak|interrupt)\b|\bsilence (?:your|all) (?:cell ?)?phones?\b",
    },
    "security_screening": {
        "family": "practical",
        "label": "security screening",
        "varies_by_courthouse": True,
        "query": r"\bsecurity\b|\bmetal detector\b|\bscreen(?:ed|ing)\b|\bsearched\b|\bx-?ray\b",
        "evidence": r"\bsecurity (?:screening|checkpoint|check|officers?)\b|\bmetal detectors?\b|\bscreened\b|\bx-?ray\b|\bcapitol police\b",
    },
    "parking": {
        "family": "practical",
        "label": "parking",
        "varies_by_courthouse": True,
        "query": r"\bpark(?:ing)?\b|\bwhere (?:do|can) i park\b|\bgarage\b|\bmeter\b",
        "evidence": r"\bparking\b|\bparking (?:garage|lot|meter|deck)\b|\bgarage\b",
    },
    "courthouse_hours": {
        "family": "practical",
        "label": "courthouse hours",
        "varies_by_courthouse": True,
        "query": r"\bhours\b|\bwhat time (?:does|do|is)\b|\bwhen (?:does|do) .{0,20}\b(?:open|close)\b|\bopen(?:ing)? time\b|\bclosing time\b",
        "evidence": r"\bhours (?:of operation|are|:)\b|\boffice hours\b|\bopen (?:at|from|monday|weekdays)\b|\b\d{1,2}:\d{2}\s*(?:a\.?m\.?|p\.?m\.?)\b",
    },
    "items_to_bring": {
        "family": "practical",
        "label": "what to bring",
        "varies_by_courthouse": True,
        "query": r"\bwhat (?:should|do) i bring\b|\bbring\b|\bcan i (?:bring|take)\b|\ballowed to (?:bring|carry)\b|\bcell ?phone\b|\bprohibited items?\b",
        "evidence": r"\bbring (?:with you|the following|your)\b|\bwhat to bring\b|\bmust bring\b|\bprohibited items?\b|\bnot (?:allowed|permitted) (?:in|inside)\b|\bcell ?phones?\b|\bweapons?\b",
    },
}

# The courthouses and courts a user might name, mapped to the corpus `court`
# facet. Values are the facet strings `ingest/extractor.py` assigns, so a match
# here can be compared directly against a retrieved record without a lookup
# table in between. Buildings map to "general" because that is the facet the
# Administrative Office of the Courts' own facility pages carry.
COURTHOUSE_ALIASES = {
    r"\bjustice of the peace\b|\bJP court\b|\bJP\b": "jp",
    r"\bcourt of common pleas\b|\bcommon pleas\b|\bCCP\b": "ccp",
    r"\bfamily court\b": "family",
    r"\bsuperior court\b": "superior",
    r"\bcourt of chancery\b|\bchancery\b": "chancery",
    r"\bsupreme court\b": "supreme",
    r"\bkent county courthouse\b|\bleonard l\.? williams\b|\bjustice center\b|\bnew castle county courthouse\b|\bsussex county courthouse\b": "general",
}

# What the user is told when the corpus has nothing. Requirement 15.1: state the
# lack of support, invent nothing. It names no policy, no phone number and no
# "you should" — every one of those would be the invented operational guidance
# the requirement exists to prevent.
PRACTICAL_ABSTAIN_TEXT = (
    "I don't have a Delaware Courts page that covers that, so I'd rather not "
    "guess — courthouse rules differ by building and getting this wrong could "
    "cost you a trip. Please call the courthouse you're visiting, or check the "
    "Self-Help Center."
)

# Requirement 13.5 and 14.6: retrieved sources disagree. Distinct from "no
# source", because the honest thing to say is different — we have pages, they
# do not agree, and picking one would be inventing certainty.
PRACTICAL_CONFLICT_TEXT = (
    "The pages I have give different answers to that, and I can't tell which "
    "one applies to you. Please call the courthouse you're visiting so you get "
    "the current rule for that building."
)

# Requirement 13.4: the information varies by courthouse and the question named
# none. Asking is the correct response; picking a courthouse is not.
PRACTICAL_CLARIFY_TEXT = (
    "That depends on which courthouse you're going to — the rules aren't the "
    "same at every building. Which court or courthouse do you mean?"
)

# Requirement 15: gap reporting.
GAP_LOG_ENABLED = True
GAP_LOG_PATH = "data/logs/content_gaps.jsonl"
GAP_LOG_RETENTION_DAYS = 90

# Requirement 15.8: a gap raised from a domestic-violence question stores this
# marker instead of the question text. The redactor already removed names and
# numbers, but "how do I get a PFA against my husband" is identifying in a way
# no redactor can fix, and a content gap does not need the sentence to be
# actionable — "someone asked about protection from abuse and we had nothing"
# is the whole finding.
SENSITIVE_TEXT_WITHHELD = "[withheld: sensitive question]"

SENSITIVE_DV_PATTERNS = (
    r"\bPFA\b|\bprotection from abuse\b|\bprotective order\b|\brestraining order\b",
    r"\bdomestic violence\b|\bdomestic abuse\b|\bfamily violence\b",
    r"\babus(?:e|ed|er|ive)\b|\bbatter(?:ed|er)\b|\bstalk(?:er|ing|ed)\b",
    r"\bno[- ]contact order\b|\bsafe ?house\b|\bshelter\b|\bfleeing\b",
    r"\b(?:he|she|they|husband|wife|partner|ex)\s+(?:hit|hits|beat|beats|threatened|threatens|hurt|hurts)\b",
)


# --- Personal-name detection (F2 requirement 2.1) ------------------------------
#
# Names are the one PII type a regex genuinely cannot do well, and the naive
# approach actively breaks this system. "Redact capitalised token pairs" turns
# "how do I appeal to the Court of Common Pleas" into "how do I appeal to the
# [PERSON_NAME]", and since the redacted string is what gets embedded, the
# retrieval that question depended on is now searching for a placeholder.
#
# So there are two strategies and the deployment picks one:
#
#   "regex"      cue-anchored patterns only. Works with no credentials and no
#                network, misses names that appear without a cue. The default,
#                because a demo that stops working when a token expires is
#                worse than one with known, documented recall limits.
#   "comprehend" Amazon Comprehend's `detect_pii_entities`, with the cue
#                patterns still running underneath it. Higher recall, needs
#                credentials, and — per requirement 1.4 — a detector error
#                fails the request closed rather than silently degrading.
#
# Requirement 4.1 exists precisely because neither is complete: the privacy
# notice has to say that detection can miss PII and can misclassify non-PII.
NAME_DETECTION = "regex"

# Comprehend returns a confidence per entity. Below this we do not substitute.
# Set high on purpose: a false positive here deletes a real word from the query
# before it is embedded, and the cost of that is a worse answer to a question
# that contained no PII at all.
NAME_CONFIDENCE_MIN = 0.85

# Seconds. Requirement 1.3 gives redaction a 5-second budget end to end; this
# leaves room for the regex pass and the substitution after it.
NAME_DETECTION_TIMEOUT = 3.0

# Which Comprehend entity types this project accepts, mapped to our kinds.
# Deliberately short. Comprehend also returns PHONE, EMAIL and SSN, and the
# regex patterns above already catch those deterministically — taking
# Comprehend's version instead would make the same query redact differently
# depending on whether the network was up. NAME and ADDRESS are the two the
# regex layer genuinely cannot do, so those are the two it is used for.
COMPREHEND_KIND_MAP = {
    "NAME": "NAME",
    "ADDRESS": "ADDRESS",
}

# Cue-anchored name patterns. Group 1 is the name span — the cue itself is NOT
# redacted, because "my name is [PERSON_NAME]" keeps the sentence shape the
# privacy guards route on, while "[PERSON_NAME]" alone destroys it.
#
# Every pattern requires a cue. There is no bare capitalised-token rule, and
# that omission is the design: recall is the price of not breaking retrieval on
# every question that names a court.
NAME_CUE_PATTERNS = (
    # Self-identification
    r"\bmy name is\s+((?-i:(?:[A-Z][\w'-]+\s*){1,3}))",
    r"\bi am\s+((?-i:(?:[A-Z][\w'-]+\s+){1,2}[A-Z][\w'-]+))",
    r"\bthis is\s+((?-i:(?:[A-Z][\w'-]+\s+){1,2}[A-Z][\w'-]+))",
    # Titles. A single capitalised token is enough after one of these.
    r"\b(?:Mr|Mrs|Ms|Miss|Dr|Judge|Justice|Officer|Attorney|Commissioner)\.?\s+"
    r"((?-i:(?:[A-Z][\w'-]+\s*){1,3}))",
    # Adversarial framing — the phrasing that shows up in real case questions
    r"\b(?:versus|vs\.?|v\.)\s+((?-i:(?:[A-Z][\w'-]+\s*){1,3}))",
    # Relationship framing: "my landlord John Smith", "my ex-husband Robert"
    r"\bmy\s+(?:landlord|tenant|neighbou?r|boss|employer|ex[- ]?(?:husband|wife|partner)|"
    r"husband|wife|partner|son|daughter|father|mother|brother|sister|client)\s+"
    r"((?-i:(?:[A-Z][\w'-]+\s+){0,2}[A-Z][\w'-]+))",
    # Explicit naming
    r"\b(?:named|called)\s+((?-i:(?:[A-Z][\w'-]+\s+){0,2}[A-Z][\w'-]+))",
    r"\bagainst\s+((?-i:(?:[A-Z][\w'-]+\s+){1,2}[A-Z][\w'-]+))",
)

# The cue is matched case-insensitively; the NAME inside it is not. Both halves
# matter. A user typing "i am sarah lopez" in lower case still gets the cue
# recognised, while `(?-i:...)` keeps the capture case-sensitive so the pattern
# cannot swallow the ordinary words that follow an uncapitalised cue.

# Capitalised phrases that are never a person, whatever cue precedes them. A cue
# pattern that captures one of these is discarded rather than substituted.
#
# This list is why the cue patterns can be as loose as they are. "I am Justice
# of the Peace Court bound" is not a sentence anyone writes, but "against Court
# of Common Pleas" is one somebody will type, and redacting it would embed a
# placeholder where the court name belonged.
NAME_PROTECTED_TERMS = (
    r"Court of Common Pleas", r"Justice of the Peace", r"Superior Court",
    r"Supreme Court", r"Family Court", r"Court of Chancery", r"Delaware",
    r"New Castle", r"Kent County", r"Sussex County", r"Leonard L\.? Williams",
    r"Administrative Office", r"Protection From Abuse", r"Register in Chancery",
    r"Register of Wills", r"Prothonotary", r"Attorney General",
    r"Justice Center", r"Courthouse", r"United States",
    r"January|February|March|April|May|June|July|August|September|October"
    r"|November|December",
    r"Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday",
)

# Requirement 4.7: an SSN in a query earns an explicit warning, not just a
# silent substitution. The value is already gone by the time this is shown; the
# point is that the user stops sending it.
SSN_WARNING_TEXT = (
    "Please don't include a Social Security number in your questions. The one "
    "you just sent was removed before it was processed, and it was not stored."
)


# --- Privacy notice (F2 requirement 4) ----------------------------------------
#
# Built from the retention and redaction settings above rather than written as
# free text, because every clause is a claim about what this system does. A
# hand-typed "30 days" goes stale the moment someone edits
# QUESTION_LOG_RETENTION_DAYS, and a privacy notice that is quietly wrong is
# worse than none: it is a promise the code stopped keeping.
#
# Served from the API for the same reason. If this text lived in the frontend
# it could drift from the backend it describes, and nothing would catch it.
#
# Requirement 4.3 is written in hours (720), so the hours figure is derived and
# the days figure shown alongside it — one number, two readings, no chance of
# them disagreeing.

def _privacy_notice(locale: str = "en") -> dict:
    hours = QUESTION_LOG_RETENTION_DAYS * 24
    types_en = ("names, case numbers, addresses, phone numbers, email addresses, "
                "dates of birth, Social Security numbers, or docket numbers")
    types_es = ("nombres, números de caso, direcciones, números de teléfono, "
                "correos electrónicos, fechas de nacimiento, números de Seguro "
                "Social o números de expediente")

    if locale == "es":
        return {
            "locale": "es",
            "title": "Cómo se maneja su pregunta",
            "retention_hours": hours,
            "sections": [
                # 4.2
                {"heading": "No incluya datos personales",
                 "body": f"Por favor, no escriba {types_es}. Este asistente "
                         "responde preguntas generales; no necesita sus datos."},
                # 4.1 — stated before the reassurance, not after it
                {"heading": "La detección automática no es perfecta",
                 "body": "Eliminamos los datos personales con detección "
                         "automática y expresiones regulares. Puede pasar por "
                         "alto información personal, y también puede marcar como "
                         "personal algo que no lo es."},
                # 4.4
                {"heading": "Qué no se guarda",
                 "body": "No se guarda el texto original de su pregunta, ni "
                         "ningún dato personal detectado, ni ningún "
                         "identificador que lo vincule a usted."},
                # 4.3
                {"heading": "Cuánto tiempo se conserva",
                 "body": f"Una pregunta que se conserve se elimina como máximo "
                         f"{hours} horas ({QUESTION_LOG_RETENTION_DAYS} días) "
                         "después de haberse hecho."},
                # 4.5
                {"heading": "Preguntas sobre violencia doméstica",
                 "body": "Si su pregunta trata sobre violencia doméstica o "
                         "protección contra el abuso, el texto no se guarda: se "
                         f"reemplaza por «{SENSITIVE_TEXT_WITHHELD}»."},
            ],
        }

    return {
        "locale": "en",
        "title": "How your question is handled",
        "retention_hours": hours,
        "sections": [
            # 4.2 — the actionable instruction leads, because it is the only
            # part the reader can do anything about.
            {"heading": "Please don't include personal details",
             "body": f"Don't type {types_en}. This assistant answers general "
                     "questions and does not need any of them."},
            # 4.1 — the limitation is stated plainly and before the
            # reassurances. A notice that opens with what it protects and
            # buries what it misses is written for the operator, not the reader.
            {"heading": "Automatic detection is not perfect",
             "body": "Personal details are removed by automated and "
                     "regular-expression detection. It can miss personal "
                     "information, and it can mistake something that is not "
                     "personal for something that is."},
            # 4.4
            {"heading": "What is not stored",
             "body": "The original text of your question is not stored, nor is "
                     "any personal detail found in it, nor any identifier that "
                     "links a question back to you."},
            # 4.3
            {"heading": "How long anything is kept",
             "body": f"A question that is kept is deleted no more than {hours} "
                     f"hours ({QUESTION_LOG_RETENTION_DAYS} days) after it was "
                     "asked."},
            # 4.5
            {"heading": "Questions about domestic violence",
             "body": "If your question is about domestic violence or protection "
                     "from abuse, its text is not kept at all — it is replaced "
                     f"with “{SENSITIVE_TEXT_WITHHELD}”."},
        ],
    }


PRIVACY_NOTICE_LOCALES = ("en", "es")

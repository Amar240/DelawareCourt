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
THIRD_PARTY_NAME_TOKEN = r"(?-i:(?:\[NAME\]|[A-Z][a-z]+))"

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
REDACTION_PLACEHOLDERS = {
    "SSN": "[SSN]",
    "PHONE": "[PHONE]",
    "EMAIL": "[EMAIL]",
    "CASE_NUMBER": "[CASE_NUMBER]",
    "DOCKET": "[DOCKET]",
    "NAME": "[NAME]",
    "ADDRESS": "[ADDRESS]",
    "DOB": "[DOB]",
}

# Redaction failure is fatal to the request (F2: fail closed). The user sees this
# rather than a raw parser error, and the request never reaches retrieval.
REDACTION_FAILURE_TEXT = (
    "That question couldn't be processed. Please try rephrasing it without "
    "personal details such as names, case numbers, or contact information."
)

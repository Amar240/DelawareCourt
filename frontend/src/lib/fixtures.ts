import type { QueryResponse } from "@/types";

// Stage-1 hardcoded fixtures, so the mobile layout and all five cards are
// demoable with zero backend dependency. The retrieval fixture is a REAL
// chunk pulled from data/corpus.jsonl (not an invented tidy paragraph) —
// retrieval text is a raw page excerpt, often long and table-heavy, and
// designing the card against a two-sentence fake answer here would only
// mean redoing the layout once stage 2 wires the real API.

export const FIXTURE_DEFINITION: QueryResponse = {
  mode: "definition",
  text: '"Service of process" means officially delivering court papers to the other person so they know about the case.',
  citations: [
    {
      url: "https://courts.delaware.gov/help/proceedings/ccpglossary.aspx",
      title: "Service of Process",
      court: "ccp",
    },
  ],
  confidence: null,
  disclaimer:
    "This is general information from the Delaware Courts self-help content, not legal advice. For guidance about your specific situation, consult a lawyer or contact Delaware Legal Help Link.",
  warnings: [],
  escalation: [],
};

export const FIXTURE_RETRIEVAL: QueryResponse = {
  mode: "retrieval",
  text:
    "Arraignment in the Court of Common Pleas\nWhat is an arraignment?\n" +
    'All prosecutions are brought on behalf of the State of Delaware (the "State") and the individual charged with the motor vehicle offense(s) or criminal charge(s) is the defendant.\n' +
    "An arraignment is the defendant's initial appearance before the Court. At the arraignment, the defendant will be informed of the charges against him/her. The defendant or his/her attorney will be given a copy of the Information with the charges set forth on it as filed by the Attorney General of the State, and will be advised of the right to a trial by a judge or by jury.\n" +
    "The Deputy Attorney General may offer the defendant a plea bargain, but he/she is under no obligation to accept the offer. The defendant will be asked to enter a plea of guilty or not guilty. The defendant is presumed to be innocent unless, and until, the State proves his/her guilt beyond a reasonable doubt.",
  citations: [
    {
      url: "https://courts.delaware.gov/help/proceedings/ccp_crarraignment.aspx",
      title: "Arraignment in the Court of Common Pleas",
      court: "ccp",
    },
  ],
  confidence: 0.6389495134353638,
  disclaimer:
    "This is general information from the Delaware Courts self-help content, not legal advice. For guidance about your specific situation, consult a lawyer or contact Delaware Legal Help Link.",
  warnings: [],
  escalation: [],
};

export const FIXTURE_REFUSAL: QueryResponse = {
  mode: "refusal",
  text:
    "I can share court information, but I can't tell you what you should do in your situation — that's legal advice, and only a lawyer can give it.\n" +
    "\n" +
    "Here's what I can do:\n" +
    "• Explain how the process works\n" +
    '• Define terms like "custody" or "arrears"\n' +
    "• Connect you with free legal help in Delaware\n" +
    "\n" +
    "Would you like the general steps instead?",
  citations: [],
  confidence: null,
  disclaimer: null,
  warnings: [],
  escalation: [
    { name: "Delaware Volunteer Legal Services", url: "https://www.dvls.org/" },
    { name: "Delaware Courts Self-Help Center", url: "https://courts.delaware.gov/help/" },
  ],
};

export const FIXTURE_ABSTAIN: QueryResponse = {
  mode: "abstain",
  text:
    "I couldn't find a reliable answer to that on the Delaware Courts pages, so I'd rather not guess.\n" +
    "You could try rephrasing, browsing the Self-Help Center, or contacting a law librarian.",
  citations: [],
  confidence: null,
  disclaimer: null,
  warnings: [],
  escalation: [
    { name: "Delaware Courts Law Libraries", url: "https://courts.delaware.gov/lawlibraries/" },
    { name: "Delaware Courts Self-Help Center", url: "https://courts.delaware.gov/help/" },
  ],
};

export const FIXTURE_SYSTEM: QueryResponse = {
  mode: "blocked_rate_limit",
  text: "Too many requests. Try again in about 42 second(s).",
  citations: [],
  confidence: null,
  disclaimer: null,
  warnings: [],
  escalation: [],
};

/** Naive keyword router over the five fixtures — stage 2 replaces this
 * function's caller with a real fetch to /api/query, same UI underneath. */
export function fixtureFor(question: string): QueryResponse {
  const q = question.toLowerCase();
  if (/\bshould i\b|\bwill i (win|lose)\b|\bsue\b/.test(q)) return FIXTURE_REFUSAL;
  if (/\bmean(s|ing)?\b|\bwhat is a\b|\bdefine\b/.test(q)) return FIXTURE_DEFINITION;
  if (/\bhow do i\b|\bfile\b|\barraign/.test(q)) return FIXTURE_RETRIEVAL;
  if (/\btoo many\b|\brate\b/.test(q)) return FIXTURE_SYSTEM;
  return FIXTURE_ABSTAIN;
}

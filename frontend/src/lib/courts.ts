// The corpus stores `court` as a short code (ingest/config.py::COURT_MAP), which
// is right for a data facet and wrong for a reader — nobody arriving at a court
// website in a hurry knows what "jp" or "ccp" is. These are the courts' own
// official names, used wherever a citation is shown to a user. The raw code is
// never surfaced in the reading UI; it stays available for "Behind the scenes".
//
// `general` is not a court. Per Docs/PIPELINE.md it's the correct value for the
// ~206 indexed pages that belong to the Administrative Office of the Courts or
// the site as a whole (/aoc/annualreports.aspx and the like), so it's labelled
// as the site rather than invented into a court that doesn't exist.
const COURT_LABELS: Record<string, string> = {
  jp: "Justice of the Peace Court",
  ccp: "Court of Common Pleas",
  family: "Family Court",
  superior: "Superior Court",
  supreme: "Supreme Court",
  chancery: "Court of Chancery",
  general: "Delaware Courts",
};

/**
 * The official court name for a corpus `court` code.
 *
 * An unrecognised code is returned verbatim rather than mapped to a fallback
 * like "Delaware Courts" — the same reasoning as `ingest.extractor.derive_section`,
 * which returns an unknown section as-is so it fails loudly instead of
 * disappearing into a catch-all. A new court code showing up in the UI as a bare
 * `jp2` is a visible bug; one silently relabelled "Delaware Courts" is not.
 */
export function courtLabel(court: string): string {
  return COURT_LABELS[court] ?? court;
}

/** Split backend copy on literal newlines, preserving blank lines as
 * paragraph breaks. The refusal/abstain copy is near-verbatim from the
 * spec and already carries its own blank-line/bullet formatting — this
 * renders it as given rather than re-flowing it into a single paragraph. */
export function splitLines(text: string): string[] {
  return text.split("\n");
}

// --- Pipe-table detection ----------------------------------------------------
//
// Retrieval chunks carry tables in the one shape both of the pipeline's
// extraction paths emit (ingest/extractor.py::_render_table and trafilatura's
// include_tables output): `| cell | cell |` rows, one per line, with an
// optional `|---|---|` separator after a header row. Fee schedules — the
// answer to every "how much does it cost" question — are almost entirely
// this. Rendered as bare text they're pipe soup, so AnswerCard groups
// consecutive table lines into a real <table> instead.
//
// Detection deliberately mirrors ingest/chunker.py::_is_table_line (starts
// with `|`, at least 2 pipes): the chunker is the module that decides what
// counts as a table row in this corpus, and using the same rule means the
// frontend can never disagree with it about where a table begins.

const TABLE_LINE_MIN_PIPES = 2;

export function isTableLine(line: string): boolean {
  const stripped = line.trim();
  return stripped.startsWith("|") && (stripped.match(/\|/g) ?? []).length >= TABLE_LINE_MIN_PIPES;
}

/** A `|---|---|` header separator row: pipes, dashes, and spaces only. */
export function isSeparatorLine(line: string): boolean {
  const stripped = line.trim();
  return isTableLine(stripped) && /^[|\-\s:]+$/.test(stripped);
}

/** `| a | b |` -> `["a", "b"]`. Leading/trailing pipes delimit, not divide,
 * so the empty first/last fragments they create are dropped — but *interior*
 * empty cells are kept, because a fee table row like `| Filing Fee | | $45 |`
 * genuinely has an empty middle column and dropping it would shift every
 * later value one column left under the wrong header. */
export function splitTableRow(line: string): string[] {
  const cells = line.trim().split("|").map((cell) => cell.trim());
  if (cells.length && cells[0] === "") cells.shift();
  if (cells.length && cells[cells.length - 1] === "") cells.pop();
  return cells;
}

export type TextBlock =
  | { kind: "paragraph"; lines: string[] }
  | { kind: "table"; header: string[] | null; rows: string[][] };

/**
 * Group a chunk's lines into paragraph and table blocks, in document order.
 *
 * A run of consecutive table lines becomes one table block — the same
 * grouping rule the chunker applies (`split_by_headings` flushes a table run
 * on the first non-row line). The first row becomes the header only when a
 * separator row immediately follows it, which is exactly how the extractor
 * marks a row that was `<th>` in the source HTML; without that marker the
 * table renders headerless rather than promoting a data row to a header it
 * never was.
 */
export function toBlocks(text: string): TextBlock[] {
  const blocks: TextBlock[] = [];
  let tableLines: string[] = [];

  const flushTable = () => {
    if (tableLines.length === 0) return;
    const dataLines: string[] = [];
    let header: string[] | null = null;
    tableLines.forEach((line, i) => {
      if (isSeparatorLine(line)) {
        // A separator right after the first row promotes it to the header.
        if (i === 1 && dataLines.length === 1) {
          header = splitTableRow(dataLines.pop() as string);
        }
        return; // separator rows are markup, never content
      }
      dataLines.push(line);
    });
    const rows = dataLines.map(splitTableRow);
    if (header !== null || rows.length > 0) {
      blocks.push({ kind: "table", header, rows });
    }
    tableLines = [];
  };

  for (const line of splitLines(text)) {
    if (isTableLine(line)) {
      tableLines.push(line);
      continue;
    }
    // Continuation handling, inside a table run only. The corpus wraps some
    // rows across physical lines — a cell whose source HTML held a <br> comes
    // out as `| Damage to Property | less than $25,000 |` followed by
    // `Superior Court |` on the next line, and a fully empty wrapped cell as a
    // lone `|`. The chunker documents this same trafilatura behaviour as a
    // known prototype boundary; here it's recoverable, because a non-row line
    // that still *ends* with a pipe can only be the tail of the row above it.
    // Outside a table run these rules never fire, so prose is untouched.
    if (tableLines.length > 0) {
      const stripped = line.trim();
      if (stripped === "|") continue; // empty wrapped cell — nothing to add
      if (stripped.endsWith("|") && stripped !== "") {
        tableLines[tableLines.length - 1] += ` ${stripped}`;
        continue;
      }
    }
    flushTable();
    const last = blocks[blocks.length - 1];
    if (last?.kind === "paragraph") {
      last.lines.push(line);
    } else {
      blocks.push({ kind: "paragraph", lines: [line] });
    }
  }
  flushTable();

  return blocks;
}

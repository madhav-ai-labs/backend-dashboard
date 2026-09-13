"""Bring existing `workspace_artifacts.content` onto the canonical-HTML invariant.

`content` is now always HTML — plain text, sections, DOCX, Markdown and PDF are
projections off it, and `ensure_html` normalises every write boundary. Rows
written before that do not obey it. Measured on this database when the invariant
landed: 19 artifacts, 11 already HTML, 8 still Markdown, and 8 carrying literal
`**` — a draft the editor round-tripped, so the markup became text inside real
HTML and then printed as asterisks in the pleading.

Two repairs, both idempotent:

* a Markdown row is converted with the same `ensure_html` the writers use;
* an HTML row is scanned for Markdown that leaked into its **text** — `**bold**`,
  `## heading`, a `---` rule — and that text is re-rendered in place.

⚠️ **This is the one irreversible step of the canonical-HTML work**, so it is a
dry run unless `--apply` is given, and `--apply` writes every previous value to a
`.jsonl` backup *before* touching a row. Resumable: a converted row is already
canonical, so a second run reports it unchanged.

    python Backend/scripts/migrate_artifact_content_html.py            # dry run
    python Backend/scripts/migrate_artifact_content_html.py --apply
    python Backend/scripts/migrate_artifact_content_html.py --apply --backup out.jsonl
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.db import execute, fetch_all, init_pool  # noqa: E402
from Backend.drafting import content as content_layer  # noqa: E402

# Markdown that survived into the TEXT of an HTML document. Each of these is
# markup a lawyer would not type into a pleading, so finding one in the rendered
# text means the leak, not a legitimate character.
_LEAKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bold", re.compile(r"\*\*\S[^\n]*?\S\*\*")),
    # The inner `(?!\*)` / `(?<!\*)` matter: without them every `**bold**` reads
    # as an italic run as well, and a row's reason line names a leak it has not
    # got. Emphasis is a claim about the document, so it has to be accurate.
    ("italic", re.compile(r"(?<![\w*])\*(?!\*)\S[^*\n]*(?<![\s*])\*(?!\*)")),
    ("heading", re.compile(r"^#{1,6}\s+\S", re.MULTILINE)),
    ("rule", re.compile(r"^[ \t]*(?:---|\*\*\*|___)[ \t]*$", re.MULTILINE)),
    # The other half of the leak: the model emitted real tags, the old
    # `draftToHtml` escaped them, and the editor saved the escape. So the
    # pleading reads "<h3>2. FIR DETAILS</h3>" as body text, on the page.
    ("escaped-tags", re.compile(r"</?(?:h[1-6]|p|strong|em|b|i|ul|ol|li|br)\b[^>]{0,80}>")),
)

# A hard break carries no text, so a plain text projection loses it. Parked on a
# private-use codepoint across the projection and restored as a Markdown hard
# break, so `PETITIONER: RAM<br>RESPONDENT: STATE` does not collapse into one
# line — which is a real change to how a cause title reads.
_BR = re.compile(r"<br\s*/?>", re.IGNORECASE)
_BR_MARK = ""

# ⚠️ `---` on the line after a paragraph line is a **setext heading** in
# CommonMark, not a thematic break: re-rendering would silently promote the line
# ABOVE each separator into an `<h2>`. `***` is a thematic break in every
# position, so the separator stays a separator.
_RULE_LINE = re.compile(r"^[ \t]*---[ \t]*$", re.MULTILINE)


def leaks(text: str) -> list[str]:
    """Which kinds of Markdown are sitting in this document's text."""
    return [name for name, pattern in _LEAKS if pattern.search(text)]


def markdown_source(html: str) -> str:
    """The Markdown hiding inside a stored HTML document."""
    text = content_layer.to_plain_text(_BR.sub(_BR_MARK, html))
    return _RULE_LINE.sub("***", text.replace(_BR_MARK, "  \n"))


def repaired(content: str) -> tuple[str, str]:
    """The canonical form of one stored value, and why it changed.

    Returns the content unchanged with reason `""` when it already complies —
    which is what makes a second run a no-op.
    """
    if not content or not content.strip():
        return content, ""

    if not content_layer.is_html(content):
        return content_layer.markdown_to_html(content), "markdown"

    # Already HTML. The damage to look for is Markdown inside its text: the
    # editor round-tripped a Markdown draft, so `**BEFORE THIS COURT**` became a
    # literal asterisk run inside a real `<p>`.
    source = markdown_source(content)
    found = leaks(source)
    if not found:
        return content, ""
    # Re-rendered from the text, so anything the projection cannot carry (a
    # table's cells, a link's href) would be lost. That is why this runs ONLY on
    # rows that are visibly broken — a clean HTML row is never rewritten — and
    # why `--apply` backs up every previous value first.
    return content_layer.markdown_to_html(source), "html+" + "+".join(found)


# Words the repair is SUPPOSED to consume: an escaped tag name becomes a real
# element, so it stops being text. Everything else disappearing is data loss.
_MARKUP_WORDS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "br", "strong", "em",
                 "b", "i", "ul", "ol", "li", "hr", "blockquote"}
_WORD = re.compile(r"[A-Za-z][A-Za-z'-]+")


def lost_words(before: str, after: str) -> list[str]:
    """Prose present before the repair and gone after it.

    The guard on an irreversible step. Digits are ignored deliberately: `1.` at
    the head of a numbered ground becomes an `<ol>` marker, so the character
    legitimately stops being text. A *word* vanishing never is legitimate.
    """
    from collections import Counter

    def words(text: str) -> Counter[str]:
        return Counter(
            w for w in _WORD.findall(content_layer.to_plain_text(text))
            if w.lower() not in _MARKUP_WORDS
        )

    return sorted((words(before) - words(after)).elements())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="Actually write. Without it this only reports.")
    parser.add_argument("--backup", default="",
                        help="Where to write the previous values (default: scratchpad, timestamped)")
    parser.add_argument("--limit", type=int, default=0, help="Stop after N rows (0 = all)")
    args = parser.parse_args()

    init_pool()
    rows = fetch_all(
        "SELECT artifact_uid, title, artifact_type, content "
        "FROM workspace_artifacts ORDER BY created_at"
    )
    if args.limit:
        rows = rows[: args.limit]

    pending: list[tuple[dict, str, str]] = []
    refused: list[tuple[dict, list[str]]] = []
    for row in rows:
        current = row.get("content") or ""
        new, reason = repaired(current)
        if not reason:
            continue
        lost = lost_words(current, new)
        if lost:
            refused.append((row, lost))
            continue
        pending.append((row, new, reason))

    print(f"\n{len(rows)} artifacts examined · {len(pending)} to repair"
          + (f" · {len(refused)} REFUSED" if refused else ""))
    for row, new, reason in pending:
        before = (row.get("content") or "")[:70].replace("\n", "\\n")
        after = new[:70].replace("\n", "\\n")
        print(f"\n  {str(row['artifact_uid'])[:8]}  {reason:<26} {(row.get('title') or '')[:34]}")
        print(f"      before: {before}")
        print(f"      after : {after}")

    for row, lost in refused:
        print(f"\n  {str(row['artifact_uid'])[:8]}  SKIPPED — the repair would drop "
              f"{len(lost)} word(s): {', '.join(lost[:8])}")

    if not pending:
        print("\nNothing to write — every remaining row is already canonical HTML.")
        return 1 if refused else 0

    if not args.apply:
        print(f"\nDRY RUN — nothing was written. Re-run with --apply to convert "
              f"{len(pending)} row{'' if len(pending) == 1 else 's'}.")
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup = Path(args.backup) if args.backup else (
        Path(__file__).resolve().parents[1] / "scratchpad" / f"artifact-content-{stamp}.jsonl"
    )
    backup.parent.mkdir(parents=True, exist_ok=True)

    # The backup is written and flushed to disk BEFORE the first UPDATE, so an
    # interrupted run can never leave a row converted with no record of what it
    # held. Restoring is a read of this file, one UPDATE per line.
    with backup.open("w", encoding="utf-8") as fh:
        for row, _new, reason in pending:
            fh.write(json.dumps({
                "artifact_uid": row["artifact_uid"],
                "title": row.get("title"),
                "reason": reason,
                "content": row.get("content") or "",
            }, ensure_ascii=False) + "\n")
        fh.flush()
    print(f"\nPrevious values written to {backup}")

    written = 0
    for row, new, _reason in pending:
        execute(
            "UPDATE workspace_artifacts SET content = %s, updated_at = NOW() "
            "WHERE artifact_uid = %s",
            [new, row["artifact_uid"]],
        )
        written += 1
    print(f"{written} row{'' if written == 1 else 's'} converted to canonical HTML.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

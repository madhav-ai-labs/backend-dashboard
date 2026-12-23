"""Re-index the matter passages that were embedded truncated.

    Backend\\.venv\\Scripts\\python.exe -m Backend.scripts.embedding_rewindow           # dry run
    Backend\\.venv\\Scripts\\python.exe -m Backend.scripts.embedding_rewindow --apply   # rewrite them
    Backend\\.venv\\Scripts\\python.exe -m Backend.scripts.embedding_rewindow --matter <uid>

`model.encode` truncates a text longer than the model's window and says nothing.
Measured 22 December 2026 on this database: of the **261 passages that carry a
vector, 139 (53.3%)** are longer than the 256-token window, the longest 687
tokens, and 10,901 tokens in all sat outside the index. (Counted over all 281
passage rows, vector or not, it is 154 of 281 — 54.8%. This script reports the
first population, because the second includes 20 rows that were never embedded
at all.) `retrieval/embedder.py` now reads a long
passage in overlapping windows and pools them, so a passage embedded from today
is indexed whole -- but the rows already written are still the truncated ones,
and nothing about a truncated vector looks wrong. This rewrites them.

**What it changes, and nothing else**: `embedding_json` and `embedding_model` on
a matter's passage rows. No passage text, no `chunk_index`, no page number, no
record and no fact -- so every stored citation into a passage still points where
it did. A matter's own documents only.

It reads and writes through `documents/service.py` (`indexed_passages`,
`indexed_passage_models`, `store_passage_vectors`) and names no table itself:
passage rows are read in three modules only, which is tighter than the rule on
documents generally, and a maintenance script is not one of the three.

⛔ **It never touches the corpus.** `legal_semantic_chunks` has 560,581 rows of
which roughly 38.5% are over the same window, and it belongs to a separate
project that this code reads and never migrates. Fixing it is that project's
to do; this script does not look at it.

⚠️ **`--apply` is the user's to run**, like every other `--apply` script here.
A dry run reads and reports and writes nothing.
"""
from __future__ import annotations

import argparse
import sys

from Backend.config import get_settings
from Backend.db import init_pool
from Backend.documents import service as documents


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="rewrite the vectors (otherwise a dry run)")
    ap.add_argument("--matter", help="one matter's uid; omit for every matter")
    args = ap.parse_args()

    init_pool()
    from Backend.retrieval.embedder import _load_model, _windows, embed_texts_windowed, window_limit

    model = _load_model()
    if model is None:
        print("The embedding model will not load here, so nothing can be measured or rewritten.")
        return 1

    limit = window_limit()
    rows = documents.indexed_passages(matter_uid=args.matter)
    print(f"Embedding model : {get_settings().embedding_model}")
    print(f"Window          : {limit} tokens")
    print(f"Passages indexed: {len(rows)}" + (f"  (matter {args.matter})" if args.matter else ""))
    if not rows:
        print("Nothing to do.")
        return 0

    over = []
    past = 0
    for row in rows:
        pieces = _windows(model, row["chunk_text"] or "")
        if len(pieces) > 1:
            n = len(model.tokenizer.encode(row["chunk_text"] or "", add_special_tokens=False))
            over.append((row, len(pieces)))
            past += max(n - (limit - 2), 0)

    # Only the rows carrying a vector, so this tallies with the count above it.
    names = documents.indexed_passage_models()
    print()
    print(f"Longer than the window: {len(over)} of {len(rows)} "
          f"({100.0 * len(over) / len(rows):.1f}%)")
    print(f"Tokens outside the index, in total: {past}")
    if over:
        print(f"Widest passage: {max(n for _, n in over)} windows")
    print()
    print("Stored under these model names:")
    for row in names:
        print(f"  {row['n']:6}  {row['embedding_model']}")
    if len(names) > 1:
        print("  -- one model, more than one name. Applying settles it on the configured name.")

    if not over and len(names) <= 1:
        print("\nEvery passage is indexed whole and under one name. Nothing to do.")
        return 0

    if not args.apply:
        print(f"\nDry run. --apply would re-embed {len(rows)} passage(s), of which "
              f"{len(over)} are currently truncated, and write nothing else.")
        return 0

    done = embed_texts_windowed([r["chunk_text"] or "" for r in rows])
    if done is None:
        print("The model stopped answering part-way; nothing was written.")
        return 1
    vectors, windows = done
    if len(vectors) != len(rows):
        print(f"Expected {len(rows)} vectors and got {len(vectors)}; nothing was written.")
        return 1

    name = get_settings().embedding_model
    documents.store_passage_vectors([(r["id"], v) for r, v in zip(rows, vectors)], name)
    pooled = sum(1 for n in windows if n > 1)
    print(f"\nRewrote {len(rows)} passage(s); {pooled} of them read in more than one window.")
    print(f"Model names now in use: {len(documents.indexed_passage_models())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""A passage longer than the embedder's window is indexed whole, not cut off.

    Backend\\.venv\\Scripts\\python.exe Backend/scratchpad/embedding_window_check.py

The defect this is built against, measured 22 December 2026: `model.encode`
truncates silently at `max_seq_length`, and **154 of 281 real matter passages
(54.8%) are longer than that window**, the longest 687 tokens against a window
of 256. A lawyer searching their own matter by meaning could not reach the
second half of most of their own papers, and nothing anywhere said so.

**Every assertion here is about a mechanism, never about a model's mood.** The
embedder is deterministic -- the same text gives the same vector every run --
so these are regression assertions and a failure is a change in the code. The
one thing not asserted is whether a pooled vector *retrieves better*, because
that is a judgement about search quality on real papers and this cannot settle
it. What it can settle is that the end of a passage now reaches the index at
all, which it demonstrably did not.

⚠️ **Skips whole if sentence-transformers will not load here**, rather than
failing: the model is a local install, not this repo's code. It says so.
"""
from __future__ import annotations

import sys

from authz_fixture import Suite

from Backend.retrieval import embedder

s = Suite("the embedder reads a whole passage")

model = embedder._load_model()
if model is None:
    print("SKIP: the embedding model will not load here (a local install, not this repo's code).")
    sys.stdout.flush()
    raise SystemExit(0)

LIMIT = embedder.window_limit()
s.check("the model reports the window it actually reads", LIMIT >= 128, LIMIT)

# A passage built to be longer than the window, in the register these documents
# are actually in: the tail says something the head does not.
HEAD = ("The petitioner submits that the impugned order of detention is bad in law. " * 22)
TAIL = ("The respondent relies upon the judgment in Arnesh Kumar versus State of Bihar "
        "on the question of arrest under section 41A of the Code. " * 10)
LONG = HEAD + TAIL
SHORT = "The petitioner seeks bail under section 439 of the Code of Criminal Procedure."

tokens = len(model.tokenizer.encode(LONG, add_special_tokens=False))
s.check("the fixture passage really is longer than the window", tokens > LIMIT, tokens)
s.check("the short passage really is not",
        len(model.tokenizer.encode(SHORT, add_special_tokens=False)) < LIMIT)

# ---- the windows themselves -------------------------------------------------

pieces = embedder._windows(model, LONG)
s.check("a passage over the window is cut into more than one piece", len(pieces) > 1, len(pieces))
s.check("every piece fits the window",
        all(len(model.tokenizer.encode(p, add_special_tokens=False)) <= LIMIT - 2 for p in pieces),
        [len(model.tokenizer.encode(p, add_special_tokens=False)) for p in pieces])
s.check("a passage inside the window is left as one piece",
        embedder._windows(model, SHORT) == [SHORT])
s.check("an empty passage does not explode", embedder._windows(model, "") == [""])

# The overlap is the point: a sentence cut by one boundary is whole in a
# neighbour. Assert it as token counts, because decoding round-trips whitespace.
total = sum(len(model.tokenizer.encode(p, add_special_tokens=False)) for p in pieces)
s.check("the pieces together carry more tokens than the passage, which is the overlap",
        total > tokens, (total, tokens))

# ---- the pooled vector ------------------------------------------------------

whole = embedder.embed_query(LONG)
s.check("a long passage still embeds to the model's dimension", len(whole or []) == 384, len(whole or []))

import numpy as np  # noqa: E402

s.check("the pooled vector is a unit vector, as every stored vector is",
        abs(float(np.linalg.norm(np.asarray(whole))) - 1.0) < 1e-6)

# The assertion the whole phase rests on: reading the passage whole is NOT the
# same as reading its first window. If these matched, nothing had changed.
truncated = model.encode(pieces[0], normalize_embeddings=True).tolist()
gap = float(np.dot(np.asarray(whole), np.asarray(truncated)))
s.check("reading the passage whole differs from reading only its first window",
        gap < 0.999, round(gap, 6))

# And it is nearer the tail than the truncation is -- the tail is what used to
# be unreachable.
tail_vec = np.asarray(embedder.embed_query(TAIL))
near_whole = float(np.dot(np.asarray(whole), tail_vec))
near_trunc = float(np.dot(np.asarray(truncated), tail_vec))
s.check("the whole-passage vector is nearer the passage's tail than the truncation is",
        near_whole > near_trunc, (round(near_whole, 4), round(near_trunc, 4)))

s.check("a short passage is embedded exactly as it always was",
        embedder.embed_query(SHORT) == model.encode(SHORT, normalize_embeddings=True).tolist())

# ---- the batch path, which is what an upload uses ---------------------------

done = embedder.embed_texts_windowed([SHORT, LONG, SHORT])
s.check("the batch path answers", done is not None)
vectors, windows = done
s.check("one vector per passage", len(vectors) == 3, len(vectors))
s.check("it says how many windows each passage needed", windows[0] == 1 and windows[1] > 1,
        windows)
# `embed_document` writes by position, so these two must always agree in length
# whatever the mix of short and long -- a short vectors list would put one
# passage's meaning on the next passage's row, and a vector carries no sign of
# being the wrong one.
s.check("there is exactly one window count per vector, so nothing can shift by a row",
        len(vectors) == len(windows) == 3, (len(vectors), len(windows)))
long_first = embedder.embed_texts_windowed([LONG, SHORT, LONG, LONG])
s.check("and that holds when the long ones come first and outnumber the short",
        long_first is not None and len(long_first[0]) == len(long_first[1]) == 4
        and long_first[1] == [3, 1, 3, 3], long_first and long_first[1])
s.check("the batch path and the single path agree on a long passage",
        float(np.dot(np.asarray(vectors[1]), np.asarray(whole))) > 0.999999)
# ⚠️ To a tolerance, not exactly, and the tolerance is not slack: a transformer
# batches by padding to the longest text in the batch, so the same text encoded
# beside different neighbours differs in the last bits of float32. Measured here
# at a max absolute difference of 8.9e-08 and a cosine of 0.99999999. Asserting
# byte equality across a batch boundary fails against perfectly good code -- it
# did on this suite's first run -- and tempts the next reader to "fix" the
# embedder. Equality is only asserted where both sides are single encodes.
s.check("the batch path and the single path agree on a short one, to float tolerance",
        float(np.dot(np.asarray(vectors[0]), np.asarray(embedder.embed_query(SHORT)))) > 0.9999999)
s.check("order is preserved when short and long are mixed",
        vectors[0] == vectors[2] and vectors[0] != vectors[1])

s.check("the old batch function still answers with just the vectors",
        len(embedder.embed_texts_batch([SHORT, LONG]) or []) == 2)

# ---- one model, one name ----------------------------------------------------

s.check("the embedder names the model the settings name",
        embedder._configured_name() == "sentence-transformers/all-MiniLM-L6-v2",
        embedder._configured_name())

# ---- it is deterministic, which is what makes the above a regression test ----

s.check("the same passage gives the same vector twice", embedder.embed_query(LONG) == whole)

s.finish()

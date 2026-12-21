"""
retrieval/embedder.py
=====================
Turns a query, and a document's passages, into numbers to match them by meaning.

Model: all-MiniLM-L6-v2 -> 384-dimensional vectors, via sentence-transformers.

⛔ **The model is local and the text does not leave this machine.** That is not a
cost decision to revisit: a passage here is a lawyer's client's papers. This file
used to end with "Switch to OpenAI/Cohere embeddings later for production", which
read as a plan to post matter text to a third party -- said plainly because it is
the opposite of what `documents/service.py::embed_document` promises ("the text
is turned into numbers here and nowhere else") and of what the architecture
allows. Changing the model means changing a local model.

⚠️ **The model reads only `max_seq_length` tokens -- 256 -- and `encode` truncates
the rest without a word.** A passage is cut at 450 words by
`documents/chunker.py`, which is about 650 tokens of legal English, so most
passages were being indexed on their first half alone. `_windows` and `_pool`
below are why that is no longer true; the measurement is in `README.md` under
"A passage is indexed whole".
"""

import logging
from typing import Optional, List
import warnings

# Suppress transformers warnings (optional, but cleaner logs)
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", message=".*PyTorch.*")

log = logging.getLogger(__name__)

# Load model once at startup (not on every query)
_model = None
_model_failed = False  # Track if we already tried and failed

#: Used when settings cannot be read at all, which is how the suites run.
_FALLBACK_NAME = "sentence-transformers/all-MiniLM-L6-v2"


def _configured_name() -> str:
    """The one name this deployment calls its embedding model."""
    try:
        from Backend.config import get_settings

        return str(get_settings().embedding_model or _FALLBACK_NAME)
    except Exception:
        return _FALLBACK_NAME


def _load_model():
    global _model, _model_failed
    
    # If already tried and failed, don't keep retrying
    if _model_failed:
        return None
    
    if _model is None:
        try:
            # Suppress transformers library warnings during import
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                from sentence_transformers import SentenceTransformer
            
            # The configured name, so one model has one name. This file loaded
            # the bare `all-MiniLM-L6-v2` while `config.py` reported
            # `sentence-transformers/all-MiniLM-L6-v2` and `documents/service.py`
            # stored *that* -- the same weights under two names, one loaded and
            # the other recorded.
            # ⚠️ Measured 22 December 2026: this had NOT split any indexed data.
            # Every one of the 261 passages carrying a vector is stored under the
            # configured name; the 20 rows under the bare name carry no vector at
            # all and come from `authz_fixture.py`, which labels chunks without
            # embedding them. So this is a latent divergence being closed, not a
            # live defect being repaired -- said plainly because the figure would
            # otherwise read as 20 mis-indexed passages, and there are none.
            wanted = _configured_name()
            log.info("📦 Loading embedding model: %s...", wanted)
            try:
                _model = SentenceTransformer(wanted)
            except Exception:
                log.warning("Could not load %s; falling back to all-MiniLM-L6-v2", wanted)
                _model = SentenceTransformer('all-MiniLM-L6-v2')
            log.info("✅ Embedding model loaded: %s (384-dim)", wanted)
        except ImportError as e:
            log.error(f"❌ sentence-transformers not installed. Run: pip install sentence-transformers")
            log.error(f"   Error: {e}")
            _model_failed = True
            _model = None
        except Exception as e:
            log.error(f"❌ Failed to load embedding model: {e}")
            log.warning("   Falling back to keyword search only (embeddings will be None)")
            _model_failed = True
            _model = None
    
    return _model


#: Tokens of overlap between one window of a long passage and the next, so a
#: sentence cut by a window boundary is still read whole by one of them.
WINDOW_OVERLAP = 32


def window_limit() -> int:
    """How many tokens of one piece this model actually reads. 256 for
    all-MiniLM-L6-v2, and `encode` is silent about the rest."""
    model = _load_model()
    if model is None:
        return 0
    return int(getattr(model, "max_seq_length", 256) or 256)


def _windows(model, text: str) -> List[str]:
    """`text` cut into pieces each of which fits the model's window.

    ⚠️ **This exists because `model.encode` truncates without saying so.**
    Measured 22 December 2026 on this database: of 281 passages of real matter
    documents, **154 (54.8%) are longer than the 256-token window**, the longest
    687 tokens — so 431 tokens of it were never read, and 15,356 tokens in all
    sat outside the index. `documents/chunker.py` cuts a passage at 450 *words*,
    which is about 650 tokens of legal English (citations, section numbers and
    Indian party names all split into several), so the chunker and the embedder
    were never reconciled. A lawyer searching their own matter by meaning could
    not reach the second half of most of their own papers.

    The passage itself is not made smaller to suit the model: it is what a
    lawyer reads, what a fact quotes, and what `chunk_index` on a stored fact
    points at. Only the index over it is widened.
    """
    tokenizer = model.tokenizer
    body = max(window_limit() - 2, 16)          # [CLS] and [SEP] take two
    ids = tokenizer.encode(text or "", add_special_tokens=False)
    if len(ids) <= body:
        return [text or ""]
    step = max(body - WINDOW_OVERLAP, 1)
    pieces = []
    start = 0
    while start < len(ids):
        pieces.append(tokenizer.decode(ids[start:start + body], skip_special_tokens=True))
        if start + body >= len(ids):
            break
        start += step
    return pieces


def _pool(vectors) -> List[float]:
    """One unit vector standing for a passage read in several windows.

    The mean of unit vectors, re-normalised. A passage that says two things is
    then near a query about either, which is the behaviour wanted: the windows
    are pieces of one passage, not competing passages.
    """
    import numpy as np

    mean = np.asarray(vectors, dtype="float64").mean(axis=0)
    size = float(np.linalg.norm(mean))
    return (mean / size).tolist() if size > 0 else mean.tolist()


def embed_query(text: str) -> Optional[List[float]]:
    """
    Generate a 384-dim embedding for a query string.
    Returns None if model unavailable (graceful fallback to keyword search).

    A query is normally far inside the window; one pasted from a judgment is not,
    and is windowed exactly as a passage is, so it is matched on all of itself.

    Args:
        text: The query string (e.g. "bail conditions under NDPS Act")

    Returns:
        List of 384 floats, or None on failure
    """
    model = _load_model()
    if model is None:
        return None

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            pieces = _windows(model, text)
            if len(pieces) == 1:
                return model.encode(text, normalize_embeddings=True).tolist()
            return _pool(model.encode(pieces, normalize_embeddings=True, batch_size=16))
    except Exception as e:
        # The length, never the words: a query is what somebody was looking for.
        log.error("[EMBED] Failed to embed a query of %d characters: %s", len(text or ""), type(e).__name__)
        return None


def embed_texts_windowed(texts: List[str]) -> Optional[tuple[List[List[float]], List[int]]]:
    """Embed each text whole, and say in how many windows each had to be read.

    Returns `(vectors, windows)` where `windows[i]` is 1 for a passage that fits
    the model's window and more for one that did not. `embed_document` stores
    that count, so a passage indexed whole can be told from one indexed before
    this existed — which matters, because a truncated vector is not wrong in any
    way a reader can see. It is simply missing the end of the passage.

    Two `encode` calls at most whatever the mix: the passages that fit go in one
    batch, and every window of every long passage in a second.
    """
    model = _load_model()
    if model is None:
        return None

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cut = [_windows(model, t) for t in texts]
            short = [i for i, pieces in enumerate(cut) if len(pieces) == 1]
            long_ = [i for i, pieces in enumerate(cut) if len(pieces) > 1]

            vectors: List[Optional[List[float]]] = [None] * len(texts)
            if short:
                done = model.encode([texts[i] for i in short], normalize_embeddings=True, batch_size=32)
                for i, vector in zip(short, done):
                    vectors[i] = vector.tolist()
            if long_:
                flat = [piece for i in long_ for piece in cut[i]]
                done = model.encode(flat, normalize_embeddings=True, batch_size=32)
                at = 0
                for i in long_:
                    take = len(cut[i])
                    vectors[i] = _pool(done[at:at + take])
                    at += take
        # ⛔ Never drop a slot to make the lists line up. `embed_document` writes
        # by position (`zip(rows, vectors)`), so a vectors list shorter than its
        # texts would store one passage's meaning on the next passage's row --
        # silently, and a vector carries no sign of being the wrong one. Every
        # index belongs to `short` or `long_`, so a gap is impossible; if one
        # ever appears, say so and write nothing.
        if any(v is None for v in vectors):
            missing = [i for i, v in enumerate(vectors) if v is None]
            raise RuntimeError(f"{len(missing)} passage(s) came back without a vector")
        return [v for v in vectors if v is not None], [len(pieces) for pieces in cut]
    except Exception as e:
        log.error(f"[EMBED] Batch embedding failed: {e}")
        return None


def embed_texts_batch(texts: List[str]) -> Optional[List[List[float]]]:
    """
    Batch embed multiple texts (used during document upload).
    More efficient than calling embed_query() in a loop.
    """
    done = embed_texts_windowed(texts)
    return None if done is None else done[0]

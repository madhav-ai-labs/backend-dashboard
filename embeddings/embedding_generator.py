from __future__ import annotations

import logging
import re
from typing import List, Sequence

import numpy as np
import numpy.typing as npt
from sentence_transformers import SentenceTransformer

logger = logging.getLogger(__name__)


class EmbeddingGenerator:
    __slots__ = (
        "model_name",
        "normalize_embeddings",
        "batch_size",
        "show_progress_bar",
        "raise_on_empty",
        "model",
        "dimension",
    )

    def __init__(
        self,
        model_name: str = "sentence-transformers/all-MiniLM-L6-v2",
        device: str | None = None,
        normalize_embeddings: bool = True,
        batch_size: int = 64,
        show_progress_bar: bool = True,
        raise_on_empty: bool = False,
    ) -> None:
        self.model_name = model_name
        self.normalize_embeddings = normalize_embeddings
        self.batch_size = batch_size
        self.show_progress_bar = show_progress_bar
        self.raise_on_empty = raise_on_empty

        logger.info("Loading embedding model: %s", model_name)
        self.model = SentenceTransformer(model_name, device=device)
        self.dimension: int = self.model.get_sentence_embedding_dimension()
        logger.info(
            "Loaded embedding model=%s dimension=%d",
            self.model_name,
            self.dimension,
        )

    # ------------------------------------------------------------------
    # Text preprocessing
    # ------------------------------------------------------------------

    def clean_text(self, text: str | None) -> str:
        if not text:
            return ""
        text = str(text)
        text = text.replace("\n", " ").replace("\r", " ").replace("\x00", " ")
        return re.sub(r"\s+", " ", text).strip()

    # ------------------------------------------------------------------
    # Embedding helpers
    # ------------------------------------------------------------------

    def _zero_vector(self) -> List[float]:
        return [0.0] * self.dimension

    def _handle_empty(self, context: str) -> List[float]:
        msg = "Cannot embed empty text (%s)." % context
        if self.raise_on_empty:
            raise ValueError(msg)
        logger.warning(msg + " Returning zero vector.")
        return self._zero_vector()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def embed_text(self, text: str) -> List[float]:
        cleaned = self.clean_text(text)
        if not cleaned:
            return self._handle_empty(repr(text))

        embedding: npt.NDArray[np.float64] = self.model.encode(
            cleaned,
            normalize_embeddings=self.normalize_embeddings,
            convert_to_numpy=True,
        )
        return embedding.astype(float).tolist()

    def embed_texts(
        self,
        texts: Sequence[str],
        batch_size: int | None = None,
    ) -> List[List[float]]:
        if not texts:
            return []

        effective_batch = batch_size if batch_size is not None else self.batch_size
        cleaned: List[str] = [self.clean_text(t) for t in texts]

        non_empty_indices = [i for i, t in enumerate(cleaned) if t]
        non_empty_texts = [cleaned[i] for i in non_empty_indices]

        results: List[List[float]] = [self._zero_vector() for _ in texts]

        if not non_empty_texts:
            if self.raise_on_empty:
                raise ValueError("All input texts are empty.")
            logger.warning("All input texts are empty. Returning zero vectors.")
            return results

        empty_count = len(texts) - len(non_empty_texts)
        if empty_count and self.raise_on_empty:
            raise ValueError(
                "%d empty string(s) found in input. Set raise_on_empty=False "
                "to replace them with zero vectors." % empty_count
            )
        if empty_count:
            logger.warning(
                "%d empty string(s) in batch; replaced with zero vectors.",
                empty_count,
            )

        embeddings: npt.NDArray[np.float64] = self.model.encode(
            non_empty_texts,
            batch_size=effective_batch,
            normalize_embeddings=self.normalize_embeddings,
            convert_to_numpy=True,
            show_progress_bar=self.show_progress_bar,
        )

        for result_idx, embedding in zip(non_empty_indices, embeddings):
            results[result_idx] = embedding.astype(float).tolist()

        return results

    def get_dimension(self) -> int:
        """Return the embedding vector dimensionality."""
        return self.dimension

    # ------------------------------------------------------------------
    # Serialisation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def to_pgvector(vector: Sequence[float]) -> str:
        return "[" + ",".join(str(float(v)) for v in vector) + "]"
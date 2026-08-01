from __future__ import annotations

from typing import Any


def _result_score(result: Any) -> float:
    if isinstance(result, dict):
        return float(result.get("score") or result.get("relevance_score") or 0)
    return float(getattr(result, "relevance_score", 0) or getattr(result, "score", 0) or 0)


def _result_citation_count(result: Any) -> int:
    if isinstance(result, dict):
        return int(result.get("citation_count") or 0)
    return int(getattr(result, "citation_count", 0) or 0)


def _result_year(result: Any) -> int | None:
    metadata = {}
    if isinstance(result, dict):
        metadata = result.get("metadata") or {}
        year = result.get("judgment_year") or metadata.get("year")
    else:
        metadata = getattr(result, "metadata", None) or {}
        year = getattr(result, "judgment_year", None) or metadata.get("year")
    try:
        return int(year)
    except Exception:
        return None


def rerank_search_results(results: list[Any], *, conn=None, engine=None) -> list[Any]:
    """A light reranker that prefers stronger citation evidence and newer cases.

    This is a minimal migration extract from the old MVP approach and is meant
    to be used as a composable step in the current search pipeline.
    """
    if not results:
        return results

    rescored: list[Any] = []
    for result in results:
        score = _result_score(result)
        citation_count = _result_citation_count(result)
        year = _result_year(result)

        citation_boost = min(citation_count / 4.0, 0.2)
        recency_boost = 0.0
        if year is not None:
            recency_boost = min(max((year - 2010) / 20.0, 0.0), 0.2)

        boosted_score = score + citation_boost + recency_boost
        if isinstance(result, dict):
            result["score"] = boosted_score
            result["relevance_score"] = boosted_score
        else:
            result.relevance_score = boosted_score
        rescored.append(result)

    rescored.sort(key=lambda item: _result_score(item), reverse=True)
    return rescored

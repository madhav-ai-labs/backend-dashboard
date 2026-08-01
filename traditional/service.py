from __future__ import annotations

from Backend.db import fetch_all, rows_to_jsonable


def courts(limit: int = 100):
    return rows_to_jsonable(fetch_all("SELECT court_name, court_code, court_level, COUNT(*) AS case_count FROM legal_cases GROUP BY court_name, court_code, court_level ORDER BY case_count DESC LIMIT %s", [limit]))


def years(limit: int = 200):
    return rows_to_jsonable(fetch_all("SELECT judgment_year, COUNT(*) AS case_count FROM legal_cases WHERE judgment_year IS NOT NULL GROUP BY judgment_year ORDER BY judgment_year DESC LIMIT %s", [limit]))


def acts(limit: int = 200):
    return rows_to_jsonable(fetch_all("SELECT act, COUNT(*) AS case_count FROM legal_cases, unnest(COALESCE(acts, ARRAY[]::text[])) AS act GROUP BY act ORDER BY case_count DESC LIMIT %s", [limit]))


def sections(limit: int = 200):
    return rows_to_jsonable(fetch_all("SELECT section, COUNT(*) AS case_count FROM legal_cases, unnest(COALESCE(sections, ARRAY[]::text[])) AS section GROUP BY section ORDER BY case_count DESC LIMIT %s", [limit]))

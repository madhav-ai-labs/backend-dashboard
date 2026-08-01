from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Tuple

TOKEN_RE = re.compile(r'"[^"]+"|\(|\)|\bAND\b|\bOR\b|\bNOT\b|[^\s()]+', re.I)
SAFE_LEXEME_RE = re.compile(r"[^A-Za-z0-9_]+")
MAX_BOOLEAN_TOKENS = 256


class BooleanQueryError(ValueError):
    """Raised when a user supplied boolean query cannot be safely compiled."""


@dataclass(frozen=True)
class BooleanToken:
    kind: str
    value: str


def tokenize(query: str) -> List[BooleanToken]:
    tokens: List[BooleanToken] = []
    for raw in TOKEN_RE.findall(query or ""):
        upper = raw.upper()
        if upper in {"AND", "OR", "NOT"}:
            tokens.append(BooleanToken(upper, upper))
        elif raw == "(":
            tokens.append(BooleanToken("LPAREN", raw))
        elif raw == ")":
            tokens.append(BooleanToken("RPAREN", raw))
        elif raw.startswith('"') and raw.endswith('"'):
            tokens.append(BooleanToken("PHRASE", raw[1:-1].strip()))
        else:
            tokens.append(BooleanToken("TERM", raw.strip()))
    return [t for t in tokens if t.value]


def _lexemes(value: str) -> list[str]:
    words = []
    for part in re.split(r"\s+", value or ""):
        cleaned = SAFE_LEXEME_RE.sub("", part).lower()
        if cleaned:
            words.append(cleaned)
    return words


def _operand_sql(tok: BooleanToken) -> tuple[str, list[str]]:
    if tok.kind == "PHRASE":
        words = _lexemes(tok.value)
        if not words:
            raise BooleanQueryError("Quoted phrase has no searchable terms.")
        return "(" + " <-> ".join(words) + ")", words
    words = _lexemes(tok.value)
    if not words:
        raise BooleanQueryError("Search term has no searchable characters.")
    # A single raw token may contain punctuation. Treat extracted words as an exact-ish phrase.
    return (" <-> ".join(words) if len(words) > 1 else words[0]), words


def _assert_safe_tsquery(tsquery: str) -> None:
    """Final defense: compiled tsquery may contain only parser-produced grammar."""
    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789_&|!()<>- ")
    if not tsquery or any(ch not in allowed for ch in tsquery):
        raise BooleanQueryError("Boolean query contains unsupported characters after normalization.")
    if "&&" in tsquery or "||" in tsquery:
        raise BooleanQueryError("Boolean query contains repeated operators.")


def to_postgres_tsquery(query: str) -> Tuple[str, List[str]]:
    """Compile a user Boolean expression into a safe PostgreSQL tsquery string.

    Only sanitized lexemes and these operators are emitted: &, |, !, (), <->.
    The function validates operator placement and parentheses before the string is
    passed to PostgreSQL's to_tsquery. Invalid input raises BooleanQueryError;
    callers should return a 400-style response rather than letting Postgres throw.
    """
    tokens = tokenize(query)
    if not tokens:
        raise BooleanQueryError("Empty boolean query.")
    if len(tokens) > MAX_BOOLEAN_TOKENS:
        raise BooleanQueryError(f"Boolean query is too long. Maximum tokens: {MAX_BOOLEAN_TOKENS}.")

    out: list[str] = []
    searchable_terms: list[str] = []
    expect_operand = True
    balance = 0

    for tok in tokens:
        if tok.kind in {"TERM", "PHRASE"}:
            operand, terms = _operand_sql(tok)
            if not expect_operand:
                out.append(" & ")  # implicit AND between adjacent operands
            out.append(operand)
            searchable_terms.extend(terms)
            expect_operand = False
            continue

        if tok.kind in {"AND", "OR"}:
            if expect_operand:
                raise BooleanQueryError(f"Operator {tok.value} cannot appear here.")
            out.append(" & " if tok.kind == "AND" else " | ")
            expect_operand = True
            continue

        if tok.kind == "NOT":
            if not expect_operand:
                out.append(" & ")
            out.append("!")
            expect_operand = True
            continue

        if tok.kind == "LPAREN":
            if not expect_operand:
                out.append(" & ")
            out.append("(")
            balance += 1
            expect_operand = True
            continue

        if tok.kind == "RPAREN":
            if expect_operand:
                raise BooleanQueryError("Closing parenthesis cannot appear after an operator.")
            if balance <= 0:
                raise BooleanQueryError("Unbalanced closing parenthesis.")
            out.append(")")
            balance -= 1
            expect_operand = False
            continue

    if expect_operand:
        raise BooleanQueryError("Boolean query ended after an operator.")
    if balance != 0:
        raise BooleanQueryError("Unbalanced parentheses in boolean query.")

    tsq = "".join(out).strip()
    _assert_safe_tsquery(tsq)
    return tsq, searchable_terms

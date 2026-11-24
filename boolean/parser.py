from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Tuple

TOKEN_RE = re.compile(
    # A field term first, so `year:2018` and `citation:"AIR 1978 SC 597"` are one
    # token rather than a word, a colon and a phrase.
    r'[A-Za-z_]+:"[^"]+"|[A-Za-z_]+:[^\s()]+|"[^"]+"|\(|\)|\bAND\b|\bOR\b|\bNOT\b|[^\s()]+',
    re.I,
)
SAFE_LEXEME_RE = re.compile(r"[^A-Za-z0-9_]+")
MAX_BOOLEAN_TOKENS = 256

#: Fields a query may name, and the `SearchFilters` key each one sets.
#:
#: These are the axes this corpus actually carries, measured over all 42,626
#: judgments: `court_code` and `judgment_year` on 100% of rows,
#: `primary_citation` on 83.8%.
FIELDS = {
    "year": "year",
    "court": "court",
    "citation": "citation",
}

#: Fields that read like they should work and cannot, with the reason.
#:
#: Each is refused by name rather than compiled into a word. `legal_cases.acts`,
#: `.sections` and `.subjects` are empty on **every** row of this corpus — so is
#: `neutral_citation` — and `.judges` holds stringified Python dicts on 6.9% of
#: rows. `search_filters.py` matches all of them by exact array-element overlap,
#: so a value a lawyer types could never hit one. Accepting `act:contract` and
#: answering "no results" would teach them the corpus has no contract cases.
UNAVAILABLE_FIELDS = {
    "act": "this corpus records no Act for any judgment",
    "acts": "this corpus records no Act for any judgment",
    "section": "this corpus records no section for any judgment",
    "sections": "this corpus records no section for any judgment",
    "subject": "this corpus records no subject for any judgment",
    "subjects": "this corpus records no subject for any judgment",
    "judge": "the judge names in this corpus are not in a searchable form",
    "judges": "the judge names in this corpus are not in a searchable form",
}

#: Syntax that is offered nowhere and must not be guessed at.
#:
#: The parser strips every non-alphanumeric character, so `breach W/5 trust`
#: used to compile to `breach & w5 & trust` — a search for the word "w5", which
#: matches almost nothing — and `constitu*` to `constitu` with no prefix match.
#: Both ran happily and returned the wrong thing, which is worse than refusing.
PROXIMITY_RE = re.compile(r"^(?:W|NEAR|PRE)/\d*$", re.I)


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
        elif ":" in raw and raw.split(":", 1)[0].isalpha():
            tokens.append(BooleanToken("FIELD", raw.strip()))
        else:
            tokens.append(BooleanToken("TERM", raw.strip()))
    return [t for t in tokens if t.value]


def _field(raw: str) -> tuple[str, object]:
    """Read one `name:value` term into the `SearchFilters` key it sets.

    Raises `BooleanQueryError` for a field this corpus cannot answer, naming the
    reason — a search that silently returns nothing teaches the reader something
    false about the corpus.
    """
    name, _, value = raw.partition(":")
    name = name.lower()
    value = value.strip().strip('"').strip()
    if not value:
        raise BooleanQueryError(f"`{name}:` needs a value, as in `{name}:something`.")

    if name in UNAVAILABLE_FIELDS:
        raise BooleanQueryError(
            f"`{name}:` cannot be searched: {UNAVAILABLE_FIELDS[name]}. "
            f"Searchable fields are {', '.join(sorted(FIELDS))}."
        )
    if name not in FIELDS:
        # Refused, not read as words. `foo:bar` is almost always a misspelled
        # field, and searching for the literal token `foobar` would answer with
        # a confident nothing.
        raise BooleanQueryError(
            f"`{name}:` is not a field. Searchable fields are {', '.join(sorted(FIELDS))}."
        )

    if name == "year":
        match = re.fullmatch(r"(\d{4})(?:\s*-\s*(\d{4}))?", value)
        if not match:
            raise BooleanQueryError(
                "`year:` takes a year or a range, as in `year:2018` or `year:2015-2020`."
            )
        start = int(match.group(1))
        end = int(match.group(2) or match.group(1))
        if start > end:
            raise BooleanQueryError("`year:` range starts after it ends.")
        return "year", (start, end)
    return name, value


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
    # Syntax the parser does not implement is refused, never guessed at.
    if PROXIMITY_RE.match(tok.value):
        raise BooleanQueryError(
            f"`{tok.value}` is not supported: there are no proximity operators. "
            'Use AND, or a quoted phrase like "natural justice".'
        )
    if "*" in tok.value:
        raise BooleanQueryError(
            f"`{tok.value}` is not supported: there is no wildcard. Search the whole word."
        )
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


def to_postgres_tsquery(query: str) -> Tuple[str, List[str], dict]:
    """Compile a user Boolean expression into a safe PostgreSQL tsquery string.

    Returns `(tsquery, searchable_terms, fields)`.

    Only sanitized lexemes and these operators are emitted: &, |, !, (), <->.
    The function validates operator placement and parentheses before the string is
    passed to PostgreSQL's to_tsquery. Invalid input raises BooleanQueryError;
    callers should return a 400-style response rather than letting Postgres throw.

    **`fields` is the third return value, and it is not part of the tsquery.**
    `year`, `court` and `citation` are columns, not text, so a field term is
    lifted out of the expression and handed to `search_filters.py` — the same
    path the filter panel used before the query language replaced it.

    That is also why a field term is only legal at the top level, ANDed. A
    filter applies to the whole search, so `bail OR year:2018` cannot mean what
    it reads; it is refused rather than quietly turned into something else,
    which is exactly the mistake `W/5` used to make.
    """
    tokens = tokenize(query)
    if not tokens:
        raise BooleanQueryError("Empty boolean query.")
    if len(tokens) > MAX_BOOLEAN_TOKENS:
        raise BooleanQueryError(f"Boolean query is too long. Maximum tokens: {MAX_BOOLEAN_TOKENS}.")

    out: list[str] = []
    searchable_terms: list[str] = []
    fields: dict = {}
    expect_operand = True
    balance = 0
    #: True once an OR has been seen anywhere, or while inside brackets — in
    #: either case a field term cannot be lifted out honestly.
    saw_or = any(t.kind == "OR" for t in tokens)

    for tok in tokens:
        if tok.kind == "FIELD":
            if balance > 0 or saw_or:
                raise BooleanQueryError(
                    f"`{tok.value}` narrows the whole search, so it cannot sit inside "
                    "brackets or an OR. Put it at the end, joined with AND."
                )
            name, value = _field(tok.value)
            if name in fields and fields[name] != value:
                raise BooleanQueryError(
                    f"`{name}:` is given twice with different values."
                )
            fields[name] = value
            # A field term contributes nothing to the text query, so the AND
            # that introduced it must come back out — otherwise
            # `bail AND year:2018` compiles to `bail &`, which is not a
            # tsquery. It still counts as an operand for placement, so the
            # expression does not read as ending after an operator.
            if out and out[-1] in (" & ", " | ", "!"):
                out.pop()
            expect_operand = False
            continue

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
    if not tsq:
        # Every field term narrows a text search; none of them is one.
        raise BooleanQueryError(
            "A boolean query needs at least one word to search for. "
            f"`{', '.join(sorted(fields))}` only narrows the results."
            if fields
            else "Empty boolean query."
        )
    _assert_safe_tsquery(tsq)
    return tsq, searchable_terms, fields

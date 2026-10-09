"""Nothing a user typed reaches a log, and nothing the database said reaches a client.

    python Backend/scratchpad/logging_check.py

Mostly static, because the failure it guards against is one careless line:

* no logger call is handed a query, a prompt, a draft, an answer, an email
  address or a credential;
* no handler for an unexpected exception puts that exception's text into a
  response;
* the redaction filter scrubs what gets through anyway — in the message and in
  the traceback under it — and the access log loses its query strings;
* a customer's search does not teach the shared corpus unless the platform has
  switched that on.

Risk register: API-007, CERT-006, DP-016, DP-017, OBS-001, OBS-002, OBS-003, SUG-001, VECTOR-005,
WEB-007. Writes nothing.
"""
from __future__ import annotations

import ast
import io
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from authz_fixture import Suite  # noqa: E402

from Backend.db import fetch_one  # noqa: E402
from Backend.security import logging as security_logging  # noqa: E402
from Backend.services import alias_learning_service as learning  # noqa: E402

s = Suite("logging and error text")
BACKEND = Path(__file__).resolve().parents[1]
SKIP = (".venv/", "scratchpad/", "scripts/", "storage/", "compliance/tools/")

#: Names that hold what a person typed, uploaded or was sent — or a credential.
SENSITIVE = frozenset({
    "query", "raw_query", "prompt", "user_prompt", "system_prompt", "instruction", "instructions", "answer",
    "content", "text", "draft", "draft_text", "facts", "body", "email", "password", "new_password", "token",
    "secret", "totp_secret", "code", "cookie", "previous_content", "new_content", "extracted_text", "note", "reason",
})
#: Places where one of those names holds something else. Each is a fixed
#: vocabulary, not text anyone typed: an error's `code`, and the loader's own
#: reason for a request ("tab_click", "prefetch").
NOT_USER_TEXT = {("research/loader.py", "code"), ("research/loader.py", "reason")}
#: Calls that reduce a value to something safe to log.
REDUCERS = frozenset({"len", "type", "bool", "int", "isinstance", "id"})
LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical", "log"})


def sources() -> list[tuple[str, ast.AST]]:
    out = []
    for path in sorted(BACKEND.rglob("*.py")):
        rel = path.relative_to(BACKEND).as_posix()
        if rel.startswith(SKIP):
            continue
        out.append((rel, ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=rel)))
    return out


def sensitive_names(node: ast.AST) -> set[str]:
    """Sensitive identifiers a log call's arguments read, ignoring reduced ones."""
    found: set[str] = set()

    def walk(n: ast.AST) -> None:
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in REDUCERS:
            return
        if isinstance(n, ast.Name) and n.id in SENSITIVE:
            found.add(n.id)
        elif isinstance(n, ast.Attribute) and n.attr in SENSITIVE:
            found.add(n.attr)
        for child in ast.iter_child_nodes(n):
            walk(child)

    walk(node)
    return found


def is_log_call(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in LOG_METHODS
            and isinstance(node.func.value, ast.Name) and node.func.value.id in ("log", "logger", "logging", "_log"))


def broad(handler: ast.ExceptHandler) -> bool:
    kind = handler.type
    return kind is None or (isinstance(kind, ast.Name) and kind.id in ("Exception", "BaseException"))


def leaks_in(handler: ast.ExceptHandler) -> list[int]:
    """Lines where a broad handler's exception text is raised, returned or yielded."""
    if not handler.name:
        return []
    lines: list[int] = []

    def uses_text(n: ast.AST) -> bool:
        for sub in ast.walk(n):
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in ("str", "repr")
                    and any(isinstance(a, ast.Name) and a.id == handler.name for a in sub.args)):
                return True
            if isinstance(sub, ast.FormattedValue) and isinstance(sub.value, ast.Name) and sub.value.id == handler.name:
                return True
        return False

    for node in ast.walk(handler):
        if isinstance(node, (ast.Return, ast.Yield)) and node.value is not None and uses_text(node.value):
            lines.append(node.lineno)
        elif isinstance(node, ast.Raise) and node.exc is not None and uses_text(node.exc):
            # Re-raising as an internal error type is not a response. A response
            # is an HTTPException, whose `detail` the client reads.
            if any(isinstance(sub, ast.Name) and sub.id == "HTTPException" for sub in ast.walk(node.exc)):
                lines.append(node.lineno)
    return lines


try:
    trees = sources()

    s.section("static: what a logger is handed")
    offenders = []
    for rel, tree in trees:
        for node in ast.walk(tree):
            if is_log_call(node):
                names = set()
                for arg in [*node.args, *[k.value for k in node.keywords if k.arg not in ("exc_info", "extra", "stack_info")]]:
                    names |= sensitive_names(arg)
                names = {n for n in names if (rel, n) not in NOT_USER_TEXT}
                if names:
                    offenders.append(f"{rel}:{node.lineno} {sorted(names)}")
    s.check("the scan found the logger calls", sum(1 for _, t in trees for n in ast.walk(t) if is_log_call(n)) > 100)
    s.check("no logger call is handed a query, a prompt, a draft, an address or a credential", not offenders,
            offenders[:8])

    s.section("static: what an unexpected failure tells the client")
    leaks = []
    for rel, tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and broad(node):
                leaks += [f"{rel}:{line}" for line in leaks_in(node)]
    s.check("no broad handler returns, yields or raises-to-the-client its exception's text", not leaks, leaks[:8])
    main_py = (BACKEND / "main.py").read_text(encoding="utf-8")
    s.check("the redaction filters are installed at startup", "security_logging.install()" in main_py)
    s.check("the last-resort handler is mounted", "app.add_middleware(SecurityMiddleware)" in main_py)

    s.section("the redaction filter")
    cases = {
        "an Authorization header": ("upstream said Authorization: Bearer sk-live-abc123def456", "sk-live-abc123def456"),
        "a session cookie": ("request had madhav_session=9f8e7d6c5b4a3f2e1d0c; path=/", "9f8e7d6c5b4a3f2e1d0c"),
        "a Cookie header": ("Cookie: madhav_session=abc; other=1", "other=1"),
        "a password in a pair": ("connect failed password=hunter2 host=db", "hunter2"),
        "an API key": ("LLM_FALLBACK api_key: gsk_123456789", "gsk_123456789"),
        "a refresh token": ("refresh_token=rt-0011223344", "rt-0011223344"),
        "an email address": ("invitation for priya.sharma@example.co.in failed", "priya.sharma@example.co.in"),
        # A made-up value the redaction filter is tested on, not a credential.  secret-scan: allow
        "a payment key": ("using rzp_live_AbCdEf123456 for checkout", "AbCdEf123456"),  # secret-scan: allow
        "a phone number": ("callback requested on +91 98765 43210 by the client", "98765"),
        "a bare ten-digit mobile": ("contact 9876543210 failed validation", "9876543210"),
    }
    for name, (line, secret) in cases.items():
        s.check(f"{name} is scrubbed", secret not in security_logging.redact(line), security_logging.redact(line))
    plain = "job 42 finished in 310 ms for organization 7 with status succeeded"
    s.check("an ordinary line is left exactly as it was", security_logging.redact(plain) == plain)

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(security_logging.RedactionFilter())
    probe = logging.getLogger("madhav.check.redaction")
    probe.handlers, probe.propagate = [handler], False
    probe.setLevel(logging.DEBUG)
    try:
        raise RuntimeError("could not connect: password=hunter2 user=priya@example.com")
    except RuntimeError as exc:
        probe.error("lookup failed for %s", "password=hunter2", exc_info=exc)
    written = stream.getvalue()
    s.check("the message is scrubbed", "hunter2" not in written.splitlines()[0], written.splitlines()[0])
    s.check("…and so is the traceback under it", "hunter2" not in written and "priya@example.com" not in written
            and "RuntimeError" in written, written[-160:])
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", "/search/suggest?q=anticipatory+bail+for+my+client", "1.1", 200),
                               None)
    security_logging.AccessLogFilter().filter(record)
    s.check("the access log keeps the path and drops the query string",
            "anticipatory" not in record.getMessage() and "/search/suggest?<redacted>" in record.getMessage(),
            record.getMessage())
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", "/invitations/Zk3-secret-invitation-token", "1.1", 200), None)
    security_logging.AccessLogFilter().filter(record)
    s.check("an invitation link's token is masked in the access log",
            "Zk3-secret-invitation-token" not in record.getMessage() and "/invitations/<token>" in record.getMessage(),
            record.getMessage())
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", "/workspaces/3f1c/detail", "1.1", 200), None)
    security_logging.AccessLogFilter().filter(record)
    s.check("an ordinary path is logged as it is", "/workspaces/3f1c/detail" in record.getMessage())
    security_logging.install()
    security_logging.install()
    s.check("installing twice attaches the filter once",
            sum(isinstance(f, security_logging.RedactionFilter) for f in logging.getLogger().filters) == 1)
    s.check("…and the access logger has its own",
            any(isinstance(f, security_logging.AccessLogFilter) for f in logging.getLogger("uvicorn.access").filters))

    s.section("a customer's search does not teach the shared corpus")
    s.check("the switch is a platform setting, off unless set", learning.LEARNING_SETTING == "search.learn_from_queries"
            and fetch_one("SELECT value FROM platform_settings WHERE key = %s", [learning.LEARNING_SETTING]) is None
            and learning.learning_enabled() is False)
    case = fetch_one("SELECT id, case_uid FROM legal_cases ORDER BY id LIMIT 1")
    marker = "zz logging check query that must never be stored zz"
    learning.learn_opened_case(marker, case["id"], case["case_uid"])
    s.check("opening a case from a search writes nothing to the shared mapping table", fetch_one(
        "SELECT count(*) AS n FROM query_case_mappings WHERE raw_query_example = %s", [marker])["n"] == 0)
    real = learning.learning_enabled
    try:
        learning.learning_enabled = lambda: (_ for _ in ()).throw(RuntimeError("settings unreadable"))
        failed_closed = False
        try:
            learning.learn_opened_case(marker, case["id"], case["case_uid"])
        except RuntimeError:
            failed_closed = True        # a caller-visible failure is also "nothing collected"
        s.check("…and nothing is collected when the setting cannot be read", fetch_one(
            "SELECT count(*) AS n FROM query_case_mappings WHERE raw_query_example = %s", [marker])["n"] == 0,
            f"raised={failed_closed}")
    finally:
        learning.learning_enabled = real
    source = (BACKEND / "services" / "alias_learning_service.py").read_text(encoding="utf-8")
    s.check("the gate is read before the table is touched",
            source.index("not learning_enabled()") < source.index("INSERT INTO query_case_mappings"))
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish()

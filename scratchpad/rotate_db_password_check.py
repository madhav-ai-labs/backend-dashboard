"""Rotating the database password is safe to run, safe to interrupt, and silent about the secret.

    python Backend/scratchpad/rotate_db_password_check.py

`scripts/rotate_db_password.py` is exercised against a stand-in server, so every
failure can be produced on demand: the new password not connecting, `.env` not
replaceable, the rollback itself failing, a run killed half way. The one thing
run against the real database is the dry run, which reads and changes nothing.

**No password is rotated by this suite.** It asserts as much: the real `.env`
is byte-for-byte the same afterwards and the real credential still connects.

Risk register: EX-008, SECRET-001, SECRET-005, SECRET-006.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from authz_fixture import Suite  # noqa: E402

from Backend.scripts import rotate_db_password as r  # noqa: E402

s = Suite("database password rotation")
BACKEND = Path(__file__).resolve().parents[1]
SCRIPT = BACKEND / "scripts" / "rotate_db_password.py"

OLD = "p@ss:w/rd#1 old"            # everything a URL and a dotenv file have to escape
NEW = "N3w-credential_value-0123456789abcdefXYZ"

SAMPLE = (
    "# Database\r\n"
    "POSTGRES_USER=madhav\r\n"
    f"POSTGRES_PASSWORD='{OLD}'\r\n"
    "\r\n"
    "DB_HOST=localhost\r\n"
    "DB_USER=madhav\r\n"
    f'DB_PASSWORD="{OLD}"   # the app reads this one\r\n'
    f"export DATABASE_URL=postgresql://madhav:{r.quote(OLD, safe='')}@localhost:5432/madhav_db?sslmode=prefer\r\n"
    f"REPORTING_DSN=host=localhost dbname=madhav_db user=madhav password='{OLD}'\r\n"
    f"SMTP_PASSWORD='{OLD}'\r\n"
    "# DB_PASSWORD=commented-out\r\n"
    "OLLAMA_MODEL=qwen3:8b        # or: mistral, phi3\r\n"
    "DATABASE_URL=\r\n"
)


class Server:
    """Just enough of a PostgreSQL server: one role, one password, failures on request."""

    def __init__(self, password: str):
        self.password = password
        self.alters: list[str] = []
        self.fail_alter_at: set[int] = set()     # 1-based: which password change the server refuses
        self.refuse: set[str] = set()            # passwords that never connect, whatever is stored
        self.opened = 0

    def opener(self, params):
        if params.get("password") != self.password or params.get("password") in self.refuse:
            raise RuntimeError("password authentication failed")
        self.opened += 1
        return Conn()

    def set_password(self, _conn, _role, password):
        self.alters.append(password)
        if len(self.alters) in self.fail_alter_at:
            raise RuntimeError("permission denied")
        self.password = password


class Cursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *_a, **_k):
        return None

    def fetchone(self):
        return ("madhav",)


class Conn:
    def cursor(self):
        return Cursor()

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        return None


def workspace(text: str = SAMPLE):
    folder = Path(tempfile.mkdtemp(prefix="madhav-rotate-"))
    env = folder / ".env"
    env.write_bytes(text.encode("utf-8"))
    return folder, env


def context(env: Path) -> r.Context:
    text = env.read_text(encoding="utf-8")
    values = r.env_values(text)
    # The sample ends with an empty DATABASE_URL, as the real file does, so the
    # DB_* settings are the ones in force.
    params = r.connection_params(values)
    return r.Context(env, env.with_name(env.name + r.PENDING_SUFFIX), text, values, params, params,
                     str(params["user"]), str(params["password"]))


def run(fn, *args, **kwargs):
    """Call `fn`, returning (result or exception, everything it printed)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            result = exc
    return result, out.getvalue()


def silent(text: str, *secrets_: str) -> bool:
    return not any(secret and (secret in text or r.quote(secret, safe="") in text) for secret in secrets_)


real_set_password = r.set_role_password

# Importing the backend loads `.env` into this process's environment
# (`config.py` calls `load_dotenv`). The script rightly treats a database
# setting in the environment as something that overrides the file, so the
# suite takes those copies out again: a shell that runs the script has none.
_DB_KEYS = ("DATABASE_URL", "DB_PASSWORD", "DB_USER", "DB_HOST", "DB_PORT", "DB_NAME")
_loaded_by_import = {k: os.environ.pop(k) for k in _DB_KEYS if k in os.environ}
CLEAN_ENV = {k: v for k, v in os.environ.items() if k not in _DB_KEYS}

try:
    # ------------------------------------------------------------------
    s.section("the new password")
    made = {r.new_password() for _ in range(50)}
    s.check("every one is different", len(made) == 50)
    s.check("it is long", all(len(p) >= 40 for p in made), min(len(p) for p in made))
    s.check("and needs no quoting in a dotenv file, a URL or a shell",
            all(re.fullmatch(r"[A-Za-z0-9_-]+", p) for p in made))
    s.check("…so the URL form of it is itself", all(r.quote(p, safe="") == p for p in made))
    source = SCRIPT.read_text(encoding="utf-8")
    s.check("it comes from the `secrets` module, not `random`",
            "secrets.token_urlsafe" in source and not re.search(r"^\s*(import|from) random\b", source, re.M))

    # ------------------------------------------------------------------
    s.section("rewriting .env")
    r.keep_secret(OLD, NEW)
    plan = r.plan_env_update(SAMPLE, OLD, NEW)
    before, after = SAMPLE.splitlines(keepends=True), plan.text.splitlines(keepends=True)
    changed = {c.line: c for c in plan.changes}
    s.check("the same number of lines", len(before) == len(after), (len(before), len(after)))
    s.check("every line it did not change is byte for byte the same",
            all(a == b for n, (a, b) in enumerate(zip(before, after), 1) if n not in changed))
    s.check("CRLF line endings are kept", all(line.endswith("\r\n") for line in after))
    s.check("four database settings were found", sorted(c.key for c in plan.changes) ==
            ["DATABASE_URL", "DB_PASSWORD", "POSTGRES_PASSWORD", "REPORTING_DSN"], [c.key for c in plan.changes])
    s.check("each reported with its line and its form",
            {(c.key, c.form) for c in plan.changes} == {("POSTGRES_PASSWORD", "password"), ("DB_PASSWORD", "password"),
                                                         ("DATABASE_URL", "url"), ("REPORTING_DSN", "keyword")},
            [(c.line, c.key, c.form) for c in plan.changes])
    s.check("the quoting of each value is kept",
            f"POSTGRES_PASSWORD='{NEW}'\r\n" in plan.text and f'DB_PASSWORD="{NEW}"   # the app reads this one\r\n'
            in plan.text)
    s.check("the trailing comment is kept", "# the app reads this one" in plan.text)
    s.check("the URL keeps its user, host, database and query",
            f"export DATABASE_URL=postgresql://madhav:{NEW}@localhost:5432/madhav_db?sslmode=prefer\r\n" in plan.text)
    s.check("a keyword connection string keeps its other parts",
            f"REPORTING_DSN=host=localhost dbname=madhav_db user=madhav password='{NEW}'\r\n" in plan.text)
    s.check("a setting that is not the database's is left alone, even with the same value",
            f"SMTP_PASSWORD='{OLD}'\r\n" in plan.text)
    s.check("…and is reported, by name", plan.untouched == [(10, "SMTP_PASSWORD")], plan.untouched)
    s.check("a commented-out line is not touched", "# DB_PASSWORD=commented-out\r\n" in plan.text)
    s.check("an unrelated value with an inline comment is not touched",
            "OLLAMA_MODEL=qwen3:8b        # or: mistral, phi3\r\n" in plan.text)
    s.check("the old password is gone from every database setting",
            OLD not in plan.text.replace(f"SMTP_PASSWORD='{OLD}'", "") and
            r.quote(OLD, safe="") not in plan.text)
    s.check("what the app would connect with is now the new password",
            r.connection_params(r.env_values(plan.text))["password"] == NEW)
    s.check("an empty DATABASE_URL still means the DB_* settings are used",
            r.connection_params(r.env_values(plan.text))["host"] == "localhost")
    again = r.plan_env_update(plan.text, OLD, "another")
    s.check("running it again on the result finds nothing left to change", again.changes == [], again.changes)
    lf = r.plan_env_update("DB_PASSWORD=" + OLD.replace(" ", "") + "\nX=1\n", OLD.replace(" ", ""), NEW)
    s.check("LF files stay LF", lf.text == f"DB_PASSWORD={NEW}\nX=1\n", repr(lf.text))
    # A made-up connection string, not a credential.  secret-scan: allow
    url_wins = r.connection_params({"DATABASE_URL": "postgresql://u:secret@h:6543/d", "DB_PASSWORD": "other"})  # secret-scan: allow
    s.check("a DATABASE_URL, when set, is what the app uses", url_wins["password"] == "secret" and
            str(url_wins["port"]) == "6543")

    # ------------------------------------------------------------------
    s.section("a rotation that works")
    folder, env = workspace()
    ctx = context(env)
    server = Server(OLD)
    r.set_role_password = server.set_password
    plan = r.plan_env_update(ctx.text, ctx.old, NEW)
    code, out = run(r.apply, ctx, plan, NEW, opener=server.opener)
    s.check("it reports success", code == 0, (code, out[-200:]))
    s.check("the server has the new password", server.password == NEW)
    s.check(".env is the rewritten file", env.read_text(encoding="utf-8") == plan.text)
    s.check("no pending file is left", not ctx.pending.exists())
    s.check("exactly one password change was made", server.alters == [NEW], len(server.alters))
    s.check("nothing it printed contains either password", silent(out, OLD, NEW), out[:0])
    s.check("it says where the new password is, and that it was not shown",
            "Backend/.env and nowhere else" in out and "not displayed" in out)
    s.check("it confirms the old password is refused", "the old password is refused" in out)

    # ------------------------------------------------------------------
    s.section("the new password does not connect")
    folder, env = workspace()
    ctx = context(env)
    original = env.read_bytes()
    server = Server(OLD)
    server.refuse = {NEW}
    r.set_role_password = server.set_password
    code, out = run(r.apply, ctx, r.plan_env_update(ctx.text, ctx.old, NEW), NEW, opener=server.opener)
    s.check("it reports failure", code == 1, code)
    s.check("the old password is back on the server", server.password == OLD and server.alters == [NEW, OLD])
    s.check(".env is untouched", env.read_bytes() == original)
    s.check("the pending file is removed", not ctx.pending.exists())
    s.check("it says nothing changed", "Nothing has changed" in out)
    s.check("and prints no password", silent(out, OLD, NEW))

    # ------------------------------------------------------------------
    s.section(".env cannot be replaced (open in an editor, say)")
    folder, env = workspace()
    ctx = context(env)
    original = env.read_bytes()
    server = Server(OLD)
    r.set_role_password = server.set_password

    def locked(_src, _dst):
        raise PermissionError("the file is in use")

    code, out = run(r.apply, ctx, r.plan_env_update(ctx.text, ctx.old, NEW), NEW, opener=server.opener,
                    promote=locked)
    s.check("it reports failure", code == 1, code)
    s.check("the old password is put back, so the app still starts", server.password == OLD)
    s.check(".env is untouched", env.read_bytes() == original)
    s.check("the pending file is removed", not ctx.pending.exists())
    s.check("and prints no password", silent(out, OLD, NEW))

    # ------------------------------------------------------------------
    s.section("the worst case: the database changed, .env could not be replaced, and the rollback failed")
    folder, env = workspace()
    ctx = context(env)
    original = env.read_bytes()
    server = Server(OLD)
    server.fail_alter_at = {2}                    # the rollback is the second change
    r.set_role_password = server.set_password
    plan = r.plan_env_update(ctx.text, ctx.old, NEW)
    code, out = run(r.apply, ctx, plan, NEW, opener=server.opener, promote=locked)
    s.check("it reports a half-done rotation with its own exit code", code == 3, code)
    s.check("the server has the new password", server.password == NEW)
    s.check(".env still has the old settings", env.read_bytes() == original)
    s.check("the new password is not lost: it is in the pending file",
            ctx.pending.exists() and ctx.pending.read_text(encoding="utf-8") == plan.text)
    s.check("it says exactly that, and how to finish",
            "HALF DONE" in out and "--recover" in out and ctx.pending.name in out and "Do not delete" in out)
    s.check("still without printing a password", silent(out, OLD, NEW))

    s.section("…running it again before recovering is stopped, with the way out")
    # The server now expects the new password, so connecting with .env's would
    # fail with nothing but "authentication failed". It has to say why first.
    dialled = []
    real_connect = r.connect
    r.connect = lambda params: dialled.append(params) or server.opener(params)
    try:
        for flags in (["--apply"], []):
            code, out = run(r.main, ["--env-file", str(env), "--skip-history", *flags])
            s.check(f"{'--apply' if flags else 'a dry run'} stops and points at --recover",
                    code == 1 and "--recover" in out and ctx.pending.name in out, (code, out[-200:]))
    finally:
        r.connect = real_connect
    s.check("without trying to connect at all", dialled == [], len(dialled))
    s.check("and without touching either file or the server",
            env.read_bytes() == original and ctx.pending.read_text(encoding="utf-8") == plan.text
            and server.password == NEW)

    s.section("…and --recover finishes it")
    code, out = run(r.recover, context(env), opener=server.opener)
    s.check("it sees the server accepts the new password", code == 0 and "NEW password" in out, (code, out))
    s.check(".env now holds the new settings", env.read_text(encoding="utf-8") == plan.text)
    s.check("the pending file is gone", not ctx.pending.exists())
    s.check("no password printed", silent(out, OLD, NEW))

    # ------------------------------------------------------------------
    s.section("--recover when the change was never made")
    folder, env = workspace()
    ctx = context(env)
    original = env.read_bytes()
    server = Server(OLD)
    r.write_private(ctx.pending, r.plan_env_update(ctx.text, ctx.old, NEW).text)   # killed before the change
    code, out = run(r.recover, context(env), opener=server.opener)
    s.check("it sees the server still accepts the old password", code == 0 and "OLD password" in out, (code, out))
    s.check("removes the pending file", not ctx.pending.exists())
    s.check("and leaves .env alone", env.read_bytes() == original)

    s.section("--recover when neither password works")
    folder, env = workspace()
    ctx = context(env)
    original = env.read_bytes()
    r.write_private(ctx.pending, r.plan_env_update(ctx.text, ctx.old, NEW).text)
    pending_bytes = ctx.pending.read_bytes()
    code, out = run(r.recover, context(env), opener=Server("changed by someone else").opener)
    s.check("it refuses to guess", code == 3 and "neither" in out, (code, out))
    s.check("and leaves both files exactly as they are",
            env.read_bytes() == original and ctx.pending.read_bytes() == pending_bytes)
    ctx.pending.unlink()
    code, out = run(r.recover, context(env), opener=Server(OLD).opener)
    s.check("with no pending file there is nothing to recover", code == 0 and "Nothing to recover" in out)

    # ------------------------------------------------------------------
    s.section("the server refuses the change, or cannot be reached")
    folder, env = workspace()
    ctx = context(env)
    original = env.read_bytes()
    server = Server(OLD)
    server.fail_alter_at = {1}
    r.set_role_password = server.set_password
    result, out = run(r.apply, ctx, r.plan_env_update(ctx.text, ctx.old, NEW), NEW, opener=server.opener)
    s.check("a refused change is reported as such", isinstance(result, r.RotationError) and
            "Nothing was changed" in str(result), repr(result))
    s.check("nothing is left behind", server.password == OLD and env.read_bytes() == original and
            not ctx.pending.exists())
    down = Server("unreachable")
    result, out = run(r.apply, ctx, r.plan_env_update(ctx.text, ctx.old, NEW), NEW, opener=down.opener)
    s.check("an unreachable server stops it before anything is written",
            isinstance(result, Exception) and not ctx.pending.exists() and env.read_bytes() == original)
    result, out = run(r.apply, ctx, r.plan_env_update(ctx.text, ctx.old, NEW), "a different value",
                      opener=server.opener)
    s.check("a rewritten file that would not connect with the new password is refused before any change",
            isinstance(result, r.RotationError) and server.password == OLD and not ctx.pending.exists())

    # ------------------------------------------------------------------
    s.section("what stops it before it starts")
    target = {"role_exists": True, "may_change": True, "connected_as": "madhav"}
    plan = r.plan_env_update(ctx.text, ctx.old, NEW)
    s.check("a clean setup has nothing in its way", r.preflight(ctx, plan, target, applying=True) == [],
            r.preflight(ctx, plan, target, applying=True))
    os.environ["DB_PASSWORD"] = "from-the-shell"
    try:
        problems = r.preflight(ctx, plan, target, applying=True)
    finally:
        del os.environ["DB_PASSWORD"]
    s.check("a password set in the shell's environment, which would override the file",
            any("DB_PASSWORD" in p and "override" in p for p in problems), problems)
    s.check("the password not being in the file at all",
            any("not found" in p for p in r.preflight(ctx, r.plan_env_update("X=1\n", OLD, NEW), target,
                                                      applying=True)))
    s.check("a role that does not exist",
            any("does not exist" in p for p in r.preflight(ctx, plan, {**target, "role_exists": False},
                                                           applying=True)))
    s.check("a connection that may not change the role, with what to do about it",
            any("--admin-env" in p for p in r.preflight(ctx, plan, {**target, "may_change": False}, applying=True)))
    r.write_private(ctx.pending, "x")
    s.check("an earlier run that did not finish",
            any("--recover" in p for p in r.preflight(ctx, plan, target, applying=True)))
    exc = s.raises(r.write_private, ctx.pending, "y")
    s.check("and the pending file is never overwritten", isinstance(exc, FileExistsError) and
            ctx.pending.read_text() == "x", repr(exc))
    ctx.pending.unlink()

    # ------------------------------------------------------------------
    s.section("what is sent to the server")
    import psycopg2.extensions as ext
    from psycopg2 import sql

    r.set_role_password = real_set_password
    sent: list[tuple[object, list]] = []

    class RecordingCursor(Cursor):
        def execute(self, statement, params=None):
            sent.append((statement, list(params or [])))

    class RecordingConn(Conn):
        committed = False

        def cursor(self):
            return RecordingCursor()

        def commit(self):
            RecordingConn.committed = True

    real_encrypt = ext.encrypt_password
    ext.encrypt_password = lambda password, user, scope=None, algorithm=None: "SCRAM-SHA-256$4096:stand-in-verifier"
    try:
        r.set_role_password(RecordingConn(), 'ma"dhav', NEW)
    finally:
        ext.encrypt_password = real_encrypt
    statement, params = sent[0]
    s.check("one statement", len(sent) == 1, len(sent))
    s.check("it changes a role's password and nothing else",
            isinstance(statement, sql.Composed) and "ALTER ROLE" in repr(statement) and "PASSWORD" in repr(statement)
            and not re.search(r"DROP|DELETE|TRUNCATE|CREATE|GRANT|REVOKE|pg_terminate", repr(statement), re.I))
    s.check("the role name is quoted as an identifier, not pasted in", "Identifier" in repr(statement) and
            'ma"dhav' in repr(statement))
    s.check("what is sent is the verifier, never the password", params == ["SCRAM-SHA-256$4096:stand-in-verifier"]
            and NEW not in repr(statement) and NEW not in repr(params))
    s.check("and it is committed", RecordingConn.committed)
    s.check("the verifier is treated as a secret too", r.scrub("SCRAM-SHA-256$4096:stand-in-verifier") == "<hidden>")

    # ------------------------------------------------------------------
    s.section("nothing prints a secret")
    s.check("a registered value is hidden wherever it appears",
            r.scrub(f"failed for {OLD} at postgresql://u:{r.quote(OLD, safe='')}@h/d") ==
            "failed for <hidden> at postgresql://u:<hidden>@h/d")
    prints = [line.strip() for line in source.splitlines()
              if re.search(r"\bprint\(", line) and not line.lstrip().startswith("#")]
    s.check("the script prints through one function, and that function hides them",
            prints == ["print(scrub(text), flush=True)"], prints)
    s.check("it writes to no log", "logging" not in source and "getLogger" not in source)
    s.check("no option takes a password or a connection string as an argument",
            not re.search(r"--(password|dsn|url|database-url)\b", source), "")
    s.check("an administrator's connection string comes from an environment variable only",
            "--admin-env" in source and "os.environ.get(admin_env)" in source)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        r._quiet_failure(RuntimeError, RuntimeError(f"could not connect with {NEW}"), None)
    s.check("an unexpected error prints no traceback and no secret",
            "Traceback" not in out.getvalue() and silent(out.getvalue(), NEW) and "<hidden>" in out.getvalue())

    # ------------------------------------------------------------------
    s.section("finding a committed credential in history")
    repo = Path(tempfile.mkdtemp(prefix="madhav-rotate-git-"))
    canary = "Canary-credential-7f3a9c"

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=check", "-c", "user.email=check@example.invalid",
                               "-c", "commit.gpgsign=false", *args], cwd=repo, capture_output=True, text=True)

    git("init", "-q")
    (repo / ".env.example").write_text(f"DB_USER=app\nDB_PASSWORD={canary}\n", encoding="utf-8")
    (repo / "notes.md").write_text(f"connect with postgresql://app:{canary}@db/app\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "add settings")
    (repo / ".env.example").write_text("DB_USER=app\nDB_PASSWORD=change-me\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "use a placeholder")
    found = r.committed_credentials(repo)
    s.check("a password a settings file once stated is found, though the file no longer has it",
            found == {canary}, len(found))
    s.check("the placeholder that replaced it is not mistaken for one", "change-me" not in found)
    where = r.history_locations(repo, {canary})
    s.check("every file that held it is located, not only the settings file",
            sorted(where.get(canary, {})) == [".env.example", "notes.md"], sorted(where.get(canary, {})))
    s.check("with the commit that first had it", bool(where[canary][".env.example"]["first"]))
    s.check("and whether the latest commit still does",
            where[canary][".env.example"]["at_head"] is False and where[canary]["notes.md"]["at_head"] is True,
            {k: v["at_head"] for k, v in where[canary].items()})
    s.check("placeholders and empty values are never reported as credentials",
            r.credentials_in("DB_PASSWORD=\nDB_PASSWORD=postgres\nPOSTGRES_PASSWORD=change-me-locally\n"
                             "DATABASE_URL=postgresql://u:${DB_PASSWORD}@h/d\nDB_PASSWORD=<your password>\n") == set())

    # ------------------------------------------------------------------
    s.section("the real dry run changes nothing")
    real_env = BACKEND / ".env"
    digest_before = hashlib.sha256(real_env.read_bytes()).hexdigest()
    real_ctx = r.load_context(real_env, None)
    proc = subprocess.run([sys.executable, str(SCRIPT), "--skip-history"], cwd=str(BACKEND.parent),
                          capture_output=True, text=True, encoding="utf-8", errors="replace", env=CLEAN_ENV)
    text = proc.stdout + proc.stderr
    s.check("it runs and exits cleanly", proc.returncode == 0, (proc.returncode, text[-300:]))
    s.check("it says it is a dry run and that nothing changed",
            "dry run" in text and "Nothing was changed" in text)
    s.check("it names the role and the settings it would update, by name",
            f"role        {real_ctx.role}" in text and "DB_PASSWORD" in text)
    s.check("it does not contain the real password", silent(text, real_ctx.old))
    s.check("the real .env is byte for byte the same",
            hashlib.sha256(real_env.read_bytes()).hexdigest() == digest_before)
    s.check("no pending file was created", not real_ctx.pending.exists())
    try:
        r.connect(real_ctx.params).close()
        still = True
    except Exception:  # noqa: BLE001
        still = False
    s.check("and the real credential still connects: nothing was rotated", still)

    # ------------------------------------------------------------------
    s.section("the files around it")
    def ignored(name: str) -> bool:
        return subprocess.run(["git", "check-ignore", "-q", name], cwd=str(BACKEND)).returncode == 0

    s.check("git ignores .env", ignored(".env"))
    s.check("…and any .env.<something>, including the pending file",
            ignored(".env.local") and ignored(".env" + r.PENDING_SUFFIX) and ignored(".env.production"))
    s.check("…but still tracks the example", not ignored(".env.example"))
    tracked = subprocess.run(["git", "ls-files"], cwd=str(BACKEND), capture_output=True, text=True).stdout.split()
    s.check("no real env file is tracked", [t for t in tracked if re.search(r"(^|/)\.env($|\.)", t)
                                             and not t.endswith((".example", ".template"))] == [])
    example = (BACKEND / ".env.example").read_text(encoding="utf-8")
    s.check("the example states no real database password", r.credentials_in(example) == set())
    s.check("the example does not contain the password in use", silent(example, real_ctx.old))
    frontend_ignore = (BACKEND.parent / "Frontend" / ".gitignore").read_text(encoding="utf-8")
    s.check("the frontend ignores its env files too", ".env*" in frontend_ignore)
    s.check("the how-to exists and gives both commands",
            all(part in (BACKEND / "compliance" / "credential_rotation.md").read_text(encoding="utf-8")
                for part in ("rotate_db_password.py --apply", "--recover", "Backend/.env")))
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    r.set_role_password = real_set_password
    os.environ.update(_loaded_by_import)

s.finish()

"""Rotate the PostgreSQL password the backend connects with.

    python Backend/scripts/rotate_db_password.py              # dry run: what would change
    python Backend/scripts/rotate_db_password.py --apply      # change it
    python Backend/scripts/rotate_db_password.py --recover    # finish or undo a run that was interrupted

Run it from the folder above `Backend/`. Without `--apply` nothing is changed,
anywhere: it reads, reports and stops.

**It never shows a password** — not the old one, not the new one, not a hash of
either. The new one is generated here, written to `Backend/.env` and to nothing
else, and is not displayed. To use it elsewhere, read it from that file.

What `--apply` does, in this order, and why the order matters:

1. Generates a new random password.
2. Writes the complete new `.env` beside the real one, as
   `.env.rotation-pending`. It is on disk *before* the database is touched, so
   a crash at any later point cannot lose the only copy of the new password.
3. Changes the role's password. What is sent to the server is the hashed
   verifier, never the password itself, so it cannot end up in a server log.
4. Opens a brand-new connection with the new password. If that fails, the old
   password is put back and nothing has changed.
5. Moves `.env.rotation-pending` over `.env`. If that fails, the old password
   is put back; if even that fails, the new password is still in
   `.env.rotation-pending` and the script says exactly what to do.

The only thing it changes in the database is one role's password. It ends no
session, and it does not touch git: a credential that was committed stays in
history, and the dry run lists where. Rotating is what makes that copy useless.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import secrets
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote, unquote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

ENV_FILE = ROOT / "Backend" / ".env"
PENDING_SUFFIX = ".rotation-pending"

#: Letters, digits, `-` and `_`: needs no quoting in a dotenv file, no escaping
#: in a connection URL, and nothing a shell or a YAML file would reinterpret.
PASSWORD_BYTES = 36

#: Settings that carry the database credential. A key outside these that holds
#: the same value is reported and left alone: it may belong to something else.
_PASSWORD_KEY = re.compile(r"^(DB|DATABASE|POSTGRES|POSTGRESQL|PG)_?PASS(WORD)?$", re.I)
_URL_KEY = re.compile(r"(_URL|_URI|_DSN)$", re.I)
_URL_VALUE = re.compile(r"^(?P<head>[a-z][a-z0-9+.\-]*://[^:/@\s]*:)(?P<pw>[^@\s]*)(?P<tail>@.*)$", re.I)
_KEYWORD_VALUE = re.compile(r"(?P<head>(?:^|\s)password=)(?P<pw>'[^']*'|\S+)", re.I)
_LINE = re.compile(r"^(?P<lead>\s*(?:export\s+)?)(?P<key>[A-Za-z_][A-Za-z0-9_]*)(?P<eq>\s*=\s*)(?P<rest>.*)$")
_ENV_FILE_NAME = re.compile(r"(^|/)\.env($|\.)|(^|/)config\.py$|settings[^/]*\.(py|json|ya?ml|toml)$|"
                            r"docker-compose[^/]*\.ya?ml$", re.I)
_PLACEHOLDER = re.compile(r"^(change[-_ ]?me.*|password|your[-_ ]?password.*|postgres|secret|example|x{3,}|"
                          r"<.*>|\*+|\$\{.*\}|)$", re.I)
_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".next", "storage", ".pytest_cache",
              ".mypy_cache", ".ruff_cache", "dist", "build"}

# ---------------------------------------------------------------------------
# Saying things without saying secrets
# ---------------------------------------------------------------------------

_SECRETS: set[str] = set()


def keep_secret(*values: str | None) -> None:
    """Register values that must never reach the terminal, in any form."""
    for value in values:
        if value and len(value) >= 4:
            _SECRETS.add(value)
            _SECRETS.add(quote(value, safe=""))


def scrub(text: Any) -> str:
    out = str(text)
    for value in sorted(_SECRETS, key=len, reverse=True):
        out = out.replace(value, "<hidden>")
    return out


def say(text: Any = "") -> None:
    print(scrub(text), flush=True)


def _quiet_failure(kind, exc, _trace) -> None:
    # No traceback: a frame's source line or a driver's message is not worth
    # the chance of it carrying a connection string.
    say(f"\nStopped: {kind.__name__}: {exc}")
    say("Nothing is displayed beyond this on purpose. No password was printed.")


class RotationError(Exception):
    """A refusal or a failure, already worded for the person running this."""


# ---------------------------------------------------------------------------
# The .env file
# ---------------------------------------------------------------------------

def new_password() -> str:
    return secrets.token_urlsafe(PASSWORD_BYTES)


def _split_value(rest: str) -> tuple[str, str, str, str]:
    """`rest` of a `KEY=rest` line -> (quote, value, quote, trailing)."""
    stripped = rest.lstrip()
    lead = rest[: len(rest) - len(stripped)]
    if stripped[:1] in ("'", '"'):
        q = stripped[0]
        end = stripped.find(q, 1)
        if end > 0:
            return lead + q, stripped[1:end], q, stripped[end + 1:]
    m = re.search(r"\s+#", stripped)
    value = stripped[: m.start()] if m else stripped.rstrip()
    return lead, value, "", stripped[len(value):]


@dataclass
class EnvChange:
    line: int
    key: str
    form: str                       # "password" | "url" | "keyword"


@dataclass
class EnvPlan:
    text: str
    changes: list[EnvChange] = field(default_factory=list)
    #: Keys that hold the same value but are not database settings.
    untouched: list[tuple[int, str]] = field(default_factory=list)


def plan_env_update(text: str, old: str, new: str) -> EnvPlan:
    """The same file with every copy of the database password replaced.

    Everything else is kept byte for byte: comments, order, quoting, blank
    lines and line endings. A key may appear more than once (the last one wins
    when it is read), so every occurrence is changed, not only the first.
    """
    plan = EnvPlan(text="")
    out: list[str] = []
    for number, raw in enumerate(text.splitlines(keepends=True), 1):
        body = raw.rstrip("\r\n")
        ending = raw[len(body):]
        m = _LINE.match(body)
        if not m or body.lstrip().startswith("#"):
            out.append(raw)
            continue
        key = m.group("key")
        q1, value, q2, trailing = _split_value(m.group("rest"))
        replaced: str | None = None
        form = ""
        if value == old:
            if _PASSWORD_KEY.match(key):
                replaced, form = new, "password"
            else:
                plan.untouched.append((number, key))
        else:
            url = _URL_VALUE.match(value)
            if url and unquote(url.group("pw")) == old:
                replaced, form = url.group("head") + quote(new, safe="") + url.group("tail"), "url"
            elif _URL_KEY.search(key) or key.upper() in ("DATABASE_URL", "DSN"):
                def swap(match: re.Match) -> str:
                    nonlocal form
                    held = match.group("pw")
                    if held.strip("'") != old:
                        return match.group(0)
                    form = "keyword"
                    return match.group("head") + (f"'{new}'" if held.startswith("'") else new)
                candidate = _KEYWORD_VALUE.sub(swap, value)
                if form:
                    replaced = candidate
        if replaced is None:
            out.append(raw)
            continue
        out.append(f"{m.group('lead')}{key}{m.group('eq')}{q1}{replaced}{q2}{trailing}{ending}")
        plan.changes.append(EnvChange(number, key, form))
    plan.text = "".join(out)
    return plan


def env_values(text: str) -> dict[str, str]:
    """Key -> value as a dotenv reader would see it (last occurrence wins)."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        m = _LINE.match(raw)
        if not m or raw.lstrip().startswith("#"):
            continue
        values[m.group("key")] = _split_value(m.group("rest"))[1]
    return values


def connection_params(values: dict[str, str]) -> dict[str, Any]:
    """How `Backend/db.py` would connect, given these settings."""
    from psycopg2.extensions import parse_dsn

    url = (values.get("DATABASE_URL") or "").strip()
    if url:
        params = dict(parse_dsn(url))
    else:
        params = {"host": values.get("DB_HOST") or "localhost", "port": values.get("DB_PORT") or "5432",
                  "dbname": values.get("DB_NAME") or "madhav_ai", "user": values.get("DB_USER") or "postgres",
                  "password": values.get("DB_PASSWORD") or "postgres"}
    params.setdefault("connect_timeout", values.get("DB_CONNECT_TIMEOUT") or "10")
    return params


def environment_overrides() -> list[str]:
    """Settings the process environment would supply instead of the file."""
    return sorted(k for k in ("DATABASE_URL", "DB_PASSWORD", "DB_USER", "DB_HOST", "DB_PORT", "DB_NAME")
                  if os.environ.get(k))


def write_private(path: Path, text: str) -> None:
    """Create `path` (it must not exist) readable by this user only, and flush it to disk."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# The database
# ---------------------------------------------------------------------------

def connect(params: dict[str, Any]):
    import psycopg2

    return psycopg2.connect(**params)


def password_is_checked(params: dict[str, Any], opener: Callable[[dict[str, Any]], Any] = connect) -> bool:
    """Whether this route into the server actually tests the password.

    With `trust` or `peer` in pg_hba.conf any password connects. Rotation still
    changes the stored password, but nothing over this route can prove it.
    """
    probe = dict(params, password=secrets.token_urlsafe(24))
    try:
        opener(probe).close()
    except Exception:
        return True
    return False


def describe_target(conn, role: str) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT current_user, current_database(), current_setting('server_version'), "
                    "current_setting('password_encryption')")
        user, database, version, method = cur.fetchone()
        cur.execute("SELECT rolsuper, rolcreaterole, rolcanlogin FROM pg_roles WHERE rolname = %s", [role])
        found = cur.fetchone()
        cur.execute("SELECT rolsuper, rolcreaterole FROM pg_roles WHERE rolname = current_user")
        me = cur.fetchone()
        cur.execute(
            "SELECT COALESCE(NULLIF(application_name, ''), '(no name)'), COALESCE(client_addr::text, 'local socket'), "
            "count(*) FROM pg_stat_activity WHERE usename = %s AND pid <> pg_backend_pid() "
            "GROUP BY 1, 2 ORDER BY 3 DESC, 1", [role])
        others = cur.fetchall()
    conn.rollback()
    return {"connected_as": user, "database": database, "server_version": version, "password_encryption": method,
            "role_exists": found is not None, "role_can_login": bool(found and found[2]),
            "may_change": user == role or bool(me and (me[0] or me[1])), "others": others}


def set_role_password(conn, role: str, password: str) -> None:
    """Change one role's password. The server is sent the verifier, not the password."""
    from psycopg2 import sql
    from psycopg2.extensions import encrypt_password

    verifier = encrypt_password(password, role, scope=conn)
    keep_secret(verifier)
    with conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER ROLE {} WITH PASSWORD %s").format(sql.Identifier(role)), [verifier])
    conn.commit()


# ---------------------------------------------------------------------------
# Where the credential has been written down
# ---------------------------------------------------------------------------

def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _git(repo: Path, *args: str, binary: bool = False):
    proc = subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=str(repo), capture_output=True)
    if proc.returncode != 0:
        return b"" if binary else ""
    return proc.stdout if binary else proc.stdout.decode("utf-8", errors="replace")


def repositories() -> list[Path]:
    return [p for p in (ROOT / "Backend", ROOT / "Frontend") if (p / ".git").exists()]


def credentials_in(text: str) -> set[str]:
    """Database passwords a settings file states, placeholders left out."""
    found: set[str] = set()
    for raw in text.splitlines():
        m = _LINE.match(raw)
        if not m or raw.lstrip().startswith("#"):
            continue
        value = _split_value(m.group("rest"))[1]
        if _PASSWORD_KEY.match(m.group("key")) and not _PLACEHOLDER.match(value):
            found.add(value)
        url = _URL_VALUE.match(value)
        if url and not _PLACEHOLDER.match(unquote(url.group("pw"))):
            found.add(unquote(url.group("pw")))
    return found


def _history_objects(repo: Path) -> list[tuple[str, str]]:
    """(object id, path) for every file version any commit has held."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for line in _git(repo, "rev-list", "--all", "--objects").splitlines():
        oid, _, path = line.partition(" ")
        if path and oid not in seen:
            seen.add(oid)
            out.append((oid, path))
    return out


def _history_blobs(repo: Path, only: Callable[[str], bool] | None = None,
                   limit: int = 5_000_000) -> Iterable[tuple[str, str, bytes]]:
    """(blob id, path, content) from history, read through one `git cat-file` process.

    One request, one answer, in step: nothing is queued on either pipe, so the
    two processes cannot block each other however many objects there are.
    """
    wanted = [(oid, path) for oid, path in _history_objects(repo) if only is None or only(path)]
    if not wanted:
        return
    proc = subprocess.Popen(["git", "cat-file", "--batch"], cwd=str(repo), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        for oid, path in wanted:
            proc.stdin.write(oid.encode("ascii") + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) != 3:
                continue                        # "<id> missing"
            size = int(header[2])
            data = proc.stdout.read(size)
            proc.stdout.read(1)                 # the newline that ends every object
            if header[1] == b"blob" and size <= limit:
                yield oid, path, data
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.wait()


def committed_credentials(repo: Path) -> set[str]:
    """Database passwords that settings files in this repository's history have stated."""
    found: set[str] = set()
    for _oid, _path, data in _history_blobs(repo, only=lambda path: bool(_ENV_FILE_NAME.search(path))):
        found |= credentials_in(data.decode("utf-8", errors="replace"))
    return found


def _needles(values: Iterable[str]) -> dict[bytes, str]:
    out: dict[bytes, str] = {}
    for value in values:
        out[value.encode("utf-8")] = value
        encoded = quote(value, safe="")
        if encoded != value:
            out[encoded.encode("utf-8")] = value
    return out


def history_locations(repo: Path, values: set[str]) -> dict[str, dict[str, dict[str, Any]]]:
    """value -> path -> {first, versions, at_head}: where history holds the value."""
    needles = _needles(values)
    hits: dict[str, dict[str, set[str]]] = {}
    for blob, path, data in _history_blobs(repo):
        for needle, value in needles.items():
            if needle in data:
                hits.setdefault(value, {}).setdefault(path, set()).add(blob)
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for value, paths in hits.items():
        for path, blobs in paths.items():
            commits: dict[str, str] = {}
            for blob in blobs:
                for line in _git(repo, "log", "--all", "--format=%h %ad", "--date=short",
                                 f"--find-object={blob}").splitlines():
                    short, _, day = line.partition(" ")
                    commits[short] = day
            # `--find-object` names the commits that added or removed a version
            # holding the value, so the earliest is where it was first committed.
            ordered = sorted(commits.items(), key=lambda item: item[1])
            head = _git(repo, "show", f"HEAD:{path}", binary=True) or b""
            out.setdefault(value, {})[path] = {
                "first": ordered[0] if ordered else None, "versions": len(blobs),
                "at_head": any(needle in head for needle, v in needles.items() if v == value)}
    return out


def working_tree_locations(values: set[str]) -> dict[str, list[tuple[str, str]]]:
    """value -> [(path relative to the workspace, 'tracked' | 'ignored' | 'untracked' | 'outside a repository')]."""
    needles = _needles(values)
    status: dict[Path, str] = {}
    for repo in repositories():
        for rel in _git(repo, "ls-files").splitlines():
            status[repo / rel] = "tracked"
        for rel in _git(repo, "ls-files", "--others", "--exclude-standard").splitlines():
            status[repo / rel] = "untracked"
    out: dict[str, list[tuple[str, str]]] = {}
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in files:
            path = Path(folder) / name
            try:
                if path.stat().st_size > 5_000_000:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            for needle, value in needles.items():
                if needle in data:
                    inside = any(repo in path.parents for repo in repositories())
                    kind = status.get(path, "ignored by git" if inside else "outside a repository")
                    row = (path.relative_to(ROOT).as_posix(), kind)
                    if row not in out.setdefault(value, []):
                        out[value].append(row)
    return out


def exposure_report(current: str, *, history: bool = True) -> dict[str, Any]:
    """Where the live credential, and any other one ever committed, is written down."""
    committed: set[str] = set()
    per_repo: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    if history:
        for repo in repositories():
            committed |= committed_credentials(repo)
    keep_secret(*committed)
    everything = committed | {current}
    if history:
        for repo in repositories():
            per_repo[repo.name] = history_locations(repo, everything)
    tree = working_tree_locations(everything)
    return {"committed": committed, "history": per_repo, "tree": tree, "searched_history": history,
            "remotes": {repo.name: re.sub(r"://[^@/\s]+@", "://<credentials>@",
                                          " ".join(sorted(set(_git(repo, "remote", "-v").split()[1::3]))))
                        for repo in repositories()}}


def print_exposure(report: dict[str, Any], current: str) -> bool:
    """Print the report. Returns whether the live credential is in a tracked file or in history."""
    exposed = False
    others = sorted(report["committed"] - {current}, key=_digest)
    labelled = [(current, "The password in use today")] + [
        (value, f"An earlier password, no longer the one in use (#{n})") for n, value in enumerate(others, 1)]
    say("\nWhere database passwords have been written down")
    say("  (locations only; no value is shown)")
    for value, label in labelled:
        say(f"\n  {label}")
        rows = report["tree"].get(value, [])
        expected = {"Backend/.env"} if value == current else set()
        for path, kind in sorted(rows):
            note = "  <- where it belongs" if path in expected else ""
            say(f"    on disk now   {path}  [{kind}]{note}")
            if kind == "tracked":
                exposed = exposed or value == current
        if not rows:
            say("    on disk now   nowhere")
        if not report["searched_history"]:
            say("    git history   not searched (--skip-history)")
            continue
        found = False
        for repo, by_value in report["history"].items():
            for path, info in sorted(by_value.get(value, {}).items()):
                found = True
                first = info["first"]
                since = f"first committed in {first[0]} on {first[1]}" if first else "in unreachable objects"
                now = ("STILL IN THE LATEST COMMIT" if info["at_head"] else "not in the latest commit")
                say(f"    git history   {repo}/{path}: {since}, {info['versions']} version(s) of the file; {now}")
                exposed = exposed or value == current
        if not found:
            say("    git history   never committed")
    remotes = {k: v for k, v in report["remotes"].items() if v}
    if remotes:
        say("\n  These repositories have been pushed to a remote, so a committed value is there too:")
        for repo, url in remotes.items():
            say(f"    {repo}: {url}")
    return exposed


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

@dataclass
class Context:
    env_file: Path
    pending: Path
    text: str
    values: dict[str, str]
    params: dict[str, Any]
    admin_params: dict[str, Any]
    role: str
    old: str


def load_context(env_file: Path, admin_env: str | None) -> Context:
    if not env_file.is_file():
        raise RotationError(f"{env_file} does not exist. There is no credential here to rotate.")
    text = env_file.read_text(encoding="utf-8")
    values = env_values(text)
    params = connection_params(values)
    old = str(params.get("password") or "")
    if not old:
        raise RotationError("The settings in this file connect without a password. There is nothing to rotate.")
    keep_secret(old)
    role = str(params.get("user") or "")
    admin_params = params
    if admin_env:
        from psycopg2.extensions import parse_dsn

        raw = os.environ.get(admin_env)
        if not raw:
            raise RotationError(f"--admin-env names {admin_env}, which is not set in the environment.")
        admin_params = dict(parse_dsn(raw))
        keep_secret(str(admin_params.get("password") or ""), raw)
        admin_params.setdefault("connect_timeout", "10")
    return Context(env_file, env_file.with_name(env_file.name + PENDING_SUFFIX), text, values, params,
                   admin_params, role, old)


def preflight(ctx: Context, plan: EnvPlan, target: dict[str, Any], *, applying: bool) -> list[str]:
    """Reasons this rotation must not run. Empty means it may."""
    problems: list[str] = []
    overrides = environment_overrides()
    if overrides:
        problems.append("These are set in this shell's environment and override the file: "
                        + ", ".join(overrides) + ". Unset them, or run this from a fresh shell: a backend started "
                        "from here would use them instead of what this writes.")
    if not plan.changes:
        problems.append("The password the backend connects with was not found in this file under a database "
                        "setting, so there is nothing here to update.")
    if not target["role_exists"]:
        problems.append(f"The role {ctx.role} does not exist on this server.")
    elif not target["may_change"]:
        problems.append(f"Connected as {target['connected_as']}, which may not change {ctx.role}'s password. "
                        "Pass an administrator's connection string in an environment variable with --admin-env.")
    if ctx.pending.exists():
        problems.append(f"{ctx.pending.name} exists: an earlier run did not finish. Run with --recover first.")
    if applying and not os.access(ctx.env_file, os.W_OK):
        problems.append(f"{ctx.env_file} is not writable.")
    if applying and not os.access(ctx.env_file.parent, os.W_OK):
        problems.append(f"{ctx.env_file.parent} is not writable.")
    return problems


def print_plan(ctx: Context, plan: EnvPlan, target: dict[str, Any], checked: bool) -> None:
    say("Target")
    say(f"  server      {ctx.params.get('host')}:{ctx.params.get('port')}  (PostgreSQL {target['server_version']})")
    say(f"  database    {target['database']}")
    say(f"  role        {ctx.role}  (connected as {target['connected_as']})")
    say(f"  stored as   {target['password_encryption']} verifier; the password itself is never sent to the server")
    say(f"  checked     {'yes: this connection is refused with a wrong password' if checked else 'NO: see below'}")
    if not checked:
        say("              This route into the server accepts any password (trust or peer in pg_hba.conf).")
        say("              The stored password would still change, but nothing over this route can prove it,")
        say("              and anyone who can reach the server this way does not need the password at all.")
    try:
        shown = ctx.env_file.relative_to(ROOT).as_posix()
    except ValueError:              # a settings file outside the workspace (the hidden --env-file)
        shown = str(ctx.env_file)
    say(f"\nWhat would change in {shown}")
    for change in plan.changes:
        what = {"password": "the value", "url": "the password inside the URL",
                "keyword": "the password= part"}[change.form]
        say(f"  line {change.line:<4} {change.key:<20} {what}")
    for line, key in plan.untouched:
        say(f"  line {line:<4} {key:<20} holds the same value but is not a database setting: LEFT ALONE")
    say("  every other line is kept exactly as it is.")
    say(f"\nOther connections using {ctx.role} right now")
    if target["others"]:
        for app, client, n in target["others"]:
            say(f"  {n} from {client}, application {app}")
        say("  They are not disconnected. A connection that is already open stays open; the old password stops")
        say("  working only when something tries to connect again. Each of them needs the new value then.")
    else:
        say("  none")


def restore_old(admin, ctx: Context) -> bool:
    try:
        set_role_password(admin, ctx.role, ctx.old)
        return True
    except Exception as exc:  # noqa: BLE001
        say(f"  could not put the old password back: {type(exc).__name__}")
        return False


def apply(ctx: Context, plan: EnvPlan, new: str, *, opener: Callable[[dict[str, Any]], Any] = connect,
          promote: Callable[[Path, Path], None] = os.replace) -> int:
    """Steps 2 to 5 of the module docstring. Returns the process exit code."""
    new_params = connection_params(env_values(plan.text))
    if str(new_params.get("password") or "") != new:
        raise RotationError("The rewritten file would not connect with the new password. Nothing was changed.")

    # Connected before anything is written: if the server cannot be reached,
    # there is nothing to clean up.
    admin = opener(ctx.admin_params)
    try:
        say("\n1. Writing the new settings beside the real file ...")
        write_private(ctx.pending, plan.text)
        say(f"   {ctx.pending.name} written (git ignores it).")

        say("2. Changing the role's password ...")
        try:
            set_role_password(admin, ctx.role, new)
        except Exception as exc:
            admin.rollback()
            ctx.pending.unlink(missing_ok=True)
            raise RotationError(f"The server refused the change ({type(exc).__name__}). Nothing was changed.") from None
        say("   changed.")

        say("3. Connecting again with the new password ...")
        try:
            fresh = opener(new_params)
            with fresh.cursor() as cur:
                cur.execute("SELECT current_user")
                cur.fetchone()
            fresh.close()
        except Exception as exc:
            say(f"   it did not connect ({type(exc).__name__}). Putting the old password back ...")
            if restore_old(admin, ctx):
                ctx.pending.unlink(missing_ok=True)
                say("   restored. Nothing has changed: the old password still works and .env is untouched.")
                return 1
            return unfinished(ctx)
        say("   connected.")

        say("4. Replacing .env ...")
        try:
            promote(ctx.pending, ctx.env_file)
        except OSError as exc:
            say(f"   could not replace it ({type(exc).__name__}: is the file open in another program?).")
            say("   Putting the old password back ...")
            if restore_old(admin, ctx):
                ctx.pending.unlink(missing_ok=True)
                say("   restored. Nothing has changed: the old password still works and .env is untouched.")
                return 1
            return unfinished(ctx)
        say("   replaced.")
    finally:
        admin.close()

    say("5. Checking the result ...")
    try:
        check = opener(connection_params(env_values(ctx.env_file.read_text(encoding="utf-8"))))
        check.close()
        say("   .env connects.")
    except Exception as exc:  # noqa: BLE001
        say(f"   .env does NOT connect ({type(exc).__name__}). The password was changed and .env was replaced;")
        say("   check that nothing rewrote the file, then run with --recover.")
        return 2
    if password_is_checked(ctx.params, opener):
        try:
            opener(ctx.params).close()
            say("   WARNING: the old password still connects. The server may be using another auth rule.")
        except Exception:
            say("   the old password is refused.")
    say("\nDone. The new password is in Backend/.env and nowhere else. It was not displayed.")
    return 0


def unfinished(ctx: Context) -> int:
    say("\nThe rotation is HALF DONE and needs a hand.")
    say("  The database now expects the new password.")
    say(f"  Backend/.env still holds the old one, and the new one is in Backend/{ctx.pending.name}.")
    say("  Nothing is lost. To finish it:")
    say("    python Backend/scripts/rotate_db_password.py --recover")
    say(f"  or, by hand: close anything that has Backend/.env open, then rename {ctx.pending.name} to .env.")
    say("  Do not delete the pending file: it is the only copy of the new password.")
    return 3


def recover(ctx: Context, *, opener: Callable[[dict[str, Any]], Any] = connect,
            promote: Callable[[Path, Path], None] = os.replace) -> int:
    """Finish or undo an interrupted run, by seeing which credential the server accepts."""
    if not ctx.pending.exists():
        say("There is no interrupted rotation: no pending file. Nothing to recover.")
        return 0
    pending_params = connection_params(env_values(ctx.pending.read_text(encoding="utf-8")))
    keep_secret(str(pending_params.get("password") or ""))
    if not password_is_checked(ctx.params, opener):
        say("This route into the server accepts any password, so it cannot tell which one is current.")
        say(f"Decide by hand: {ctx.pending.name} holds the new settings, .env the old ones.")
        return 3

    def works(params: dict[str, Any]) -> bool:
        try:
            opener(params).close()
            return True
        except Exception:
            return False

    if works(pending_params):
        say("The server accepts the NEW password: the change was made, and .env was not replaced.")
        promote(ctx.pending, ctx.env_file)
        say("Replaced .env with the pending settings. The rotation is complete.")
        return 0
    if works(ctx.params):
        say("The server accepts the OLD password: the change was never made.")
        ctx.pending.unlink()
        say("Removed the pending file. Nothing was rotated; run again when ready.")
        return 0
    say("The server accepts neither. Both files are left exactly as they are.")
    say("Someone else may have changed the password; an administrator has to set it.")
    return 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rotate the PostgreSQL password the backend connects with.",
                                     epilog="Without --apply this changes nothing.")
    parser.add_argument("--apply", action="store_true", help="make the change (default: dry run)")
    parser.add_argument("--recover", action="store_true", help="finish or undo an interrupted run")
    parser.add_argument("--skip-history", action="store_true",
                        help="do not search git history for committed passwords (faster)")
    parser.add_argument("--admin-env", metavar="NAME",
                        help="environment variable holding an administrator's connection string, for when the "
                             "role cannot change its own password. Never passed as an argument.")
    parser.add_argument("--env-file", type=Path, default=ENV_FILE, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    sys.excepthook = _quiet_failure

    try:
        ctx = load_context(args.env_file.resolve(), args.admin_env)
        if args.recover:
            return recover(ctx)

        say("DATABASE PASSWORD ROTATION" + ("" if args.apply else "  (dry run: nothing will be changed)"))
        say()
        if ctx.pending.exists():
            # Said before connecting: after a half-done run the server expects
            # the new password, so the connection below would only fail with
            # "authentication failed" and say nothing about why.
            say(f"{ctx.pending.name} exists: an earlier run did not finish, and the database may already")
            say("expect the password in that file rather than the one in .env. Nothing was changed. Run:")
            say("  python Backend/scripts/rotate_db_password.py --recover")
            return 1
        admin = connect(ctx.admin_params)
        try:
            target = describe_target(admin, ctx.role)
        finally:
            admin.close()
        new = new_password()
        keep_secret(new)
        plan = plan_env_update(ctx.text, ctx.old, new)
        checked = password_is_checked(ctx.params)
        print_plan(ctx, plan, target, checked)
        exposed = print_exposure(exposure_report(ctx.old, history=not args.skip_history), ctx.old)

        problems = preflight(ctx, plan, target, applying=args.apply)
        if problems:
            say("\nThis cannot run yet:")
            for problem in problems:
                say(f"  - {problem}")
            return 1
        if not args.apply:
            say("\nDry run complete. Nothing was changed: not the database, not any file.")
            if exposed:
                say("The password in use today is in a tracked file or in git history. Treat it as known to others.")
            say("To rotate:  python Backend/scripts/rotate_db_password.py --apply")
            return 0
        return apply(ctx, plan, new)
    except RotationError as exc:
        say(f"\nStopped: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

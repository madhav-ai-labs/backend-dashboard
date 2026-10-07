"""Look for credentials in the files git tracks, in both repositories.

    python Backend/scripts/check_secrets.py            # scan; exit 1 if anything is found
    python Backend/scripts/check_secrets.py --staged   # only what is staged for commit

A committed secret is not undone by deleting it: it stays in history and in
every clone. This is the check to run before a commit (it is fast, and reads
nothing but tracked text files) and the one to wire into a pre-commit hook or a
CI job when either exists.

It reports the file, the line and which rule matched. **It never prints the
value** — a scanner that echoes what it found has just copied the secret into a
terminal log.

Two kinds of rule:

* **Shapes.** Things that are a credential by their form wherever they appear:
  a private-key block, a cloud access key, a live payment key, a database URL
  with a password in it.
* **Assignments in configuration files.** In `.env.example` and friends, a
  variable whose name says it is a secret must be empty or an obvious
  placeholder. Code is not held to this: a test that sets `password="hunter2"`
  is not a leak.

What it does not do: read git history. A secret that was committed and later
removed is still in history, and only rotating it helps.

A line that must contain something secret-shaped on purpose (a test vector) can
carry `secret-scan: allow` in a comment.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[2]
REPOSITORIES = ("Backend", "Frontend")
ALLOW = "secret-scan: allow"
MAX_BYTES = 1_500_000

SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".woff", ".woff2", ".ttf", ".zip",
                 ".lock", ".tsbuildinfo", ".svg", ".docx"}
SKIP_NAMES = {"package-lock.json", "requirements.lock", "duplicates_report.json"}

SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Razorpay live key", re.compile(r"\brzp_live_[A-Za-z0-9]{10,}")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{20,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("provider secret key", re.compile(r"\b(?:sk|gsk)[-_](?:live|proj|ant)?[-_]?[A-Za-z0-9]{24,}\b")),
    ("database URL with a password", re.compile(r"\bpostgres(?:ql)?://[^\s:/@]+:(?!\$|<|\{|\*|password@|changeme@)[^\s@/]{4,}@")),
    ("bearer token", re.compile(r"(?i)\bauthorization\s*[:=]\s*[\"']?bearer\s+[A-Za-z0-9._-]{24,}")),
)

CONFIG_FILE = re.compile(r"(?:^|/)(?:\.env(?:\..+)?|.*\.env|.*\.ini|docker-compose[^/]*\.ya?ml)$", re.IGNORECASE)
SECRET_NAME = re.compile(r"(?i)(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|PRIVATE_?KEY|WEBHOOK_?SECRET|KEY_SECRET)")
ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
PLACEHOLDER = re.compile(
    r"(?i)^(?:|[\"']{2}|<[^>]*>|\$\{?[A-Z_]+\}?|x{3,}|\*{3,}|\.{3,}|none|null|false|true|\d+"
    r"|.*(?:change[-_ ]?me|your[-_ ]|example|placeholder|dummy|replace|todo|not[-_ ]set|secret[-_ ]here).*)$")


def tracked(repo: Path, staged: bool) -> list[Path]:
    command = ["git", "-C", str(repo), "diff", "--cached", "--name-only", "--diff-filter=ACM"] if staged \
        else ["git", "-C", str(repo), "ls-files"]
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    return [repo / line for line in done.stdout.splitlines() if line.strip()]


def scan_file(path: Path, rel: str) -> list[tuple[str, int, str]]:
    if path.suffix.lower() in SKIP_SUFFIXES or path.name in SKIP_NAMES:
        return []
    try:
        if path.stat().st_size > MAX_BYTES:
            return []
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    found: list[tuple[str, int, str]] = []
    config = bool(CONFIG_FILE.search(rel))
    for number, line in enumerate(text.splitlines(), start=1):
        if ALLOW in line:
            continue
        for rule, pattern in SHAPES:
            if pattern.search(line):
                found.append((rel, number, rule))
        if config and not line.lstrip().startswith("#"):
            match = ASSIGNMENT.match(line)
            if match and SECRET_NAME.search(match.group(1)):
                value = match.group(2).split(" #", 1)[0].strip().strip("\"'")
                if not PLACEHOLDER.match(value):
                    found.append((rel, number, f"{match.group(1)} is set to a real-looking value"))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--staged", action="store_true", help="scan only files staged for commit")
    args = parser.parse_args()

    findings: list[tuple[str, int, str]] = []
    scanned = 0
    for name in REPOSITORIES:
        repo = WORKSPACE / name
        if not (repo / ".git").exists():
            print(f"{name}: not a git repository here, skipped")
            continue
        files = tracked(repo, args.staged)
        scanned += len(files)
        for path in files:
            findings += scan_file(path, f"{name}/{path.relative_to(repo).as_posix()}")
    for rel, number, rule in findings:
        print(f"  {rel}:{number}  {rule}")
    print(f"{scanned} tracked file(s) scanned, {len(findings)} finding(s). History is not scanned.")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())

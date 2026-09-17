"""Run backend check suites one after another and summarise.

    python Backend/scratchpad/run_battery.py                 # every *_check.py here
    python Backend/scratchpad/run_battery.py auth account    # only these

Each suite runs in its own process (they os._exit and hold daemon workers);
the last lines of each are kept, and the summary names every failure.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PY = sys.executable


def main() -> int:
    wanted = sys.argv[1:]
    suites = sorted(p for p in HERE.glob("*_check.py"))
    if wanted:
        suites = [p for p in suites if any(p.stem.startswith(w) for w in wanted)]
    results = []
    for path in suites:
        started = time.time()
        try:
            proc = subprocess.run([PY, str(path)], cwd=str(ROOT), capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=1800)
            out = proc.stdout + proc.stderr
            code = proc.returncode
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            code = -9
        lines = [ln for ln in out.splitlines() if ln.strip()]
        fails = [ln.strip() for ln in lines if ln.strip().startswith("FAIL")]
        tail = lines[-1] if lines else ""
        results.append((path.stem, code, round(time.time() - started), tail, fails))
        print(f"{'OK  ' if code == 0 else 'FAIL'} {path.stem:40s} {round(time.time() - started):4d}s  {tail[:90]}",
              flush=True)
        for f in fails[:12]:
            print(f"        {f[:160]}", flush=True)
        if code != 0 and not fails:
            for ln in lines[-15:]:
                print(f"        | {ln[:200]}", flush=True)
    bad = [r for r in results if r[1] != 0]
    print(f"\n{len(results) - len(bad)}/{len(results)} suites passed")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""How large can `num_ctx` be on this machine before it leaves the GPU?

Report 3 measured 8,192 and found it free: the same tokens a second as the
4,096 default, for 0.6 GB more memory. The model's own limit is 40,960. Nobody
measured anything in between, and the difference matters: with `num_predict`
2,200 for drafting, a window of 8,192 leaves under 6,000 tokens for the prompt,
which is barely more than the default this is replacing.

So measure it. For each candidate window, send one short request (which loads
the model with that window), then read `/api/ps` for how much of the model sits
in VRAM. A window that spills to system RAM is slower by a lot, and that -- not
the window itself -- is what would make a lawyer wait.

Read-only. Loads and unloads the model; writes nothing.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/num_ctx_headroom.py
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request

sys.path.insert(0, ".")

BASE = "http://localhost:11434"
MODEL = "qwen3:8b"
CANDIDATES = (4096, 8192, 12288, 16384, 24576, 32768)

#: Long enough that the window is really allocated, short enough to stay quick.
PROMPT = ("The applicant seeks statutory bail under the proviso to Section 167(2) of the Code "
          "of Criminal Procedure, 1973, read with Section 36A(4) of the NDPS Act, 1985. ") * 20


def post(path: str, body: dict) -> dict:
    req = urllib.request.Request(f"{BASE}{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.loads(resp.read())


def ps() -> dict:
    with urllib.request.urlopen(f"{BASE}/api/ps", timeout=30) as resp:
        return json.loads(resp.read())


def gb(n: int | None) -> str:
    return f"{(n or 0) / 1_000_000_000:5.2f}"


def main() -> int:
    print(f"model: {MODEL}\n")
    print(f"{'num_ctx':>8}{'total GB':>10}{'in VRAM':>10}{'on GPU':>9}"
          f"{'load s':>9}{'tok/s':>8}{'prompt tok':>12}")
    print("-" * 66)
    for window in CANDIDATES:
        # Unload first, so each window is a clean load rather than a reuse.
        try:
            post("/api/chat", {"model": MODEL, "messages": [], "keep_alive": 0})
        except Exception:
            pass
        time.sleep(2)
        started = time.monotonic()
        try:
            data = post("/api/chat", {
                "model": MODEL,
                "messages": [{"role": "user", "content": PROMPT}],
                "stream": False, "think": False,
                "options": {"num_ctx": window, "num_predict": 48, "temperature": 0},
            })
        except Exception as exc:                      # a window the runtime refuses
            print(f"{window:>8}  FAILED: {type(exc).__name__}: {exc}")
            continue
        elapsed = time.monotonic() - started
        running = next((m for m in ps().get("models", []) if m.get("name") == MODEL), {})
        size, vram = running.get("size"), running.get("size_vram")
        share = f"{100 * (vram or 0) / size:4.0f}%" if size else "    ?"
        eval_count = int(data.get("eval_count") or 0)
        eval_ns = int(data.get("eval_duration") or 0)
        rate = f"{eval_count / (eval_ns / 1e9):6.1f}" if eval_ns else "     ?"
        print(f"{window:>8}{gb(size):>10}{gb(vram):>10}{share:>9}"
              f"{elapsed:>9.1f}{rate:>8}{int(data.get('prompt_eval_count') or 0):>12}")
    print("-" * 66)
    print("\nPick the largest window that is still 100% on the GPU, then leave a margin:")
    print("this machine also runs the embedder and the user's own browser.")
    try:
        post("/api/chat", {"model": MODEL, "messages": [], "keep_alive": 0})
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Synthetic CPU load job (honest benchmark only; no client work, no revenue).
Burns sha256 iterations so pool parallelism is measurable across processes."""
import hashlib, os, time
from common.policy import PolicyError

MAX_ITERATIONS, MAX_SLEEP_S = 20_000_000, 60

def run(payload, out_dir=None):
    it = payload.get("iterations", 200_000)
    sleep_s = payload.get("sleep_s", 0)
    if not isinstance(it, int) or isinstance(it, bool) or not (0 <= it <= MAX_ITERATIONS):
        raise PolicyError(f"iterations must be int 0..{MAX_ITERATIONS}")
    if not isinstance(sleep_s, (int, float)) or not (0 <= sleep_s <= MAX_SLEEP_S):
        raise PolicyError(f"sleep_s must be 0..{MAX_SLEEP_S}")
    t0 = time.time(); h = b"shezeni-synthetic-load"
    for _ in range(it):
        h = hashlib.sha256(h).digest()
    if sleep_s:
        time.sleep(float(sleep_s))
    return {"kind": "compute", "synthetic": True, "label": str(payload.get("label", ""))[:80],
            "iterations": it, "sleep_s": sleep_s, "pid": os.getpid(),
            "elapsed_s": round(time.time() - t0, 3), "digest_prefix": h.hex()[:16]}

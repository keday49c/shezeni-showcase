"""Render/dispatch queue worker: claims jobs by priority (atomic, leased),
routes to workers, retry+dead-letter via common.queue. Policy violations and
missing files dead-letter immediately; engine_unavailable retries with long
backoff (host may gain tesseract) instead of fake 'done'.
Run: python3 -m workers.render_queue_worker --once|--loop [--max-jobs N] [--health]"""
import os, sys, time, argparse, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from common.queue import Queue
from common.policy import PolicyError
from workers import video_worker, ocr_worker, dubbing_worker, compute_worker
from workers.dubbing_worker import NeedsInputError

ROUTES = {"video_cut": video_worker.run, "ocr": ocr_worker.run,
          "dubbing": dubbing_worker.run, "compute": compute_worker.run}
BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

def process_one(q, out_root=None, worker_id=None):
    job = q.claim(kinds=list(ROUTES))
    if not job: return None
    out = os.path.join(out_root or os.path.join(BASE, "out"), job["kind"], job["id"])
    try:
        result = ROUTES[job["kind"]](job["payload"], out)
        if isinstance(result, dict) and result.get("status") == "engine_unavailable":
            status = q.fail(job["id"], "engine_unavailable: " + str(result.get("reason") or "engine ausente neste host")[:300],
                            retryable=True, backoff_seconds=3600)
            return {"job": job["id"], "kind": job["kind"], "status": f"deferred_{status}",
                    "result": result}
        if isinstance(result, dict):
            result = {**result, "_worker": {"id": worker_id, "pid": os.getpid()}}
        q.complete(job["id"], result)
        return {"job": job["id"], "kind": job["kind"], "status": "done", "result": result}
    except NeedsInputError as e:
        q.fail(job["id"], f"needs_input: {e}", retryable=False)
        return {"job": job["id"], "kind": job["kind"], "status": "dead_needs_input", "error": str(e)}
    except PolicyError as e:
        q.fail(job["id"], f"policy: {e}", retryable=False)
        return {"job": job["id"], "kind": job["kind"], "status": "dead_policy", "error": str(e)}
    except FileNotFoundError as e:
        q.fail(job["id"], f"missing input: {e}", retryable=False)
        return {"job": job["id"], "kind": job["kind"], "status": "dead_missing_input", "error": str(e)}
    except Exception as e:
        status = q.fail(job["id"], e, retryable=True)
        return {"job": job["id"], "kind": job["kind"], "status": f"failed_{status}", "error": str(e)}

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(BASE, "queue", "jobs.db"))
    ap.add_argument("--loop", action="store_true"); ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=float, default=5)
    ap.add_argument("--max-jobs", type=int, default=0, help="0=ilimitado (loop)")
    ap.add_argument("--health", action="store_true")
    a = ap.parse_args(); q = Queue(a.db)
    if a.health:
        print(json.dumps(q.health(), ensure_ascii=False)); sys.exit(0)
    done = 0
    while True:
        r = process_one(q)
        print(json.dumps(r, ensure_ascii=False) if r else "idle", flush=True)
        if r: done += 1
        if not a.loop: break
        if a.max_jobs and done >= a.max_jobs: break
        if not r: time.sleep(a.interval)

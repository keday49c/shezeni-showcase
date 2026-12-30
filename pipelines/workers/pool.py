"""Real worker pool: adaptive multi-PROCESS supervisor over the SQLite queue.

Each worker is a separate OS process (multiprocessing spawn, Windows-safe)
claiming jobs atomically from common.queue and routing via render_queue_worker.
The supervisor scales between min/max by queue depth (scale-up in steps,
scale-down only after an idle grace), respawns crashed workers, and writes an
atomic status JSON (pids, peak workers, scaling events, per-worker job counts)
so 'workers reais' is provable, not a logical label.

Run (service):  python -m workers.pool --loop --db queue/jobs.db --status ../data/pool-status.json
Run (batch):    python -m workers.pool --until-empty --max-workers 8 --db ... 
"""
import argparse, json, math, multiprocessing as mp, os, random, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from common.queue import Queue

BASE = os.path.join(os.path.dirname(__file__), "..")


def default_max_workers(cpu=None):
    """Teto medido na VM (36 vCPU, 880 GB RAM, carga ~0 ociosa):
    32 workers reais, reservando ~4 vCPU p/ app/Caddy/ffmpeg threads.
    62 processos saturariam CPU/SQLite sem ganho (jobs sao CPU-bound);
    OPERACAO_POOL_MAX_WORKERS sobrescreve sem mudar codigo."""
    env = os.environ.get("OPERACAO_POOL_MAX_WORKERS", "").strip()
    if env.isdigit() and int(env) >= 1:
        return int(env)
    cpu = cpu or os.cpu_count() or 2
    return max(2, min(32, cpu - 4 if cpu > 8 else cpu))


class _CpuSampler:
    """% CPU ocupada entre amostras (Windows GetSystemTimes / loadavg)."""

    def __init__(self):
        self._prev = self._times()

    @staticmethod
    def _times():
        try:
            import ctypes
            class FT(ctypes.Structure):
                _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]
            idle, kernel, user = FT(), FT(), FT()
            if ctypes.windll.kernel32.GetSystemTimes(
                    ctypes.byref(idle), ctypes.byref(kernel),
                    ctypes.byref(user)):
                conv = lambda f: (f.hi << 32) | f.lo
                return conv(idle), conv(kernel) + conv(user)
        except Exception:
            pass
        return None

    def busy_pct(self):
        cur = self._times()
        if cur is None or self._prev is None:
            try:
                return min(100.0, os.getloadavg()[0] / (os.cpu_count() or 1) * 100)
            except (AttributeError, OSError):
                return None
        d_idle, d_total = cur[0] - self._prev[0], cur[1] - self._prev[1]
        self._prev = cur
        if d_total <= 0:
            return None
        return max(0.0, min(100.0, (1 - d_idle / d_total) * 100))


def desired_workers(depth, running, min_w, max_w, cpu=None, load1=None):
    """Pure adaptive policy. Backlog drives scale; CPU saturation caps growth."""
    backlog = max(0, depth) + max(0, running)
    want = min(max_w, max(min_w, backlog))
    cpu = cpu or os.cpu_count() or 2
    if load1 is not None and cpu and load1 / cpu > 0.98:
        want = min(want, max(min_w, running + 1))
    return want


def _child_main(worker_id, db_path, out_root, stop_evt, stats_q):
    sys.path.insert(0, os.path.abspath(BASE))
    from common.queue import Queue as Q
    from workers.render_queue_worker import process_one
    q = Q(db_path)
    stats_q.put({"event": "started", "worker": worker_id, "pid": os.getpid()})
    while not stop_evt.is_set():
        try:
            r = process_one(q, out_root, worker_id=worker_id)
        except Exception as e:  # queue-level failure: brief pause, stay alive
            stats_q.put({"event": "error", "worker": worker_id, "pid": os.getpid(),
                         "error": str(e)[:200]})
            stop_evt.wait(1.0); continue
        if r is None:
            stop_evt.wait(0.35 + random.random() * 0.3)
        else:
            stats_q.put({"event": "job", "worker": worker_id, "pid": os.getpid(),
                         "job": r["job"], "kind": r["kind"], "status": r["status"]})
    stats_q.put({"event": "stopped", "worker": worker_id, "pid": os.getpid()})


class Pool:
    def __init__(self, db_path, out_root=None, min_workers=2, max_workers=None,
                 status_path=None, poll_s=0.5, idle_grace_s=20.0, scale_step=12):
        self.db_path, self.out_root = db_path, out_root
        self.min_w = max(1, min_workers)
        self.max_w = max(self.min_w, max_workers or default_max_workers())
        self.status_path, self.poll_s = status_path, poll_s
        self.idle_grace_s, self.scale_step = idle_grace_s, scale_step
        self.ctx = mp.get_context("spawn")
        self.workers = {}          # id -> {proc, stop, pid, jobs, started, retiring}
        self.next_id, self.peak, self.restarts = 0, 0, 0
        self.events, self.totals = [], {}
        self.started_at = time.time()
        self._idle_since = None
        self._cpu = _CpuSampler()
        self._last_status_write = 0.0
        self.cpu_busy_pct = None

    def _spawn(self, reason):
        self.next_id += 1
        wid = f"w{self.next_id}"
        stop = self.ctx.Event()
        proc = self.ctx.Process(target=_child_main,
                                args=(wid, self.db_path, self.out_root, stop, self.stats_q),
                                name=f"operacao-pool-{wid}", daemon=True)
        proc.start()
        self.workers[wid] = {"proc": proc, "stop": stop, "pid": proc.pid, "jobs": 0,
                             "started": time.time(), "retiring": False}
        self.peak = max(self.peak, len([w for w in self.workers.values() if w["proc"].is_alive()]))
        self.events.append({"ts": round(time.time() - self.started_at, 2), "event": "spawn",
                            "worker": wid, "pid": proc.pid, "reason": reason})
        return wid

    def _retire(self, wid, reason):
        w = self.workers[wid]
        w["retiring"] = True
        w["stop"].set()
        self.events.append({"ts": round(time.time() - self.started_at, 2), "event": "retire",
                            "worker": wid, "pid": w["pid"], "reason": reason})

    def _drain_stats(self):
        while True:
            try:
                m = self.stats_q.get_nowait()
            except Exception:
                return
            if m.get("event") == "job":
                self.totals[m["status"]] = self.totals.get(m["status"], 0) + 1
                if m["worker"] in self.workers:
                    self.workers[m["worker"]]["jobs"] += 1

    def status(self, queue_stats=None):
        alive = {k: v for k, v in self.workers.items() if v["proc"].is_alive()}
        return {"service": "operacao-24x7-pool", "supervisor_pid": os.getpid(),
                "uptime_s": round(time.time() - self.started_at, 1),
                "cpu_count": os.cpu_count(), "min_workers": self.min_w,
                "max_workers": self.max_w, "workers_alive": len(alive),
                "peak_workers": self.peak, "restarts": self.restarts,
                "workers": [{"id": k, "pid": v["pid"], "jobs_done": v["jobs"],
                             "retiring": v["retiring"],
                             "age_s": round(time.time() - v["started"], 1)}
                            for k, v in sorted(alive.items())],
                "job_totals_by_status": self.totals, "queue": queue_stats,
                "cpu_busy_pct": (round(self.cpu_busy_pct, 1)
                                 if self.cpu_busy_pct is not None else None),
                "scaling_events": self.events[-50:]}

    def _write_status(self, queue_stats):
        if not self.status_path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.status_path)), exist_ok=True)
        tmp = self.status_path + ".tmp"
        json.dump(self.status(queue_stats), open(tmp, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
        os.replace(tmp, self.status_path)

    def run(self, until_empty=False, duration_s=0, empty_grace_s=3.0):
        self.stats_q = self.ctx.Queue()
        q = Queue(self.db_path)
        for _ in range(self.min_w):
            self._spawn("initial_min")
        empty_since = None
        try:
            while True:
                self._drain_stats()
                # reap / respawn crashed workers (not retiring ones)
                for wid in list(self.workers):
                    w = self.workers[wid]
                    if not w["proc"].is_alive():
                        w["proc"].join(timeout=0)
                        del self.workers[wid]
                        if not w["retiring"]:
                            self.restarts += 1
                            self.events.append({"ts": round(time.time() - self.started_at, 2),
                                                "event": "crash_respawn", "worker": wid,
                                                "pid": w["pid"], "exitcode": w["proc"].exitcode})
                            self._spawn("crash_respawn")
                stats = q.stats()
                depth, running = stats.get("queued", 0), stats.get("running", 0)
                alive = [k for k, v in self.workers.items() if not v["retiring"]]
                self.cpu_busy_pct = self._cpu.busy_pct()
                load1 = None
                if self.cpu_busy_pct is not None:
                    load1 = self.cpu_busy_pct / 100 * (os.cpu_count() or 1)
                want = desired_workers(depth, running, self.min_w, self.max_w, load1=load1)
                if want > len(alive):
                    for _ in range(min(want - len(alive), self.scale_step)):
                        self._spawn(f"scale_up depth={depth} running={running}")
                    self._idle_since = None
                elif want < len(alive):
                    if self._idle_since is None:
                        self._idle_since = time.time()
                    elif time.time() - self._idle_since >= self.idle_grace_s:
                        excess = sorted(alive, key=lambda k: self.workers[k]["jobs"])
                        for wid in excess[:len(alive) - want]:
                            self._retire(wid, f"scale_down depth={depth}")
                        self._idle_since = None
                else:
                    self._idle_since = None
                if time.time() - self._last_status_write >= 2.0:
                    self._write_status(stats)
                    self._last_status_write = time.time()
                if until_empty and depth == 0 and running == 0:
                    if empty_since is None:
                        empty_since = time.time()
                    elif time.time() - empty_since >= empty_grace_s:
                        break
                else:
                    empty_since = None
                if duration_s and time.time() - self.started_at >= duration_s:
                    break
                time.sleep(self.poll_s)
        finally:
            for wid in list(self.workers):
                if not self.workers[wid]["retiring"]:
                    self._retire(wid, "shutdown")
            deadline = time.time() + 30
            for w in self.workers.values():
                w["proc"].join(timeout=max(0, deadline - time.time()))
                if w["proc"].is_alive():
                    w["proc"].terminate()
            self._drain_stats()
            self._write_status(q.stats())
        return self.status(q.stats())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(BASE, "queue", "jobs.db"))
    ap.add_argument("--out-root", default=None)
    ap.add_argument("--min-workers", type=int, default=2)
    ap.add_argument("--max-workers", type=int, default=0, help="0=auto por CPU")
    ap.add_argument("--status", default=None)
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--until-empty", action="store_true")
    ap.add_argument("--duration", type=float, default=0)
    ap.add_argument("--idle-grace", type=float, default=20.0)
    a = ap.parse_args()
    pool = Pool(a.db, a.out_root, a.min_workers, a.max_workers or None,
                a.status, idle_grace_s=a.idle_grace)
    print(json.dumps(pool.run(until_empty=a.until_empty, duration_s=a.duration),
                     ensure_ascii=False), flush=True)

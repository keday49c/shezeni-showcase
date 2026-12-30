"""SQLite job queue: idempotency, priority, atomic claim w/ lease, retry backoff,
dead-letter, stale-running recovery, audit. WAL + BEGIN IMMEDIATE claim = safe for
multiple worker processes on same host."""
import sqlite3, json, time, uuid, hashlib, os
KINDS={"video_cut","ocr","dubbing","compute"}
MAX_PAYLOAD_BYTES=1_000_000
class Queue:
    def __init__(self,db_path,lease_seconds=900):
        os.makedirs(os.path.dirname(os.path.abspath(db_path)),exist_ok=True)
        self.lease=lease_seconds
        self.db=sqlite3.connect(db_path,timeout=30); self.db.row_factory=sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL"); self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, kind TEXT, payload TEXT,
          status TEXT DEFAULT 'queued', priority INT DEFAULT 5, attempts INT DEFAULT 0,
          max_attempts INT DEFAULT 3, idempotency_key TEXT UNIQUE, result TEXT, error TEXT,
          available_at REAL DEFAULT 0, created_at REAL, updated_at REAL);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT,
          job_id TEXT, event TEXT, detail TEXT, ts REAL);""")
        cols={r[1] for r in self.db.execute("PRAGMA table_info(jobs)")}
        if "lease_until" not in cols: self.db.execute("ALTER TABLE jobs ADD COLUMN lease_until REAL DEFAULT 0")
        self.db.commit()
    def _audit(self,jid,event,detail=""):
        self.db.execute("INSERT INTO audit(job_id,event,detail,ts) VALUES(?,?,?,?)",(jid,event,str(detail)[:500],time.time()))
    def enqueue(self,kind,payload,priority=5,max_attempts=3,idempotency_key=None):
        if kind not in KINDS: raise ValueError(f"unknown kind {kind!r}; allowed {sorted(KINDS)}")
        if not isinstance(payload,dict): raise ValueError("payload must be object")
        if not (1<=int(priority)<=10): raise ValueError("priority 1..10")
        if not (1<=int(max_attempts)<=5): raise ValueError("max_attempts 1..5")
        blob=json.dumps(payload,sort_keys=True)
        if len(blob.encode())>MAX_PAYLOAD_BYTES: raise ValueError("payload too large (>1MB)")
        key=idempotency_key or hashlib.sha256((kind+blob).encode()).hexdigest()
        jid=uuid.uuid4().hex[:16]; now=time.time()
        cur=self.db.execute("""INSERT OR IGNORE INTO jobs(id,kind,payload,status,priority,attempts,
          max_attempts,idempotency_key,result,error,available_at,created_at,updated_at,lease_until)
          VALUES(?,?,?,'queued',?,0,?,?,NULL,NULL,0,?,?,0)""",(jid,kind,blob,priority,max_attempts,key,now,now))
        if cur.rowcount==0:
            row=self.db.execute("SELECT id FROM jobs WHERE idempotency_key=?",(key,)).fetchone()
            self.db.commit(); return row["id"],False
        self._audit(jid,"enqueued",kind); self.db.commit(); return jid,True
    def recover_stale(self):
        """Running jobs whose lease expired (worker died) -> queued or dead."""
        now=time.time(); n=0
        rows=self.db.execute("SELECT id,attempts,max_attempts FROM jobs WHERE status='running' AND lease_until>0 AND lease_until<?",(now,)).fetchall()
        for r in rows:
            if r["attempts"]<r["max_attempts"]:
                self.db.execute("UPDATE jobs SET status='queued',available_at=?,lease_until=0,error='lease expired; recovered',updated_at=? WHERE id=?",(now,now,r["id"]))
                self._audit(r["id"],"stale_recovered")
            else:
                self.db.execute("UPDATE jobs SET status='dead',lease_until=0,error='lease expired; attempts exhausted',updated_at=? WHERE id=?",(now,r["id"]))
                self._audit(r["id"],"dead_letter","lease expired")
            n+=1
        self.db.commit(); return n
    def claim(self,kinds=None):
        self.recover_stale()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            q="SELECT * FROM jobs WHERE status='queued' AND available_at<=?"; args=[time.time()]
            if kinds: q+=f" AND kind IN ({','.join('?'*len(kinds))})"; args+=list(kinds)
            row=self.db.execute(q+" ORDER BY priority ASC, created_at ASC LIMIT 1",args).fetchone()
            if not row: self.db.commit(); return None
            now=time.time()
            self.db.execute("UPDATE jobs SET status='running',attempts=attempts+1,lease_until=?,updated_at=? WHERE id=? AND status='queued'",(now+self.lease,now,row["id"]))
            self._audit(row["id"],"claimed"); self.db.commit()
            return dict(row,attempts=row["attempts"]+1,payload=json.loads(row["payload"]))
        except Exception:
            self.db.rollback(); raise
    def heartbeat(self,jid):
        self.db.execute("UPDATE jobs SET lease_until=?,updated_at=? WHERE id=? AND status='running'",(time.time()+self.lease,time.time(),jid)); self.db.commit()
    def complete(self,jid,result):
        cur=self.db.execute("UPDATE jobs SET status='done',result=?,error=NULL,lease_until=0,updated_at=? WHERE id=? AND status='running'",(json.dumps(result),time.time(),jid))
        if cur.rowcount: self._audit(jid,"done")
        self.db.commit(); return bool(cur.rowcount)
    def fail(self,jid,error,retryable=True,backoff_seconds=None):
        row=self.db.execute("SELECT attempts,max_attempts FROM jobs WHERE id=?",(jid,)).fetchone()
        if not row: raise KeyError(jid)
        if retryable and row["attempts"]<row["max_attempts"]:
            backoff=backoff_seconds if backoff_seconds is not None else min(2**row["attempts"],300)
            self.db.execute("UPDATE jobs SET status='queued',error=?,available_at=?,lease_until=0,updated_at=? WHERE id=?",(str(error)[:500],time.time()+backoff,time.time(),jid))
            self._audit(jid,"retry_scheduled",error); status="queued"
        else:
            self.db.execute("UPDATE jobs SET status='dead',error=?,lease_until=0,updated_at=? WHERE id=?",(str(error)[:500],time.time(),jid))
            self._audit(jid,"dead_letter",error); status="dead"
        self.db.commit(); return status
    def cancel(self,jid):
        cur=self.db.execute("UPDATE jobs SET status='cancelled',updated_at=? WHERE id=? AND status='queued'",(time.time(),jid))
        if cur.rowcount: self._audit(jid,"cancelled")
        self.db.commit(); return bool(cur.rowcount)
    def stats(self): return {r["status"]:r["c"] for r in self.db.execute("SELECT status,COUNT(*) c FROM jobs GROUP BY status")}
    def health(self):
        s=self.stats(); now=time.time()
        oldest=self.db.execute("SELECT MIN(created_at) m FROM jobs WHERE status='queued' AND available_at<=?",(now,)).fetchone()["m"]
        return {"stats":s,"ready_oldest_age_s":round(now-oldest,1) if oldest else None,
                "dead":s.get("dead",0),"running":s.get("running",0)}
    def audit(self,jid=None,limit=100):
        q="SELECT * FROM audit"; args=[]
        if jid: q+=" WHERE job_id=?"; args=[jid]
        return [dict(r) for r in self.db.execute(q+" ORDER BY id DESC LIMIT ?",(args+[int(limit)]))]
    def close(self):
        try: self.db.close()
        except Exception: pass
    def get(self,jid):
        r=self.db.execute("SELECT * FROM jobs WHERE id=?",(jid,)).fetchone()
        return dict(r) if r else None

"""End-to-end synthetic demo through the queue (media jobs only).

Generates synthetic samples with FFmpeg/Pillow, enqueues a video_cut job
(9:16 cut with burned captions) and an OCR job, then processes the queue.
No real client, person, or revenue data. Run from the repo root:

    python3 pipelines/run_demo.py
"""
import os, sys, json, subprocess

BASE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, BASE)
from common.queue import Queue
from workers.render_queue_worker import process_one

subprocess.run([sys.executable, os.path.join(BASE, "samples", "make_samples.py")], check=True)
S = os.path.join(BASE, "samples")
os.makedirs(os.path.join(BASE, "queue"), exist_ok=True)
db = os.path.join(BASE, "queue", "demo.db")
if os.path.exists(db):
    os.remove(db)
q = Queue(db)
jobs = [
    ("video_cut", {"input_path": f"{S}/synthetic_video.mp4",
                   "srt_path": f"{S}/synthetic_captions.srt",
                   "burn_captions": True, "rights_attestation": "synthetic_generated",
                   "attested_by": "demo", "source_description": "ffmpeg testsrc synthetic",
                   "cuts": [{"start": 0, "duration": 3, "name": "corte_sintetico"}]}),
    ("ocr", {"input_path": f"{S}/synthetic_ocr.png",
             "rights_attestation": "synthetic_generated",
             "attested_by": "demo", "source_description": "Pillow synthetic"}),
]
for kind, payload in jobs:
    print("enqueue", kind, q.enqueue(kind, payload))
while True:
    r = process_one(q)
    if not r:
        break
    print(json.dumps(r, ensure_ascii=False))
print("stats", q.stats())

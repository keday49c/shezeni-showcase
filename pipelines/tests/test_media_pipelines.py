"""Media-pipeline tests, extracted from the original Shezeni test suite
(test_pipelines.py + test_hardening.py): only the media/queue cases are kept
in this showcase. All fixtures are synthetic (FFmpeg testsrc + Pillow)."""
import os, sys, tempfile, unittest, stat, time
BASE = os.path.join(os.path.dirname(__file__), ".."); sys.path.insert(0, BASE)
from common.queue import Queue
from common.policy import PolicyError, require_rights
from workers import video_worker, ocr_worker
from workers.render_queue_worker import process_one

S = os.path.join(BASE, "samples")
RIGHTS = {"rights_attestation": "synthetic_generated", "attested_by": "test",
          "source_description": "synthetic"}


class TestPolicyAndQueue(unittest.TestCase):
    def test_video_requires_rights(self):
        with self.assertRaises(PolicyError):
            require_rights({"rights_attestation": "third_party_unknown"})

    def test_idempotency_priority_deadletter(self):
        with tempfile.TemporaryDirectory() as d:
            q = Queue(os.path.join(d, "j.db"))
            a, created = q.enqueue("ocr", {"x": 1}); b, created2 = q.enqueue("ocr", {"x": 1})
            self.assertTrue(created); self.assertFalse(created2); self.assertEqual(a, b)
            job = q.claim(); q.fail(job["id"], "policy", retryable=False)
            self.assertEqual(q.get(a)["status"], "dead")

    def test_validation_priority_cancel_health(self):
        with tempfile.TemporaryDirectory() as d:
            q = Queue(os.path.join(d, "j.db"))
            with self.assertRaises(ValueError): q.enqueue("unknown_kind", {})
            with self.assertRaises(ValueError): q.enqueue("ocr", {}, priority=99)
            lo, _ = q.enqueue("ocr", {"n": "lo"}, priority=9)
            hi, _ = q.enqueue("ocr", {"n": "hi"}, priority=1)
            self.assertEqual(q.claim()["id"], hi)
            self.assertTrue(q.cancel(lo)); self.assertFalse(q.cancel(hi))
            self.assertEqual(q.health()["stats"], {"running": 1, "cancelled": 1})

    def test_stale_lease_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            q = Queue(os.path.join(d, "j.db"), lease_seconds=0.01)
            jid, _ = q.enqueue("ocr", {"n": 1})
            q.claim(); time.sleep(0.05)
            self.assertEqual(q.recover_stale(), 1)
            self.assertEqual(q.get(jid)["status"], "queued")
            self.assertTrue(any(a["event"] == "stale_recovered" for a in q.audit(jid)))


class TestWorkersSynthetic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, S)
        import make_samples; make_samples.main()
        cls.tmp = tempfile.mkdtemp()

    def test_video_cut_and_vtt(self):
        r = video_worker.run({"input_path": f"{S}/synthetic_video.mp4",
            "srt_path": f"{S}/synthetic_captions.srt", "burn_captions": True,
            **RIGHTS, "cuts": [{"start": 0, "duration": 3, "name": "corte1"}]}, self.tmp)
        self.assertGreater(r["outputs"][0]["bytes"], 10000); self.assertEqual(r["cues"], 2)
        self.assertTrue(open(r["captions_vtt"]).read().startswith("WEBVTT"))

    def test_video_caption_shift_probe_manifest(self):
        r = video_worker.run({"input_path": f"{S}/synthetic_video.mp4",
            "srt_path": f"{S}/synthetic_captions.srt", "burn_captions": True, **RIGHTS,
            "cuts": [{"start": 3, "duration": 3, "name": "segundo"}]}, self.tmp)
        o = r["outputs"][0]
        self.assertEqual((o["probe"]["width"], o["probe"]["height"]), (720, 1280))
        self.assertEqual(o["cues_in_cut"], 1)
        vtt = open(o["captions_vtt"]).read()
        self.assertIn("00:00:00.000 --> 00:00:03.000", vtt)
        self.assertEqual(len(o["sha256"]), 64); self.assertTrue(os.path.isfile(r["manifest"]))
        self.assertTrue(o["poster"] and os.path.getsize(o["poster"]) > 0)

    def test_video_rejects_bad_cuts_and_remote(self):
        base = {"input_path": f"{S}/synthetic_video.mp4", **RIGHTS}
        with self.assertRaises(PolicyError):
            video_worker.run({**base, "cuts": [{"start": 0, "duration": 9999, "name": "x"}]}, self.tmp)
        with self.assertRaises(PolicyError):
            video_worker.run({**base, "cuts": [{"start": 0, "duration": 1, "name": "a"},
                                               {"start": 1, "duration": 1, "name": "a"}]}, self.tmp)
        with self.assertRaises(PolicyError):
            video_worker.run({**base, "input_path": "https://example.invalid/v.mp4"}, self.tmp)

    def test_ocr_honest_when_engine_missing(self):
        r = ocr_worker.run({"input_path": f"{S}/synthetic_ocr.png", **RIGHTS}, self.tmp)
        self.assertIn(r["status"], ("done", "engine_unavailable"))
        if r["status"] == "engine_unavailable":
            self.assertNotIn("preview", r)

    def test_ocr_validation_and_fake_engine_confidence(self):
        bad = os.path.join(self.tmp, "fake.png"); open(bad, "w").write("not an image")
        with self.assertRaises(PolicyError):
            ocr_worker.run({"input_path": bad, **RIGHTS}, self.tmp)
        with self.assertRaises(PolicyError):
            ocr_worker.run({"input_path": f"{S}/synthetic_ocr.png", "lang": "por;rm", **RIGHTS}, self.tmp)
        fake = os.path.join(self.tmp, "fake_tesseract")
        open(fake, "w").write("#!/bin/sh\nif echo \"$@\" | grep -q tsv; then "
            "printf 'level\\tpage_num\\tblock_num\\tpar_num\\tline_num\\tword_num\\tleft\\ttop\\twidth\\theight\\tconf\\ttext\\n"
            "5\\t1\\t1\\t1\\t1\\t1\\t0\\t0\\t10\\t10\\t92\\tSINTETICO\\n'; "
            "else echo 'DOCUMENTO SINTETICO OCR'; fi\n")
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
        r = ocr_worker.run({"input_path": f"{S}/synthetic_ocr.png", **RIGHTS}, self.tmp, engine=fake)
        self.assertEqual(r["status"], "done"); self.assertEqual(r["mean_confidence"], 92.0)
        self.assertFalse(r["low_confidence"])

    def test_ocr_unavailable_defers_not_done(self):
        if ocr_worker.shutil.which("tesseract"):
            self.skipTest("tesseract present on this host")
        q = Queue(os.path.join(self.tmp, "q2.db"))
        jid, _ = q.enqueue("ocr", {"input_path": f"{S}/synthetic_ocr.png", **RIGHTS})
        r = process_one(q, self.tmp)
        self.assertTrue(r["status"].startswith("deferred_"))
        self.assertEqual(q.get(jid)["status"], "queued")


if __name__ == "__main__":
    unittest.main()

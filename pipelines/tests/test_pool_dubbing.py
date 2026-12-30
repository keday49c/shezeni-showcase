import json, os, subprocess, sys, tempfile, unittest
from unittest import mock
BASE = os.path.join(os.path.dirname(__file__), ".."); sys.path.insert(0, BASE)
from common.queue import Queue
from workers import dubbing_worker
from workers.dubbing_worker import NeedsInputError
from workers.pool import Pool, desired_workers, default_max_workers
from workers.render_queue_worker import process_one

RIGHTS = {"rights_attestation": "synthetic_generated", "attested_by": "test",
          "source_description": "ffmpeg synthetic sample"}


def _make_sample(d):
    sys.path.insert(0, os.path.join(BASE, "samples"))
    import make_dubbing_sample
    make_dubbing_sample.main(d)
    return d


class TestAdaptivePolicy(unittest.TestCase):
    def test_scales_with_backlog_and_caps(self):
        self.assertEqual(desired_workers(0, 0, 2, 16), 2)
        self.assertEqual(desired_workers(5, 2, 2, 16), 7)
        self.assertEqual(desired_workers(500, 0, 2, 16), 16)
        self.assertEqual(default_max_workers(36), 32)  # VM 36 vCPU - reserva
        self.assertGreaterEqual(default_max_workers(2), 2)

    def test_cpu_saturation_caps_growth(self):
        self.assertLessEqual(desired_workers(100, 3, 2, 16, cpu=4, load1=4.5), 4)


class TestPoolRealProcesses(unittest.TestCase):
    def test_load_across_distinct_processes(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            db = os.path.join(d, "q.db"); q = Queue(db)
            ids = [q.enqueue("compute", {"iterations": 150_000, "label": f"t{i}"},
                             idempotency_key=f"pool-test-{i}")[0] for i in range(12)]
            status = Pool(db, min_workers=1, max_workers=4).run(until_empty=True, empty_grace_s=1.5)
            q2 = Queue(db); rows = [q2.get(i) for i in ids]
            self.assertTrue(all(r["status"] == "done" for r in rows), rows)
            pids = {json.loads(r["result"])["_worker"]["pid"] for r in rows}
            self.assertGreaterEqual(len(pids), 3, f"pids={pids}")
            self.assertNotIn(os.getpid(), pids)
            self.assertGreaterEqual(status["peak_workers"], 3)
            self.assertTrue(any(e["event"] == "spawn" and "scale_up" in e["reason"]
                                for e in status["scaling_events"]))


class TestDubbing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(); cls.s = _make_sample(cls.tmp)

    def _payload(self, **kw):
        return {"input_path": f"{self.s}/dubbing_sample.mp4",
                "srt_path": f"{self.s}/dubbing_sample_pt.srt",
                "translated_srt_path": f"{self.s}/dubbing_sample_en.srt",
                "source_lang": "pt", "target_lang": "en", **RIGHTS, **kw}

    def test_needs_translated_text_no_fake_mt(self):
        p = self._payload(); del p["translated_srt_path"]
        with mock.patch.object(dubbing_worker, "_argos_translate", return_value=None):
            with self.assertRaises(NeedsInputError):
                dubbing_worker.run(p, tempfile.mkdtemp())

    def test_captions_only_honest(self):
        r = dubbing_worker.run(self._payload(captions_only=True), tempfile.mkdtemp())
        self.assertEqual(r["status"], "captions_only")
        self.assertTrue(os.path.isfile(r["captions_srt"]))
        self.assertNotIn("dubbed_video", r)

    def test_engine_unavailable_never_fake_done(self):
        with mock.patch.object(dubbing_worker, "discover_tts", return_value=[]):
            r = dubbing_worker.run(self._payload(), tempfile.mkdtemp())
        self.assertEqual(r["status"], "engine_unavailable")
        self.assertTrue(os.path.isfile(r["captions_vtt"]))

    def test_full_mux_with_tts_double(self):
        # Unit double ONLY for TTS rendering (sine wav); timing/mix/mux real ffmpeg.
        def fake_synth(engine, text, lang, out_wav, voice=None, rate=2):
            subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=2", "-ar", "22050", out_wav],
                           check=True, capture_output=True)
            return {"engine": "test-double"}
        out = tempfile.mkdtemp()
        with mock.patch.object(dubbing_worker, "discover_tts", return_value=["espeak-ng"]), \
             mock.patch.object(dubbing_worker, "synthesize", side_effect=fake_synth):
            r = dubbing_worker.run(self._payload(burn_captions=True), out)
        self.assertEqual(r["status"], "done")
        self.assertEqual(r["dubbed_video_probe"]["width"], 720)
        self.assertEqual(r["dubbed_video_probe"]["height"], 1280)
        self.assertTrue(r["dubbed_video_probe"]["has_audio"])
        self.assertEqual(len(r["segment_reports"]), 2)
        self.assertTrue(os.path.isfile(r["manifest"]))

    def test_queue_dead_needs_input_and_captions_done(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            q = Queue(os.path.join(d, "q.db"))
            p = self._payload(); del p["translated_srt_path"]
            q.enqueue("dubbing", p, idempotency_key="dub-needs")
            q.enqueue("dubbing", self._payload(captions_only=True), idempotency_key="dub-cap")
            with mock.patch.object(dubbing_worker, "_argos_translate", return_value=None):
                results = [process_one(q, d), process_one(q, d)]
            self.assertEqual(sorted(x["status"] for x in results),
                             ["dead_needs_input", "done"])


if __name__ == "__main__":
    unittest.main()

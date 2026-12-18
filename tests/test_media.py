import functools
import fcntl
import http.server
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import media


class QuietHTTP(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class MediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.job = self.base / "job"
        self.job.mkdir()
        self.dest = self.base / "卡塔尔 正赛.mp4"

    def make_sample(self, audio="aac"):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("试验需要本机 ffmpeg 和 ffprobe")
        part = self.job / "part-000001.ts"
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
               "color=c=red:s=128x72:r=25", "-f", "lavfi", "-i",
               "sine=frequency=440:sample_rate=48000", "-t", "1.5", "-c:v",
               "mpeg2video", "-c:a", audio, "-f", "mpegts", str(part)]
        subprocess.run(cmd, check=True)
        return part

    def test_connection_retry_and_resume_append(self):
        (self.job / "part-000002.ts").write_bytes(b"old")
        attempts = []
        def mock_read(url, part, deadline, stopping, note, remaining):
            attempts.append(part.name)
            part.write_bytes(b"new")
            return True
        with patch.object(media, "_record_once", mock_read), patch.object(media, "RETRY_DELAY", 0):
            missing = media.capture("http://test.invalid/a.m3u8", self.job,
                                    lambda: time.time() + 5, lambda: len(attempts) == 2,
                                    lambda s: None)
        self.assertTrue(missing)
        self.assertEqual(attempts, ["part-000003.ts", "part-000004.ts"])
        self.assertEqual((self.job / "part-000002.ts").read_bytes(), b"old")

    def test_capture_url_validation(self):
        for bad in ("http://test/stream\noutput=secret", "file:///private"):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                media.capture(bad, self.job, time.time, lambda: True, lambda s: None)

    def test_sample_reconnect_deducts_media_duration_and_bounds_failed_connection(self):
        durations = []
        def short_attempt(url, part, deadline, stopping, note, remaining):
            durations.append(remaining)
            part.write_bytes(b"ts")
            return len(durations) == 1
        with patch.object(media, "_record_once", short_attempt), patch.object(media, "RETRY_DELAY", 0), \
                patch.object(media, "_probe", side_effect=[(2.1,), (3.1,)]):
            missing = media.capture_sample("http://example/live", self.job, 5, lambda: False, lambda s: None)
        self.assertTrue(missing)
        self.assertAlmostEqual(durations[0], 5)
        self.assertAlmostEqual(durations[1], 2.9)
        notes = []
        began = time.monotonic()
        with patch.object(media, "_record_once", return_value=True), patch.object(media, "POLL", 0.02), \
                patch.object(media, "SAMPLE_TIMEOUT_MARGIN", 0.05):
            self.assertTrue(media.capture_sample("http://example/live", self.base / "absent", 0.1,
                                                 lambda: False, notes.append))
        self.assertLess(time.monotonic() - began, 1)
        self.assertTrue(any("已超时" in note for note in notes))

    def test_sample_discards_unprobeable_fragment_and_retries(self):
        calls = []
        def flaky(url, part, deadline, stopping, note, remaining):
            calls.append(part.name)
            part.write_bytes(b"corrupt" if len(calls) == 1 else b"valid")
            return len(calls) == 1
        notes = []
        with patch.object(media, "_record_once", flaky), patch.object(media, "RETRY_DELAY", 0), \
                patch.object(media, "_probe", side_effect=[RuntimeError("无法读取音视频数据"), (5.0,)]):
            missing = media.capture_sample("http://example/live", self.job, 5, lambda: False, notes.append)
        self.assertTrue(missing)
        self.assertEqual(calls, ["part-000001.ts", "part-000002.ts"])
        self.assertFalse((self.job / "part-000001.ts").exists())
        self.assertTrue((self.job / "part-000002.ts").exists())
        self.assertTrue(any("已丢弃并重试" in line for line in notes), notes)

    def test_recorded_seconds_reports_only_valid_nonempty_parts(self):
        self.assertEqual(media.recorded_seconds(self.base / "missing"), 0)
        (self.job / "part-000002.ts").touch()
        self.assertEqual(media.recorded_seconds(self.job), 0)
        first = self.make_sample()
        before = media.recorded_seconds(self.job)
        self.assertAlmostEqual(before, 1.5, delta=0.15)
        shutil.copyfile(first, self.job / "part-000003.ts")
        self.assertAlmostEqual(media.recorded_seconds(self.job), 2 * before)
        invalid = self.job / "part-000004.ts"
        invalid.write_bytes(b"broken")
        with self.assertRaises(RuntimeError):
            media.recorded_seconds(self.job)
        self.assertTrue(invalid.is_file())

    def test_hls_loss_detection_at_normal_deadline(self):
        fake = self.base / "streamlink"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import os, signal, sys, time\n"
            "def close(*args):\n"
            "    os.write(2, b'Failed to fetch segment 99: canceled LOCAL_SECRET')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGINT, close)\n"
            "assert 'LOCAL_SECRET' not in str(sys.argv)\n"
            "os.write(1, b'ts-data')\n"
            "os.write(2, os.environ['DIAG'].encode())\n"
            "open(os.environ['READY'], 'w').close()\n"
            "time.sleep(0.17)\n"
            "os.write(1, b'-complete')\n"
            "time.sleep(10)\n")
        fake.chmod(0o700)
        cases = [
            ("[stream.hls][warning] unrecognized language", 30, False, ""),
            ("[stream.hls][error] Failed to fetch segment 8: http://example/LOCAL_SECRET",
             30, True, "分片下载失败"),
            ("[stream.hls][warning] Sequence gap of 2 segments", 30, True, "播单跳过"),
            ("[stream.hls][warning] Encountered a stream discontinuity", 30, False, "时间线切换"),
            ("", 0.05, True, "没有媒体数据"),
        ]
        for i, (diag, silence, expected, explanation) in enumerate(cases):
            ready = self.base / f"ready-{i}"
            environment = {"PATH": str(self.base), "DIAG": diag, "READY": str(ready)}
            with self.subTest(i=i), patch.dict(os.environ, environment), \
                    patch.object(media, "POLL", 0.02), patch.object(media, "TAIL_SILENCE", silence), \
                    patch.object(media, "STOP_QUIET", 0.5):
                logs = []
                deadline = time.time() + 7
                def end():
                    return ready.stat().st_mtime + 0.08 if ready.exists() else deadline
                missing = media.capture("http://example/LOCAL_SECRET", self.job / str(i),
                                        end, lambda: False, logs.append)
                self.assertTrue(ready.exists())
                self.assertEqual(missing, expected)
                self.assertNotIn("LOCAL_SECRET", str(logs))
                self.assertIn(explanation, str(logs))
                self.assertEqual((self.job / str(i) / "part-000001.ts").read_bytes(), b"ts-data-complete")

    def test_no_overwrite(self):
        self.dest.write_bytes(b"owned by someone else")
        with self.assertRaises(FileExistsError):
            media.remux(self.job, self.dest, lambda s: None)
        self.assertEqual(self.dest.read_bytes(), b"owned by someone else")
        new = self.job / "new"
        new.write_bytes(b"new")
        with self.assertRaises(FileExistsError):
            media._publish(new, self.dest)
        self.assertEqual(new.read_bytes(), b"new")
        self.assertEqual(self.dest.read_bytes(), b"owned by someone else")

    def test_join_verify_publish_and_resume_cleanup(self):
        part1 = self.make_sample()
        part2 = self.job / "part-000002.ts"
        shutil.copyfile(part1, part2)
        with patch.object(media, "_finish", side_effect=RuntimeError("power lost")):
            with self.assertRaisesRegex(RuntimeError, "power lost"):
                media.remux(self.job, self.dest, lambda s: None)
        self.assertTrue(part1.exists() and part2.exists())
        self.assertFalse(self.dest.exists())
        # Crash after publish and deletion of the first input.
        media._publish(self.job / "remux.tmp.mp4", self.dest)
        part1.unlink()
        media.remux(self.job, self.dest, lambda s: None)
        media.remux(self.job, self.dest, lambda s: None)
        self.assertFalse(part2.exists())
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o644)
        duration, video, audio, formats = media._probe(self.dest)
        self.assertIn("mp4", formats)
        self.assertEqual((video[0], audio[0][0]), ("mpeg2video", "aac"))
        self.assertAlmostEqual(duration, 3, delta=0.3)

    def test_layer_ii_audio_only_is_converted(self):
        part = self.make_sample("mp2")
        shutil.copyfile(part, self.job / "part-000002.ts")
        before = media._probe(part)
        media.remux(self.job, self.dest, lambda s: None)
        after = media._probe(self.dest)
        self.assertEqual(before[1], after[1])
        self.assertEqual(before[2][0][0], "mp2")
        self.assertEqual(after[2][0][0], "aac")
        self.assertFalse(part.exists())

    def test_orphan_remuxer_keeps_lock_after_supervisor_dies(self):
        self.make_sample()
        fake = self.base / "ffmpeg"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import os, time\n"
            "from pathlib import Path\n"
            "Path(os.environ['STARTED']).touch()\n"
            "deadline = time.monotonic() + 8\n"
            "while not Path(os.environ['RELEASE']).exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n")
        fake.chmod(0o700)
        started = self.base / "started"
        release = self.base / "release"
        env = dict(os.environ, PATH=str(self.base) + os.pathsep + os.environ["PATH"],
                   STARTED=str(started), RELEASE=str(release))
        script = ("from pathlib import Path\nimport media,sys\n"
                  "media.remux(Path(sys.argv[1]), Path(sys.argv[2]), lambda s:None)\n")
        process = subprocess.Popen([sys.executable, "-B", "-c", script, str(self.job), str(self.dest)],
                                   env=env, cwd=Path(media.__file__).parent)
        try:
            limit = time.monotonic() + 4
            while not started.exists() and time.monotonic() < limit:
                time.sleep(0.05)
            self.assertTrue(started.exists())
            process.kill()
            process.wait(timeout=4)
            with (self.job / ".remux.lock").open("rb") as f:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                release.touch()
                fcntl.flock(f, fcntl.LOCK_EX)
        finally:
            release.touch(exist_ok=True)
            if process.poll() is None:
                process.kill()
            process.wait()

    def test_failed_verification_retains_source(self):
        part = self.make_sample()
        original = media._probe
        def shorter(path):
            seconds, video, audio, formats = original(path)
            return (seconds + 10 if path.suffix == ".mp4" else seconds), video, audio, formats
        with patch.object(media, "_probe", shorter), self.assertRaisesRegex(RuntimeError, "未通过"):
            media.remux(self.job, self.dest, lambda s: None)
        self.assertFalse(self.dest.exists())
        self.assertTrue(part.exists())
        self.assertFalse((self.job / "published.json").exists())

    def test_changed_final_file_blocks_cleanup(self):
        part = self.make_sample()
        with patch.object(media, "_finish", side_effect=RuntimeError("power lost")):
            with self.assertRaises(RuntimeError):
                media.remux(self.job, self.dest, lambda s: None)
        self.dest.write_bytes(b"unrelated output")
        with self.assertRaises(FileExistsError):
            media.remux(self.job, self.dest, lambda s: None)
        self.assertTrue(part.exists())
        self.assertEqual(self.dest.read_bytes(), b"unrelated output")

    def test_actual_streamlink_reads_private_config_and_downloads_hls(self):
        if not shutil.which("streamlink"):
            self.skipTest("试验需要本机 Streamlink")
        segment = self.make_sample()
        (self.job / "index.m3u8").write_text(
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n"
            "#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:1.5,\npart-000001.ts\n#EXT-X-ENDLIST\n")
        handler = functools.partial(QuietHTTP, directory=str(self.job))
        try:
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        except PermissionError:
            self.skipTest("环境限制了回环监听")
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        source = f"http://127.0.0.1:{server.server_port}/index.m3u8?token=LOCAL_TEST&fmt=ts"
        output = self.job / "download.ts"
        deadline = time.time() + 20
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
            self.assertTrue(media._record_once(source, output, lambda: deadline, lambda: False))
        self.assertEqual(segment.read_bytes(), output.read_bytes())

    def test_actual_streamlink_bounds_output_by_media_time(self):
        if not all(shutil.which(name) for name in ("streamlink", "ffmpeg", "ffprobe")):
            self.skipTest("试验需要 Streamlink、FFmpeg 和 ffprobe")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "color=s=128x72:r=25", "-f", "lavfi", "-i", "sine=r=48000",
                        "-t", "5", "-c:v", "mpeg2video", "-g", "25", "-bf", "0",
                        "-sc_threshold", "1000000000", "-c:a", "aac", "-hls_time", "1",
                        "-hls_list_size", "0", "-f", "hls", str(self.base / "sample.m3u8")], check=True)
        handler = functools.partial(QuietHTTP, directory=str(self.base))
        try:
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        except PermissionError:
            self.skipTest("环境限制了回环监听")
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/sample.m3u8"
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}), \
                patch.object(media, "SAMPLE_TIMEOUT_MARGIN", 4):
            self.assertFalse(media.capture_sample(url, self.job, 2, lambda: False, lambda s: None))
        self.assertAlmostEqual(media.recorded_seconds(self.job), 2, delta=0.15)

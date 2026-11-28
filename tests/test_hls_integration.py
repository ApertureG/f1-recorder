"""Opt in with F1_HLS_INTEGRATION=1. Only the loopback interface is used."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import media


def playlist(first):
    # Keep the playlist live; the recorder must discover the failure or stop on its timer.
    segments = "".join(f"#EXTINF:1.0,\nseg{i:02d}.ts\n" for i in (first, first + 1))
    return (f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n"
            f"#EXT-X-MEDIA-SEQUENCE:{first}\n{segments}").encode()


@unittest.skipUnless(os.environ.get("F1_HLS_INTEGRATION") == "1", "set F1_HLS_INTEGRATION=1")
class HLSIntegrationTests(unittest.TestCase):
    def test_outage_new_part_remux_failure_and_recovery(self):
        for command in ("streamlink", "ffmpeg", "ffprobe"):
            self.assertIsNotNone(shutil.which(command), f"{command} is required on PATH")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job = root / "job"
            destination = root / "session.mp4"
            subprocess.run([
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10",
                "-f", "lavfi", "-i", "sine=frequency=480:sample_rate=48000",
                "-t", "4", "-c:v", "libx264", "-g", "10", "-sc_threshold", "0",
                "-c:a", "aac", "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
                "-hls_segment_filename", str(root / "seg%02d.ts"), str(root / "fixture.m3u8"),
            ], check=True, timeout=20)

            blackout = threading.Event()
            rejected = threading.Event()
            recovered = threading.Event()
            cutoff = [time.time() + 25]

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    path = urlsplit(self.path).path
                    second = (job / "part-000002.ts").exists()
                    if blackout.is_set() and not second:
                        rejected.set()
                        self.send_error(503)
                        return
                    if path == "/live.m3u8":
                        body = playlist(2 if second else 0)
                        mime = "application/vnd.apple.mpegurl"
                    elif path in ("/seg00.ts", "/seg01.ts", "/seg02.ts", "/seg03.ts"):
                        body = (root / path[1:]).read_bytes()
                        mime = "video/mp2t"
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    if path == "/seg01.ts":
                        blackout.set()
                    if path == "/seg03.ts" and not recovered.is_set():
                        cutoff[0] = time.time() + 1
                        recovered.set()

            notes = []
            with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{server.server_port}/live.m3u8?fmt=ts&accountinfo=~~dummy"
                    with patch.multiple(media, POLL=0.1, IDLE_TIMEOUT=4, RETRY_DELAY=0.2), \
                         patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
                        interrupted = media.capture(url, job, lambda: cutoff[0], lambda: False, notes.append)
                finally:
                    server.shutdown()
                    thread.join(timeout=3)
            self.assertTrue(blackout.is_set() and rejected.is_set() and recovered.is_set(), notes)
            self.assertTrue(interrupted, notes)
            parts = sorted(job.glob("part-*.ts"))
            self.assertEqual([p.name for p in parts], ["part-000001.ts", "part-000002.ts"], notes)
            before = [hashlib.sha256(p.read_bytes()).hexdigest() for p in parts]
            self.assertNotEqual(before[0], before[1])

            # A directory at FFmpeg's staging path induces a real muxer open failure.
            staging = job / "remux.tmp.mp4"
            staging.mkdir()
            with self.assertRaises(RuntimeError):
                media.remux(job, destination, notes.append)
            self.assertFalse(destination.exists())
            self.assertEqual(before, [hashlib.sha256(p.read_bytes()).hexdigest() for p in parts])
            staging.rmdir()
            media.remux(job, destination, notes.append)
            self.assertFalse(any(job.glob("part-*.ts")))
            streams = json.loads(subprocess.check_output([
                "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(destination),
            ]))
            self.assertEqual({s["codec_name"] for s in streams["streams"]}, {"h264", "aac"})
            self.assertIn("mp4", streams["format"]["format_name"].split(","))
            self.assertAlmostEqual(float(streams["format"]["duration"]), 4, delta=0.4)
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(destination),
                            "-f", "null", "-"], check=True, timeout=10)
            media.remux(job, destination, notes.append)  # A repeated recovery is idempotent.
            self.assertNotIn("~~dummy", str(notes))

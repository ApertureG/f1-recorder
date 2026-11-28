import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import f1rec


IPTV = "http://iptv.example.invalid/live.m3u8?token=fake-test-only&fmt=hls"


class InitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "config.json"

    def run_init(self, passwords, answers, *options):
        log = io.StringIO()
        argv = ["f1rec.py", "--config", str(self.path), "init", *options]
        with patch("sys.argv", argv), patch("getpass.getpass", side_effect=passwords) as secret, \
             patch("builtins.input", side_effect=answers) as plain, redirect_stdout(log), redirect_stderr(log):
            f1rec.main()
        self.assertNotIn("fake-test-only", log.getvalue())
        self.assertEqual(secret.call_count, len(passwords))
        self.assertEqual(plain.call_count, len(answers))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        return json.loads(self.path.read_text(encoding="utf8")), [c.args[0] for c in plain.call_args_list]

    def test_enter_saves_platform_defaults_explicitly(self):
        for platform, folder in (("darwin", "~/Movies/F1"), ("linux", "~/Videos/F1")):
            with self.subTest(platform=platform), patch.object(f1rec.sys, "platform", platform):
                config, _ = self.run_init([IPTV], [""] * 4)
                self.assertEqual(config, dict(iptv_url=IPTV, output_dir=folder, calendar_url=f1rec.CALENDAR,
                                              pre_minutes=15, post_minutes=15))
                self.path.unlink()

    def test_custom_values_and_invalid_input_retries_only_that_field(self):
        output = str(self.path.parent / "赛事 录制")
        calendar = "https://calendar.example.invalid/formula1.ics"
        answers = ["relative-dir", output, "ftp://example.invalid/events", calendar, "-1", "0", "1441", "35"]
        config, prompts = self.run_init(["file:///invalid", IPTV], answers)
        self.assertEqual(config, dict(iptv_url=IPTV, output_dir=output, calendar_url=calendar,
                                      pre_minutes=0, post_minutes=35))
        self.assertEqual(prompts[::2], prompts[1::2])
        self.assertEqual(len(set(prompts)), 4)

    def test_blank_template_and_existing_config_do_not_prompt(self):
        config, _ = self.run_init([], [], "--blank")
        self.assertEqual(config, dict(iptv_url="", output_dir="", calendar_url=f1rec.CALENDAR,
                                      pre_minutes=15, post_minutes=15))
        before = self.path.read_bytes()
        for blank in (False, True):
            with self.subTest(blank=blank), patch("getpass.getpass") as secret, patch("builtins.input") as plain:
                with self.assertRaises(ValueError):
                    f1rec.init(self.path, blank)
                secret.assert_not_called()
                plain.assert_not_called()
                self.assertEqual(self.path.read_bytes(), before)

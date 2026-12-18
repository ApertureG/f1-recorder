import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import f1rec
from race_calendar import Event


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = dict(f1rec.DEFAULTS, iptv_url="http://example.invalid/stream", output_dir=self.root)
        self.now = time.time()
        self.event = Event("one", "排位赛", "qualifying", self.now + 899, self.now + 3600)
        self.stop = threading.Event()
        self.scheduler = self.new_scheduler()
        self.key = f1rec.identifier(self.event.uid)
        self.folder = self.scheduler.jobs / self.key

    def new_scheduler(self):
        return f1rec.Scheduler(self.cfg, self.root / "cfg.json", self.stop)

    def state(self, folder=None):
        return json.loads(((folder or self.folder) / "state.json").read_text())

    def join(self, scheduler):
        for thread in list(scheduler.threads.values()):
            thread.join(3)
            self.assertFalse(thread.is_alive())

    def test_absolute_cross_midnight_window_and_no_double_record_on_restart(self):
        start = 1795968000  # 2026-11-30 00:00 Asia/Shanghai
        race = Event("race", "卡塔尔大奖赛", "gp", start, start + 7200)
        self.assertEqual(f1rec.window(race, self.cfg), (start - 900, start + 8100))
        self.scheduler.events = {"one": self.event}
        with patch.object(f1rec, "capture", return_value=False) as capture, patch.object(f1rec, "remux") as remux:
            self.scheduler.tick(self.now - 2)
            self.assertFalse(capture.called)
            self.scheduler.tick(self.now)
            self.join(self.scheduler)
            restarted = self.new_scheduler()
            restarted.recover()
            restarted.events = self.scheduler.events
            restarted.tick(self.now)
            self.join(restarted)
        self.assertEqual(capture.call_count, 1)
        self.assertEqual(remux.call_count, 1)
        self.assertEqual(self.state()["status"], "done")
        self.assertFalse(self.state()["partial"])

    def test_wake_during_window_and_stop_resume_after_deadline(self):
        started = Event("one", "排位赛", "qualifying", self.now - 600, self.now + 1200)
        self.folder.mkdir()
        def interrupt(*args):
            self.stop.set()
            return True
        with patch.object(f1rec, "capture", side_effect=interrupt), patch.object(f1rec, "remux") as remux:
            f1rec.track(self.folder, started, self.cfg, lambda: started, self.stop)
            self.assertFalse(remux.called)
        paused = self.state()
        self.assertEqual(paused["status"], "paused")
        self.assertTrue(paused["partial"])
        self.stop.clear()
        with patch.object(f1rec.time, "time", return_value=started.end + 901), patch.object(f1rec, "capture") as capture, patch.object(f1rec, "remux") as remux:
            self.scheduler.events = {"one": started}
            self.scheduler.recover()
            self.scheduler.tick(started.end + 901)
            self.join(self.scheduler)
            capture.assert_not_called()
            remux.assert_called_once()
        self.assertEqual(self.state()["status"], "done")
        self.assertIn("部分录制", self.state()["filename"])

    def test_changed_end_updates_running_deadline_and_persisted_event(self):
        latest = [self.event]
        self.folder.mkdir()
        def extend(url, folder, deadline, stopping, note):
            before = deadline()
            old = latest[0]
            latest[0] = Event(old.uid, old.title, old.kind, old.start, old.end + 780)
            self.assertEqual(deadline(), before + 780)
            self.assertEqual(self.state()["event"]["end"], old.end + 780)
            return False
        with patch.object(f1rec, "capture", side_effect=extend), patch.object(f1rec, "remux"):
            f1rec.track(self.folder, self.event, self.cfg, lambda: latest[0], self.stop)

    def test_unreported_short_media_is_marked_partial(self):
        self.folder.mkdir()
        (self.folder / "part-000001.ts").write_bytes(b"fixture")
        start, end = f1rec.window(self.event, self.cfg)
        with patch.object(f1rec, "capture", return_value=False), patch.object(
                f1rec.media, "recorded_seconds", return_value=end - start - 21), patch.object(f1rec, "remux"):
            f1rec.track(self.folder, self.event, self.cfg, lambda: self.event, self.stop)
        self.assertTrue(self.state()["partial"])
        self.assertIn("21 秒", self.state()["issues"][0])

    def test_cancel_or_postpone_an_active_session_releases_its_uid(self):
        shifted = Event("one", "排位赛", "qualifying", self.now + 8000, self.now + 9000)
        for after in (None, shifted):
            with self.subTest(after=after):
                current = [self.event]
                self.folder.mkdir()
                def update(url, job, deadline, stopping, note):
                    current[0] = after
                    self.assertEqual(deadline(), 0)
                    return False
                with patch.object(f1rec, "capture", side_effect=update), patch.object(f1rec, "remux") as remux:
                    f1rec.track(self.folder, self.event, self.cfg, lambda: current[0], self.stop)
                    archived = remux.call_args.args[0]
                self.assertFalse(self.folder.exists())
                self.assertEqual(self.state(archived)["status"], "done")
                self.assertTrue(self.state(archived)["partial"])

    def test_power_loss_around_archival_rename(self):
        for already_moved in (False, True):
            with self.subTest(already_moved=already_moved):
                archive = self.folder.with_name(("a" if already_moved else "b") * 24)
                folder = archive if already_moved else self.folder
                folder.mkdir()
                state = dict(status="archiving", archive_id=archive.name, event=f1rec.asdict(self.event),
                             partial=True, issues=[])
                f1rec.save(folder / "state.json", state)
                with patch.object(f1rec, "remux") as remux:
                    f1rec.track(folder, self.event, self.cfg, lambda: None, self.stop)
                    remux.assert_called_once()
                self.assertFalse(self.folder.exists())
                self.assertEqual(self.state(archive)["status"], "done")

    def test_service_recovers_fully_missed_window_once(self):
        self.scheduler.events = {self.event.uid: self.event}
        self.scheduler.tick(self.now - 5)
        restart = self.new_scheduler()
        restart.recover()
        restart.events = self.scheduler.events
        restart.tick(self.event.end + 1000)
        self.assertEqual(self.state()["status"], "missed")
        self.assertTrue(self.state()["partial"])
        with patch.object(restart, "launch") as launch:
            restart.tick(self.event.end + 1010)
            launch.assert_not_called()
        moved = Event("one", self.event.title, self.event.kind, self.now + 16000, self.now + 19000)
        restart.events = {"one": moved}
        with patch.object(f1rec.time, "time", return_value=moved.start), patch.object(f1rec, "capture", return_value=False) as capture, patch.object(f1rec, "remux"):
            restart.tick(moved.start)
            self.join(restart)
            capture.assert_called_once()
        self.assertEqual(self.state()["status"], "done")

    def test_preview_includes_no_iptv_and_private_config_required(self):
        cfgfile = self.root / "config.json"
        f1rec.init(cfgfile, blank=True)
        self.assertEqual(cfgfile.stat().st_mode & 0o777, 0o600)
        self.assertEqual(f1rec.settings(cfgfile, "schedule")["pre_minutes"], 15)
        with self.assertRaises(ValueError):
            f1rec.settings(cfgfile, "test")
        cfgfile.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "权限"):
            f1rec.settings(cfgfile, "run")

    def test_pruned_finished_event_is_not_marked_cancelled_or_partial(self):
        start, end = f1rec.window(self.event, self.cfg)
        self.folder.mkdir()
        clock = [start]
        current = [self.event]
        def finish_and_prune(url, job, deadline, stopping, note):
            clock[0] = end + 1
            current[0] = None
            return False
        with patch.object(f1rec.time, "time", side_effect=lambda: clock[0]), \
                patch.object(f1rec, "capture", side_effect=finish_and_prune), \
                patch.object(f1rec, "remux") as remux:
            f1rec.track(self.folder, self.event, self.cfg, lambda: current[0], self.stop)
            remux.assert_called_once()
        self.assertTrue(self.folder.exists())
        state = self.state(self.folder)
        self.assertEqual(state["status"], "done")
        self.assertFalse(state["partial"])
        self.assertEqual(state["issues"], [])

    def test_tick_snapshots_events_before_advancing_checked(self):
        past = Event("missed-ev", "排位赛", "qualifying", self.now - 5000, self.now - 1000)
        class RacingScheduler(f1rec.Scheduler):
            reads = 0
            @property
            def events(self):
                self.reads += 1
                return None if self.reads == 1 else {past.uid: past}
            @events.setter
            def events(self, value):
                pass
        sched = RacingScheduler(self.cfg, self.root / "cfg.json", self.stop)
        sched.checked = self.now - 6000
        sched.tick(self.now)
        self.assertEqual(sched.checked, self.now - 6000)
        sched.tick(self.now)
        self.assertEqual(sched.checked, self.now)
        folder = sched.jobs / f1rec.identifier(past.uid)
        self.assertEqual(self.state(folder)["status"], "missed")

    def test_failed_archive_logs_new_archive_job_id(self):
        logs = []
        def drop(url, job, deadline, stopping, note):
            self.scheduler.events = {}
            return False
        self.scheduler.events = {self.event.uid: self.event}
        with patch.object(f1rec, "capture", side_effect=drop), \
                patch.object(f1rec, "remux", side_effect=RuntimeError("disk full")), \
                patch.object(f1rec, "note", logs.append):
            self.scheduler.launch(self.key, self.event)
            self.join(self.scheduler)
        archived = [p.name for p in self.scheduler.jobs.iterdir() if p.is_dir()]
        self.assertEqual(len(archived), 1)
        self.assertNotEqual(archived[0], self.key)
        self.assertTrue(any(f"任务 {archived[0]} 失败" in line for line in logs), logs)

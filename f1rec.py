#!/usr/bin/env python3
"""按 F1 赛历录制 IPTV。Python 3.9+，macOS / Linux。"""
import argparse
import contextlib
from dataclasses import asdict
from datetime import datetime
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
import uuid
from urllib.parse import urlsplit

import media
from race_calendar import Event, fetch_events, parse_events
from media import capture, remux

CALENDAR = "https://files-f1.motorsportcalendars.com/zh/f1-calendar_qualifying_sprint_gp_alarm-30.ics"
DEFAULT_CONFIG = Path.home() / ".config/f1-recorder/config.json"
DEFAULTS = dict(iptv_url="", output_dir="", calendar_url=CALENDAR, pre_minutes=15, post_minutes=15)
RECOVERABLE = {"recording", "paused", "archiving", "converting"}


def note(msg):
    print(f"{datetime.now().astimezone():%Y-%m-%d %H:%M:%S %z}  {msg}", flush=True)


def stamp(epoch):
    return datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def save(path, data):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def init(path, blank):
    if path.exists():
        raise ValueError(f"已有配置 {path}，请直接编辑")
    config = DEFAULTS.copy()
    if not blank:
        fields = [
            ("iptv_url", "IPTV 播放列表地址（必填，输入不回显）", None),
            ("output_dir", "视频保存目录", default_output_dir()),
            ("calendar_url", "F1 赛历订阅地址", DEFAULTS["calendar_url"]),
            ("pre_minutes", "提前开录的分钟数", DEFAULTS["pre_minutes"]),
            ("post_minutes", "预计结束后延录的分钟数", DEFAULTS["post_minutes"]),
        ]
        try:
            for key, label, default in fields:
                config[key] = prompt_setting(key, label, default)
        except (EOFError, KeyboardInterrupt):
            raise ValueError("初始化已取消，尚未创建配置文件") from None
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
        f.write("\n")
    note(f"私有配置已创建 {path}")


def check_url(value):
    try:
        valid = (isinstance(value, str) and not any(c.isspace() or ord(c) < 32 for c in value)
                 and urlsplit(value).scheme in {"http", "https"} and urlsplit(value).hostname)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("地址必须为有效的完整 HTTP(S) URL")


def default_output_dir():
    return "~/Movies/F1" if sys.platform == "darwin" else "~/Videos/F1"


def output_path(value):
    if not isinstance(value, str):
        raise ValueError("output_dir 应为目录路径字符串")
    out = Path(value or default_output_dir()).expanduser()
    if not out.is_absolute():
        raise ValueError("output_dir 请使用绝对路径或 ~/ 开头的路径")
    return out


def check_minutes(key, value):
    if type(value) is not int or not 0 <= value <= 1440:
        raise ValueError(f"{key} 应是 0 到 1440 的整数")


def prompt_setting(key, label, default):
    hint = "" if default is None else f" [回车默认 {default}]"
    prompt = f"{label} {key}{hint}："
    read = getpass.getpass if key == "iptv_url" else input
    while True:
        value = read(prompt).strip()
        if not value and default is not None:
            return default
        try:
            if key in ("iptv_url", "calendar_url"):
                check_url(value)
            elif key == "output_dir":
                output_path(value)
            else:
                if value.isdecimal():
                    value = int(value)
                check_minutes(key, value)
            return value
        except (ValueError, RuntimeError) as exc:
            print(f"{exc}，请重新输入。", file=sys.stderr)


def settings(path, command):
    cfg = DEFAULTS.copy()
    if path.exists():
        if path.stat().st_mode & 0o077:
            raise ValueError(f"私有配置权限过宽，请执行 chmod 600 '{path}'")
        data = json.loads(path.read_text(encoding="utf8"))
        if not isinstance(data, dict) or set(data) - set(DEFAULTS):
            raise ValueError("配置必须是 JSON 对象，且仅含示例中的键")
        cfg.update(data)
    elif command != "schedule":
        raise ValueError(f"找不到 {path}，请先运行 init")
    for key in ("pre_minutes", "post_minutes"):
        check_minutes(key, cfg[key])
    check_url(cfg["calendar_url"])
    if command in ("run", "test"):
        check_url(cfg["iptv_url"])
    cfg["output_dir"] = output_path(cfg["output_dir"])
    return cfg


def identifier(uid):
    return hashlib.sha256(uid.encode()).hexdigest()[:24]


def window(event, cfg):
    if event.kind == "test":
        return event.start, event.end
    return event.start - cfg["pre_minutes"] * 60, event.end + cfg["post_minutes"] * 60


def cache_path(path, cfg):
    return path.parent / ("schedule-" + identifier(cfg["calendar_url"]) + ".ics")


@contextlib.contextmanager
def lock(path):
    with path.open("a+b") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"任务已由另一进程占用 {path.parent.name}") from None
        yield


def issue(state, message):
    state["partial"] = True
    if message not in state["issues"]:
        state["issues"].append(message)
        note(message)


def moved_after_miss(state, event):
    return state["status"] == "missed" and (
        state["event"]["start"], state["event"]["end"]) != (event.start, event.end)


def finish(folder, state):
    if not state.get("filename"):
        event = Event(**state["event"])
        title = re.sub(r"[^\w.·（）()-]+", "-", event.title, flags=re.UNICODE).strip(".-")[:48] or event.kind
        at = datetime.fromtimestamp(event.start).astimezone().strftime("%Y-%m-%d_%H%M")
        suffix = "_部分录制" if state["partial"] else ""
        state["filename"] = f"{at}_{title}{suffix}_{folder.name[:10]}.mp4"
    root = folder.parent.parent.parent
    dest = root / state["filename"]
    if dest.parent != root:
        raise ValueError("任务中的输出文件名无效")
    state["status"] = "converting"
    save(folder / "state.json", state)
    try:
        remux(folder, dest, note)
    except Exception:
        state["status"] = "failed"
        save(folder / "state.json", state)
        raise
    state["status"] = "done"
    save(folder / "state.json", state)
    note(f"成片 {dest}，任务 {folder.name}")


def finish_previous_window(folder, state):
    archive = folder.with_name(state["archive_id"])
    if folder != archive:
        folder.rename(archive)
    note(f"原录制窗口的素材已保留为任务 {archive.name}")
    try:
        finish(archive, state)
    except Exception as exc:
        exc.job_id = archive.name
        raise


def track(folder, event, cfg, current, stop):
    """Run under the job lock. Only this worker writes the job state."""
    state_path = folder / "state.json"
    prior = state_path.exists()
    if prior:
        state = json.loads(state_path.read_text(encoding="utf8"))
        prior = not moved_after_miss(state, event)
    if prior:
        if state["status"] not in RECOVERABLE:
            return
        event = Event(**state["event"])
        if state["status"] == "archiving":
            finish_previous_window(folder, state)
            return
        if state["status"] == "converting":
            finish(folder, state)
            return
    else:
        state = dict(event=asdict(event), status="recording", partial=False, issues=[])
    now = time.time()
    first, _ = window(event, cfg)
    latest = current()
    if prior:
        issue(state, "调度进程恢复，录制可能存在间断")
    elif now > first + 5:
        issue(state, f"开录晚于计划 {int(now-first)} 秒")
    state["status"] = "recording"
    save(state_path, state)

    def deadline():
        live = current()
        if live is None:
            return 0
        begins, ends = window(live, cfg)
        if begins > time.time():
            return 0
        if state["event"] != asdict(live):
            state["event"] = asdict(live)
            save(state_path, state)
        return ends

    if latest is not None and time.time() < deadline() and not stop.is_set():
        note(f"录制 {latest.title}，任务 {folder.name}")
        try:
            if event.kind == "test":
                interrupted = media.capture_sample(cfg["iptv_url"], folder, round(event.end-event.start),
                                                   stop.is_set, note)
            else:
                interrupted = capture(cfg["iptv_url"], folder, deadline, stop.is_set, note)
        except Exception:
            issue(state, "录制出错，写入的素材已保留")
            state["status"] = "failed"
            save(state_path, state)
            raise
        if interrupted:
            issue(state, "直播连接或媒体分片中断，成片可能缺少部分内容")
    if stop.is_set():
        state["status"] = "paused"
        issue(state, "服务停止，已保留录制进度")
        save(state_path, state)
        return

    persisted = Event(**state["event"])
    latest = current()
    now = time.time()
    moved = (latest is None and now < window(persisted, cfg)[1]) or (
        latest is not None and window(latest, cfg)[0] > now)
    if moved:
        issue(state, "赛历取消场次或将开录时间推迟，先前素材单独保存")
        # Release the canonical UID for a future showing. Keep the old take recoverable.
        state["archive_id"] = uuid.uuid4().hex[:24]
        state["status"] = "archiving"
        save(state_path, state)
        finish_previous_window(folder, state)
        return
    if not state["partial"] and event.kind != "test" and any(folder.glob("part-*.ts")):
        start, end = window(latest or persisted, cfg)
        try:
            seconds = media.recorded_seconds(folder)
        except (OSError, ValueError, RuntimeError):
            issue(state, "无法确认原始素材时长")
        else:
            shortfall = end - start - seconds
            if shortfall > 15:
                issue(state, f"可用素材比计划录制窗口短约 {shortfall:.0f} 秒")
    finish(folder, state)


class Scheduler:
    def __init__(self, cfg, path, stop):
        self.cfg, self.path, self.stop = cfg, path, stop
        self.jobs = cfg["output_dir"] / ".f1-recorder/jobs"
        self.jobs.mkdir(parents=True, exist_ok=True)
        self.events = None
        self.threads = {}
        self.recovery = {}
        self.checked = time.time()
        self.saved_check = 0

    def recover(self):
        checkpoint = self.jobs.parent / "last-check.json"
        try:
            self.checked = float(checkpoint.read_text(encoding="utf8"))
        except (OSError, ValueError):
            pass
        for entry in self.jobs.glob("*/state.json"):
            try:
                state = json.loads(entry.read_text(encoding="utf8"))
                if state["status"] in RECOVERABLE:
                    self.recovery[entry.parent.name] = Event(**state["event"])
            except (OSError, ValueError, KeyError, TypeError):
                note(f"无法读取任务状态 {entry.parent.name}，素材已保留")

    def launch(self, key, event):
        folder = self.jobs / key
        folder.mkdir(exist_ok=True)
        def current():
            if self.events is None or event.kind == "test":
                return event
            return self.events.get(event.uid)

        def worker():
            try:
                with lock(folder / "job.lock"):
                    track(folder, event, self.cfg, current, self.stop)
            except Exception as exc:
                job_id = getattr(exc, "job_id", key)
                note(f"任务 {job_id} 失败，已保留可恢复素材。{exc}")
        thread = threading.Thread(target=worker, name=key)
        self.threads[key] = thread
        thread.start()

    def tick(self, now):
        self.threads = {k: t for k, t in self.threads.items() if t.is_alive()}
        due = self.recovery.copy()
        self.recovery.clear()
        events = self.events
        for event in (events or {}).values():
            start, end = window(event, self.cfg)
            if start <= now < end:
                due[identifier(event.uid)] = event
            elif self.checked < end <= now:
                folder = self.jobs / identifier(event.uid)
                if not folder.exists():
                    folder.mkdir()
                    state = dict(status="missed", event=asdict(event), partial=True,
                                 issues=["整个录制窗口内未能启动录制"])
                    save(folder / "state.json", state)
                    note(f"错过整个录制窗口 {event.title}，任务 {folder.name}")
        if events is not None:
            self.checked = now
            if now - self.saved_check >= 300:
                save(self.jobs.parent / "last-check.json", now)
                self.saved_check = now
        for key, event in due.items():
            if key in self.threads:
                continue
            statefile = self.jobs / key / "state.json"
            if statefile.exists():
                try:
                    state = json.loads(statefile.read_text(encoding="utf8"))
                    status = state["status"]
                except (ValueError, KeyError, OSError):
                    continue
                if status not in RECOVERABLE and not moved_after_miss(state, event):
                    continue
            self.launch(key, event)

    def run(self):
        with lock(self.jobs.parent / "service.lock"):
            self.recover()
            cache = cache_path(self.path, self.cfg)
            try:
                self.events = {e.uid: e for e in parse_events(cache.read_bytes())}
                note("已从本地赛历排班，正在后台同步最新赛程")
            except (OSError, ValueError):
                pass

            def refresh():
                while not self.stop.is_set():
                    try:
                        events = fetch_events(self.cfg["calendar_url"], cache, note, allow_cached=False)
                        self.events = {e.uid: e for e in events}
                        delay = 3600
                    except RuntimeError:
                        note("赛历刷新失败，沿用已知窗口，60 秒后重试")
                        delay = 60
                    due = time.time() + delay
                    while time.time() < due and not self.stop.wait(min(5, max(0, due - time.time()))):
                        pass

            # Network delays must never block a known recording deadline.
            threading.Thread(target=refresh, name="calendar-refresh", daemon=True).start()
            try:
                while not self.stop.is_set():
                    self.tick(time.time())
                    self.stop.wait(1)
            finally:
                self.stop.set()
                for thread in self.threads.values():
                    thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="交互设置五项参数并创建私有配置").add_argument(
        "--blank", action="store_true", help="跳过提示，创建供手动编辑的配置")
    sub.add_parser("schedule", help="显示未来录制窗口").add_argument("--limit", type=int, default=6)
    sub.add_parser("run", help="持续同步赛历和录制")
    sub.add_parser("test", help="立即执行一次短录").add_argument("--seconds", type=int, default=60)
    sub.add_parser("retry", help="重新封装保留的素材").add_argument("job_id")
    args = parser.parse_args()
    path = args.config.expanduser().absolute()
    if args.command == "init":
        return init(path, args.blank)
    cfg = settings(path, args.command)
    if args.command == "schedule":
        if args.limit < 1:
            raise ValueError("--limit 应大于零")
        events = fetch_events(cfg["calendar_url"], cache_path(path, cfg), note)
        upcoming = [(e, window(e, cfg)) for e in events if window(e, cfg)[1] > time.time()]
        if not upcoming:
            print("当前赛历中没有下一场待录场次")
        for event, (start, end) in upcoming[:args.limit]:
            print(f"{stamp(start)} → {stamp(end)}  {event.title}")
        return

    binaries = ["ffmpeg", "ffprobe"] + ([] if args.command == "retry" else ["streamlink"])
    missing = [tool for tool in binaries if not shutil.which(tool)]
    if missing:
        raise ValueError("找不到 " + "、".join(missing) + "，请检查 PATH")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    scheduler = Scheduler(cfg, path, stop)
    if args.command == "run":
        return scheduler.run()
    if args.command == "retry":
        if not re.fullmatch(r"[a-f0-9]{24}", args.job_id):
            raise ValueError("请输入日志中的 24 位任务 ID")
        folder = scheduler.jobs / args.job_id
        with lock(folder / "job.lock"):
            state = json.loads((folder / "state.json").read_text(encoding="utf8"))
            if state["status"] == "missed":
                raise ValueError("该场次未录到任何素材，无法重新封装")
            if state["status"] != "done":
                if state["status"] in {"recording", "paused"} and window(Event(**state["event"]), cfg)[1] > time.time():
                    raise ValueError("录制窗口尚未结束，请启动 run 继续录制")
                if state["status"] in {"recording", "paused"}:
                    issue(state, "从中断的任务恢复，可能存在缺录")
                if state["status"] == "archiving":
                    finish_previous_window(folder, state)
                else:
                    finish(folder, state)
            else:
                note(f"该任务已完成 {state['filename']}")
        return
    if not 1 <= args.seconds <= 3600:
        raise ValueError("--seconds 应在 1 到 3600 之间")
    now = time.time()
    event = Event("test-" + uuid.uuid4().hex, "IPTV短录验证", "test", now, now + args.seconds)
    folder = scheduler.jobs / identifier(event.uid)
    folder.mkdir()
    with lock(folder / "job.lock"):
        track(folder, event, cfg, lambda: event, stop)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (ValueError, OSError, RuntimeError) as exc:
        sys.exit(f"录制工具：{exc}")

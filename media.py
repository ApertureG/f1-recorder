"""Record HLS locally and publish a verified MP4. The caller owns the per-job lock."""
import ctypes
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Callable
from urllib.parse import urlsplit


POLL = 0.5
RETRY_DELAY = 5
IDLE_TIMEOUT = 90
TAIL_SILENCE = 30
STOP_QUIET = 0.3
STOP_DRAIN = 2.0
SAMPLE_TIMEOUT_MARGIN = 90
PART_NAME = re.compile(r"part-[0-9]{6}\.ts")
HLS_LOSS = (
    (re.compile(rb"sequence gap of |skipp(?:ed|ing) (?:missing )?segments? ", re.I), "播单跳过了媒体分片"),
    (re.compile(rb"failed to fetch (?:map for )?segment |download of segment [^: \n]+ failed", re.I),
     "HLS 分片下载失败"),
    (re.compile(rb"error while decrypting segment |failed to create decryptor", re.I), "HLS 分片解密失败"),
    (re.compile(rb"no new segments for more than ", re.I), "播单停止提供新分片"),
)


def _parts(job_dir):
    return sorted(p for p in job_dir.iterdir() if PART_NAME.fullmatch(p.name))


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Some supervised environments allow signaling our child, but not its group.
        proc.send_signal(sig)


def _record_once(url, part, deadline, stopping, note=lambda message: None, media_seconds=None):
    # Streamlink reads the config twice. Reopening /dev/fd shares the offset on macOS.
    with tempfile.TemporaryDirectory(prefix="f1-streamlink-") as private, part.open("xb") as output:
        config = Path(private) / "source"
        with os.fdopen(os.open(config, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600), "w") as cfg:
            cfg.write("url=hls://" + url + "\n")
        args = ["streamlink", "--config", str(config), "--default-stream",
                "best", "--stdout", "--loglevel", "warning", "--ffmpeg-fout", "mpegts"]
        if media_seconds is not None:
            # The older HLS-specific name also works on Streamlink 8, as an alias.
            args.extend(["--hls-duration", str(max(1, math.ceil(media_seconds)))])
        # A buffered Streamlink stdout can retain the final partial 8 KiB of an already
        # delivered segment until the next one arrives, even while the pipe looks idle.
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True,
                                env=dict(os.environ, PYTHONUNBUFFERED="1"))
        last_data = time.monotonic()
        stderr_tail = b""
        reasons = set()
        discontinuity = False
        ending = None
        finishing = None
        stalled = False
        readers = [proc.stderr, proc.stdout]

        def mark(message):
            if message not in reasons:
                reasons.add(message)
                note(f"{part.name}，{message}")

        def read_diagnostic():
            nonlocal stderr_tail, discontinuity
            chunk = os.read(proc.stderr.fileno(), 8192)
            if not chunk:
                readers.remove(proc.stderr)
                return
            # Cancellation after our own SIGINT is expected. Raw messages can contain tokens.
            if finishing is not None:
                return
            combined = stderr_tail + chunk
            for pattern, message in HLS_LOSS:
                if pattern.search(combined):
                    mark(message)
            if not discontinuity and b"encountered a stream discontinuity" in combined.lower():
                note(f"{part.name}，频道声明媒体时间线切换")
                discontinuity = True
            stderr_tail = combined[-128:]

        try:
            while True:
                now = time.monotonic()
                if finishing is None:
                    stalled = now - last_data > IDLE_TIMEOUT
                    if time.time() >= deadline():
                        if ending is None:
                            ending = now
                    else:
                        ending = None
                    # Give a burst already in the stdout pipe time to finish, up to 2 s.
                    quiet = now - last_data >= STOP_QUIET and not select.select([proc.stdout], [], [], 0)[0]
                    drained = ending is not None and (quiet or now - ending >= STOP_DRAIN)
                    if stalled or stopping() or drained:
                        _signal_group(proc, signal.SIGINT)
                        finishing = now
                elif now - finishing > 5:
                    _signal_group(proc, signal.SIGKILL)
                    break
                ready = select.select(readers, [], [], POLL)[0]
                if proc.stderr in ready:
                    read_diagnostic()
                if proc.stdout not in ready:
                    continue
                data = os.read(proc.stdout.fileno(), 256 * 1024)
                if not data:
                    break
                if output.tell() == 0:
                    config.unlink()
                output.write(data)
                last_data = time.monotonic()
        finally:
            # On a hard parent crash Streamlink loses its stdout reader.
            proc.stdout.close()
            if proc.poll() is None:
                _signal_group(proc, signal.SIGINT)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    _signal_group(proc, signal.SIGKILL)
            proc.wait()
            while proc.stderr in readers and select.select([proc.stderr], [], [], 0)[0]:
                read_diagnostic()
            proc.stderr.close()
        if output.tell() == 0:
            mark("录制期间未收到媒体数据")
        elif (finishing or time.monotonic()) - last_data > TAIL_SILENCE:
            mark(f"停录前连续超过 {TAIL_SILENCE:g} 秒没有媒体数据")
        if stalled:
            mark("数据长时间停滞，重新连接频道")
        elif finishing is None and time.time() < deadline() and (media_seconds is None or proc.returncode):
            mark(f"Streamlink 在截止前退出，退出码 {proc.returncode}")
        return bool(reasons)


def capture(url: str, job_dir: Path, deadline: Callable[[], float],
            stopping: Callable[[], bool], note: Callable[[str], None]) -> bool:
    """Append numbered attempts until the wall-clock deadline or service shutdown."""
    return _capture(url, job_dir, deadline, stopping, note, target=None)


def capture_sample(url: str, job_dir: Path, seconds: float,
                   stopping: Callable[[], bool], note: Callable[[str], None]) -> bool:
    """Collect the requested media duration, bounded by a monotonic wall-time budget."""
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("试录媒体时长必须为正数")
    limit = time.monotonic() + seconds + SAMPLE_TIMEOUT_MARGIN
    def deadline():
        return time.time() + (limit - time.monotonic())
    return _capture(url, job_dir, deadline, stopping, note, target=seconds)


def _capture(url, job_dir, deadline, stopping, note, target):
    if any(c.isspace() or ord(c) < 32 for c in url):
        raise ValueError("IPTV 地址包含空格或控制字符")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("IPTV 地址需要 HTTP 或 HTTPS 协议和主机名")
    job_dir.mkdir(parents=True, exist_ok=True)
    if (job_dir / "published.json").exists():
        raise RuntimeError("此场录制已进入发布阶段")
    previous = _parts(job_dir)
    marker = job_dir / "interrupted"
    if previous:
        marker.touch()
        note("从已保存的录制分片继续，停机期间可能缺少内容")
    index = int(previous[-1].stem[5:]) if previous else 0
    acquired = recorded_seconds(job_dir) if target is not None else 0
    tolerance = min(0.15, target * 0.05) if target is not None else 0
    while not stopping() and time.time() < deadline():
        if target is not None and acquired >= target - tolerance:
            break
        index += 1
        part = job_dir / f"part-{index:06d}.ts"
        note(f"开始录制片段 {index}")
        try:
            remaining = None if target is None else target - acquired
            early = _record_once(url, part, deadline, stopping, note, remaining)
        finally:
            if part.is_file() and part.stat().st_size == 0:
                part.unlink()
        if early or (stopping() and time.time() < deadline()):
            marker.touch()
        if target is not None:
            if part.exists():
                try:
                    acquired += _probe(part)[0]
                except (RuntimeError, ValueError, OSError):
                    part.unlink(missing_ok=True)
                    marker.touch()
                    note(f"{part.name} 无法读取有效媒体，已丢弃并重试")
            if acquired >= target - tolerance:
                note(f"试录已取得 {acquired:.2f} 秒媒体")
                break
            marker.touch()
            note(f"试录已取得 {acquired:.2f} 秒，目标 {target:g} 秒")
        if stopping() or time.time() >= deadline():
            break
        note("直播流提前中断，稍后重新连接")
        until = time.monotonic() + RETRY_DELAY
        while not stopping() and time.time() < deadline() and time.monotonic() < until:
            time.sleep(POLL)
    if target is not None and acquired < target - tolerance:
        marker.touch()
        if not stopping():
            note(f"试录等待已超时，已保留 {acquired:.2f} 秒媒体")
    return marker.exists()


def _probe(path):
    args = ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)]
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if result.returncode:
        raise RuntimeError(f"无法读取音视频数据：{path.name}")
    data = json.loads(result.stdout)
    meta = data.get("format", {})
    try:
        duration = float(meta.get("duration", 0))
    except (TypeError, ValueError):
        duration = 0
    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError(f"无法验证有效时长：{path.name}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video or not video.get("width") or not video.get("height"):
        raise RuntimeError(f"缺少有效视频轨道：{path.name}")
    video_format = (video.get("codec_name"), video["width"], video["height"])
    audio = [(s.get("codec_name"), s.get("sample_rate"), s.get("channels"))
             for s in streams if s.get("codec_type") == "audio"]
    return duration, video_format, audio, meta.get("format_name", "").split(",")


def recorded_seconds(job_dir: Path) -> float:
    """Measure all nonempty raw attempts before remux removes them."""
    if not job_dir.exists():
        return 0.0
    try:
        return sum((_probe(p)[0] for p in _parts(job_dir) if _file_id(p)[2]), 0.0)
    except (OSError, ValueError) as exc:
        raise RuntimeError("无法探测录制片段时长，已保留原始录制") from exc


def _file_id(path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode):
        raise RuntimeError(f"需要普通文件：{path.name}")
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(source, dest):
    # Native exclusive rename also supports volumes without hard links.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        fn = libc.renamex_np
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        rc = fn(os.fsencode(source), os.fsencode(dest), 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        fn = libc.renameat2
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        rc = fn(-100, os.fsencode(source), -100, os.fsencode(dest), 1)
    else:
        rc = None
    if rc == 0:
        return
    if rc is not None:
        code = ctypes.get_errno()
        if code not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise OSError(code, os.strerror(code), str(dest))
    os.link(source, dest)


def _finish(job_dir, dest, record):
    if str(dest) != record["destination"]:
        raise RuntimeError("该场次已绑定另一输出路径")
    staged = job_dir / "remux.tmp.mp4"
    if not os.path.lexists(dest):
        if _file_id(staged) != record["output_id"]:
            raise RuntimeError("待发布文件已经改变，已保留原始录制")
        _publish(staged, dest)
    if _file_id(dest) != record["output_id"]:
        raise FileExistsError(f"已有同名文件，请保留或移走后重试：{dest}")
    _sync_dir(dest.parent)
    recorded = record["parts"]
    current = _parts(job_dir)
    if any(p.name not in recorded or _file_id(p) != recorded[p.name] for p in current):
        raise RuntimeError("录制分片发生变化，已保留原始录制")
    for p in current:
        p.unlink()
    if staged.exists() and _file_id(staged) == record["output_id"]:
        staged.unlink()


def remux(job_dir: Path, destination: Path, note: Callable[[str], None]) -> None:
    """Publish once; on retry a receipt identifies this job's output and its source files."""
    # FFmpeg inherits the same open-file lock. A hard-killed supervisor cannot leave
    # an orphan writing the staging inode concurrently with a restarted supervisor.
    with (job_dir / ".remux.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _remux_locked(job_dir, destination, note, lock.fileno())


def _remux_locked(job_dir, destination, note, lock_fd):
    dest = destination.absolute()
    receipt = job_dir / "published.json"
    if receipt.exists():
        _finish(job_dir, dest, json.loads(receipt.read_text(encoding="utf-8")))
        return
    if os.path.lexists(dest):
        raise FileExistsError(f"已有同名文件：{dest}")
    parts = _parts(job_dir)
    if not parts:
        raise RuntimeError("没有可封装的录制片段")
    source_ids = {p.name: _file_id(p) for p in parts}
    if any(identity[2] == 0 for identity in source_ids.values()):
        # A hard kill can leave the last attempt empty before the first HLS segment.
        parts = [part for part in parts if source_ids[part.name][2]]
    if not parts:
        raise RuntimeError("录制片段均为空")
    probes = [_probe(p) for p in parts]
    duration = sum(p[0] for p in probes)
    video, audio = probes[0][1:3]
    if any(p[1:3] != (video, audio) for p in probes):
        raise RuntimeError("重连前后音视频格式不一致，已保留所有录制片段")
    staged = job_dir / "remux.tmp.mp4"
    args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    if len(parts) == 1:
        args.extend(["-i", str(parts[0])])
    else:
        manifest = job_dir / "concat.txt"
        manifest.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="ascii")
        args.extend(["-f", "concat", "-safe", "1", "-i", str(manifest)])
    args.extend(["-map", "0:v:0", "-map", "0:a?", "-c", "copy"])
    def convert(aac_tracks):
        options = []
        for i in sorted(aac_tracks):
            options.extend([f"-c:a:{i}", "aac", f"-b:a:{i}", "192k"])
        return subprocess.run([*args, *options, "-f", "mp4", str(staged)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, pass_fds=(lock_fd,))

    # Some MP4 demuxers identify Layer-II audio as MP3; AAC avoids the ambiguity.
    aac_tracks = {i for i, (codec, _, _) in enumerate(audio) if codec in ("mp1", "mp2")}
    note("保留视频，将 MPEG 音频转为 AAC" if aac_tracks else "正在将原始音视频封装为 MP4")
    result = convert(aac_tracks)
    if result.returncode and audio:
        message = result.stderr.decode(errors="replace").lower()
        additional = {i for i, (codec, _, _) in enumerate(audio)
                      if f"tag for codec {codec}" in message or
                      (codec == "aac" and ("malformed aac" in message or "aac bitstream" in message))}
        if additional - aac_tracks:
            note("原音频无法直接封装，保留视频并将音频转为 AAC")
            aac_tracks.update(additional)
            result = convert(aac_tracks)
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()[-700:]
        raise RuntimeError(f"FFmpeg 封装失败，已保留原片。{message}")
    final_duration, final_video, final_audio, formats = _probe(staged)
    audio_matches = len(final_audio) == len(audio) and all(
        (new[0] == "aac" and new[2] == old[2]) if i in aac_tracks else new == old
        for i, (old, new) in enumerate(zip(audio, final_audio)))
    if ("mp4" not in formats or final_video != video or not audio_matches
            or abs(final_duration - duration) > max(1.5, len(parts) * 0.25)):
        raise RuntimeError("MP4 的轨道或时长未通过校验，已保留原始录制")
    # Published MP4 contains no secrets; make it readable for shared media folders.
    os.chmod(staged, 0o644)
    record = {"destination": str(dest), "output_id": _file_id(staged), "parts": source_ids}
    with staged.open("rb") as f:
        os.fsync(f.fileno())
    frozen = job_dir / "published.tmp"
    with frozen.open("w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(frozen, receipt)
    _sync_dir(job_dir)
    _finish(job_dir, dest, record)

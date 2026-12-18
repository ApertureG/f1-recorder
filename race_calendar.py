"""Read the F1 Calendar subscription and keep its last complete snapshot."""

import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Callable, List
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class Event:
    uid: str
    title: str
    kind: str
    start: float
    end: float


_KINDS = {"qualifying", "sprint", "gp"}
_CATEGORIES = {
    "排位赛": "qualifying", "冲刺赛": "sprint", "大奖赛": "gp",
    "qualifying": "qualifying", "sprint": "sprint", "grand prix": "gp",
}
_MAX_BYTES = 2 * 1024 * 1024


def _kind(uid, fields):
    # Motorsport Calendars also uses "sprintQualifying" on this subscription.
    match = re.fullmatch(r"https?://[^/]+\.f1calendar\.com/#GP\d+_\d{4}_(\w+)", uid)
    if match:
        kind = match.group(1)
        return kind if kind in _KINDS else None
    categories = {c.strip().lower() for c in fields.get("CATEGORIES", ("", ""))[1].split(",")}
    if "f1" in categories:
        return next((_CATEGORIES[c] for c in _CATEGORIES if c in categories), None)
    return None


def _split_line(line):
    in_quotes = False
    for i, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            return line[:i], True, line[i + 1:]
    return line, False, ""


def _parse_params(params):
    options = {}
    parts, start, in_quotes = [], 0, False
    for i, ch in enumerate(params):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ";" and not in_quotes:
            parts.append(params[start:i])
            start = i + 1
    if params:
        parts.append(params[start:])
    for part in parts:
        if "=" in part:
            k, v = part.split("=", 1)
            options[k.upper()] = v
    return options


def _duration(value):
    match = re.fullmatch(r"([+-])?P(?:(\d+)W|(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?)", value)
    if not match or not any(match.groups()[1:]):
        raise ValueError("无效的事件持续时间")
    sign = -1 if match.group(1) == "-" else 1
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in match.groups()[1:])
    return sign * ((((weeks * 7 + days) * 24 + hours) * 60 + minutes) * 60 + seconds)


def _timestamp(field):
    params, value = field
    if value.endswith("Z"):
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
    options = _parse_params(params)
    tzid = options.get("TZID")
    if not tzid:
        raise ValueError("事件缺少明确时区")
    local = datetime.strptime(value, "%Y%m%dT%H%M%S")
    try:
        return local.replace(tzinfo=ZoneInfo(tzid.strip('"'))).timestamp()
    except ZoneInfoNotFoundError as exc:
        raise ValueError("无法识别赛历时区") from exc


def _event(fields):
    uid = fields["UID"][1]
    if not uid:
        raise ValueError("事件 UID 为空")
    revision = (int(fields.get("SEQUENCE", ("", "0"))[1]),
                fields.get("DTSTAMP", ("", ""))[1])
    kind = _kind(uid, fields)
    if fields.get("STATUS", ("", ""))[1].upper() == "CANCELLED" or not kind:
        return uid, revision, None
    start = _timestamp(fields["DTSTART"])
    if "DTEND" in fields:
        end = _timestamp(fields["DTEND"])
    elif "DURATION" in fields:
        end = start + _duration(fields["DURATION"][1])
    else:
        raise KeyError("DTEND")
    if end <= start:
        raise ValueError("事件结束时间早于或等于开始时间")
    title = fields["SUMMARY"][1]
    title = re.sub(r"\\([nN,;\\])", lambda m: " " if m[1].lower() == "n" else m[1], title)
    return uid, revision, Event(uid, title, kind, start, end)


def parse_events(raw: bytes) -> List[Event]:
    # Unfold bytes before decoding: an ICS generator can fold inside a UTF-8 character.
    lines = re.sub(rb"\r?\n[ \t]", b"", raw).decode("utf-8-sig").splitlines()
    stack = []
    seen_calendar = False
    version = None
    revisions = {}
    fields = {}
    for line in lines:
        if not line:
            continue
        header, colon, value = _split_line(line)
        key, _, params = header.partition(";")
        key = key.upper()
        if not colon:
            raise ValueError("赛历属性缺少分隔符")
        if key == "BEGIN":
            component = value.upper()
            if not stack:
                if seen_calendar or component != "VCALENDAR":
                    raise ValueError("无效的赛历开头")
                seen_calendar = True
            if component == "VEVENT":
                if stack != ["VCALENDAR"]:
                    raise ValueError("无效的事件层级")
                fields = {}
            stack.append(component)
        elif key == "END":
            if not stack or stack.pop() != value.upper():
                raise ValueError("赛历结构不完整")
            if value.upper() == "VEVENT":
                try:
                    uid, revision, event = _event(fields)
                except KeyError as exc:
                    raise ValueError(f"事件缺少 {exc.args[0]}") from exc
                if uid not in revisions or revision >= revisions[uid][0]:
                    revisions[uid] = (revision, event)
        elif not stack:
            raise ValueError("赛历包含无效内容")
        elif stack == ["VCALENDAR"] and key == "VERSION":
            version = value
        elif stack == ["VCALENDAR", "VEVENT"]:
            if key == "CATEGORIES" and key in fields:
                fields[key] = (params, fields[key][1] + "," + value)
            else:
                fields[key] = (params, value)
    if not seen_calendar or stack:
        raise ValueError("赛历下载不完整")
    if version != "2.0":
        raise ValueError("赛历缺少有效的 VERSION:2.0")
    return sorted((e for _, e in revisions.values() if e), key=lambda e: (e.start, e.uid))


def _save_snapshot(cache, raw):
    cache.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=cache.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(raw)
            output.flush()
            os.replace(temp, cache)
        finally:
            temp.unlink(missing_ok=True)


def fetch_events(url: str, cache: Path, note: Callable[[str], None], *, allow_cached=True) -> List[Event]:
    cache = Path(cache)
    try:
        request = Request(url, headers={"User-Agent": "F1-Recorder/1"})
        with urlopen(request, timeout=10) as response:
            raw = response.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("赛历文件过大")
        events = parse_events(raw)
    except (OSError, HTTPException, ValueError) as exc:
        if not allow_cached:
            raise RuntimeError("无法更新赛历") from exc
        try:
            events = parse_events(cache.read_bytes())
        except (OSError, ValueError) as cache_exc:
            raise RuntimeError("无法更新赛历，且无可用的本地缓存") from cache_exc
        note(f"赛历更新失败（{type(exc).__name__}），使用上次保存的赛历。")
        return events
    try:
        _save_snapshot(cache, raw)
    except OSError:
        note("已读取新赛历，但无法写入本地缓存。")
    return events

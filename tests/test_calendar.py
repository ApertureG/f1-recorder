import io
import tempfile
import unittest
from datetime import datetime, timezone
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch

from race_calendar import fetch_events, parse_events


def event(uid, category="排位赛", start="20261128T180000Z", end="20261128T190000Z",
          sequence=2026, title="F1: 排位赛 (卡塔尔大奖赛)"):
    return "\r\n".join([
        "BEGIN:VEVENT", f"UID:{uid}", f"SUMMARY:{title}", f"CATEGORIES:{category},F1",
        f"DTSTART:{start}", f"DTEND:{end}", f"SEQUENCE:{sequence}",
        "BEGIN:VALARM", "TRIGGER:-PT30M", "DESCRIPTION:30 minutes", "END:VALARM",
        "END:VEVENT",
    ])


def calendar(*events):
    return "\r\n".join(("BEGIN:VCALENDAR", "VERSION:2.0", *events, "END:VCALENDAR")).encode()


class CalendarTests(unittest.TestCase):
    def test_provider_types_folded_utf8_and_midnight(self):
        base = "http://2026.f1calendar.com/#GP21_2026_"
        sessions = [("sprintQualifying", "冲刺排位赛"), ("sprint", "冲刺赛"),
                    ("practice1", "练习赛"), ("qualifying", "排位赛")]
        items = [event(base + kind, category) for kind, category in sessions]
        items.append(event(base + "gp", "大奖赛", start="20261129T160000Z", end="20261129T180000Z",
                           title="F1: 大奖赛 (卡塔尔大奖赛)"))
        raw = calendar(*items)
        char = "卡".encode()
        folded = raw.replace(char, char[:1] + b"\r\n " + char[1:])
        events = parse_events(folded)
        self.assertCountEqual([e.kind for e in events], ["qualifying", "sprint", "gp"])
        race = events[-1]
        self.assertEqual(race.title, "F1: 大奖赛 (卡塔尔大奖赛)")
        # The race is midnight in Shanghai. Preroll is the previous local day.
        self.assertEqual(race.start - 900, datetime(2026, 11, 29, 15, 45, tzinfo=timezone.utc).timestamp())
        self.assertEqual(race.end - race.start, 7200)

    def test_exact_categories_and_named_time_zone(self):
        eligible = event("other", "冲刺赛").replace(
            "DTSTART:20261128T180000Z", "DTSTART;TZID=Asia/Shanghai:20261129T020000")
        raw = calendar(eligible, event("sq", "冲刺排位赛"), event("p", "自由练习赛"))
        events = parse_events(raw)
        self.assertEqual([e.uid for e in events], ["other"])
        self.assertEqual(events[0].start, datetime(2026, 11, 28, 18, tzinfo=timezone.utc).timestamp())

    def test_revisions_reschedule_cancellation_and_removal(self):
        initial = calendar(event("a"), event("b"), event("c"))
        newer = event("a", start="20261128T183000Z", sequence=2027)
        cancelled = "BEGIN:VEVENT\r\nUID:b\r\nSTATUS:CANCELLED\r\nSEQUENCE:2027\r\nEND:VEVENT"
        new = calendar(newer, event("a"), cancelled, event("b"))
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp) / "calendar.ics"
            with patch("race_calendar.urlopen", side_effect=[io.BytesIO(initial), io.BytesIO(new)]):
                self.assertEqual(len(fetch_events("https://example.org/", cache, self.fail)), 3)
                updated = fetch_events("https://example.org/", cache, self.fail)
            self.assertEqual([e.uid for e in updated], ["a"])
            self.assertEqual(updated[0].start, datetime(2026, 11, 28, 18, 30, tzinfo=timezone.utc).timestamp())
            self.assertEqual(cache.read_bytes(), new)
            with patch("race_calendar.urlopen", return_value=io.BytesIO(calendar())):
                self.assertEqual(fetch_events("https://example.org/", cache, self.fail), [])

    def test_partial_download_preserves_snapshot_and_outage_uses_cache(self):
        raw = calendar(event("a"))
        broken = raw.replace(b"DTEND:20261128T190000Z", b"DTEND:invalid")
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp) / "nested" / "calendar.ics"
            responses = [io.BytesIO(raw), io.BytesIO(raw[:-8]), io.BytesIO(broken),
                         IncompleteRead(b""), OSError("offline")]
            notes = []
            with patch("race_calendar.urlopen", side_effect=responses):
                for _ in responses:
                    self.assertEqual([e.uid for e in fetch_events("https://example.org/", cache, notes.append)], ["a"])
                    self.assertEqual(cache.read_bytes(), raw)
            self.assertEqual(len(notes), 4)
            with patch("race_calendar.urlopen", side_effect=OSError("offline")):
                with self.assertRaises(RuntimeError):
                    fetch_events("https://example.org/", Path(temp) / "missing", self.fail)

    def test_quoted_colons_multiple_categories_and_duration(self):
        ev = "\r\n".join([
            "BEGIN:VEVENT",
            "UID:custom-1",
            'SUMMARY;ALTREP="https://example.org/f1:race":F1: 排位赛 (测试)',
            "CATEGORIES:F1",
            "CATEGORIES:排位赛",
            'DTSTART;X-NOTE="a;b:c";TZID="Asia/Shanghai":20261129T020000',
            "DURATION:PT1H30M",
            "END:VEVENT",
        ])
        events = parse_events(calendar(ev))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].title, "F1: 排位赛 (测试)")
        self.assertEqual(events[0].kind, "qualifying")
        self.assertEqual(events[0].start, datetime(2026, 11, 28, 18, tzinfo=timezone.utc).timestamp())
        self.assertEqual(events[0].end - events[0].start, 5400)


if __name__ == "__main__":
    unittest.main()

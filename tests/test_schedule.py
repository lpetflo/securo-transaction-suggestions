"""Cron, processing window and schedule validation tests (stdlib unittest)."""
from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from suggestions import schedule as sched


def utc(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class CronParserTests(unittest.TestCase):
    def test_basic_fields_and_syntax_forms(self):
        cron = sched.parse_cron("*/15 9-17 * * 1-5")
        self.assertEqual(cron.minutes, (0, 15, 30, 45))
        self.assertEqual(cron.hours, tuple(range(9, 18)))
        self.assertEqual(cron.weekdays, (1, 2, 3, 4, 5))
        self.assertEqual(sched.parse_cron("5/20 * * * *").minutes, (5, 25, 45))
        self.assertEqual(sched.parse_cron("1,3,5 * * * *").minutes, (1, 3, 5))
        self.assertEqual(sched.parse_cron("0 0 1,15 * *").days, (1, 15))
        self.assertEqual(sched.parse_cron("0 0 * JAN-DEC *").months, tuple(range(1, 13)))
        self.assertEqual(sched.parse_cron("0 0 * jan,Feb *").months, (1, 2))
        self.assertEqual(sched.parse_cron("0 0 * * SUN,7").weekdays, (0,))
        self.assertEqual(sched.parse_cron("  0\t2  * * * ").hours, (2,))
        self.assertEqual(sched.parse_cron("* * * * 0-7").weekdays, tuple(range(0, 7)))

    def test_invalid_expressions_are_refused(self):
        for text in [
            "", "0 2 * *", "0 0 2 * * *", "@daily", "@hourly", "0 0 * * L", "0 0 * * 5#2",
            "60 * * * *", "* 24 * * *", "*/0 * * * *", "*/x * * * *", "5-1 * * * *",
            "0 0 0 * *", "0 0 * 13 *", "0 0 * * 8", "0 0 * * MONDAY", "a * * * *", "1,,2 * * * *",
        ]:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    sched.parse_cron(text)
        with self.assertRaises(ValueError):
            sched.parse_cron("0 " * 100 + "*")
        with self.assertRaises(ValueError):
            sched.parse_cron(None)

    def test_day_of_month_and_weekday_follow_the_or_rule(self):
        both = sched.parse_cron("0 0 13 * 5")
        # 13 January 2026 is a Tuesday; 2 January 2026 is a Friday; 20 January is neither.
        self.assertTrue(both.matches(datetime(2026, 1, 13, 0, 0)))
        self.assertTrue(both.matches(datetime(2026, 1, 2, 0, 0)))
        self.assertFalse(both.matches(datetime(2026, 1, 20, 0, 0)))
        dom_only = sched.parse_cron("0 0 13 * *")
        self.assertTrue(dom_only.matches(datetime(2026, 1, 13, 0, 0)))
        self.assertFalse(dom_only.matches(datetime(2026, 1, 2, 0, 0)))
        dow_only = sched.parse_cron("0 0 * * 5")
        self.assertTrue(dow_only.matches(datetime(2026, 1, 2, 0, 0)))
        self.assertFalse(dow_only.matches(datetime(2026, 1, 13, 0, 0)))

    def test_next_and_latest_across_month_leap_year_and_year_end(self):
        tz = timezone.utc
        end_of_year = sched.parse_cron("30 23 31 12 *")
        self.assertEqual(
            sched.iso_z(end_of_year.next_after(utc("2026-12-31T23:00:00Z"), tz)),
            "2026-12-31T23:30:00Z",
        )
        self.assertEqual(
            sched.iso_z(end_of_year.next_after(utc("2026-12-31T23:30:00Z"), tz)),
            "2027-12-31T23:30:00Z",
        )
        leap = sched.parse_cron("0 0 29 2 *")
        self.assertEqual(sched.iso_z(leap.next_after(utc("2026-12-19T00:00:00Z"), tz)), "2028-02-29T00:00:00Z")
        self.assertEqual(sched.iso_z(leap.latest_on_or_before(utc("2028-03-01T00:00:00Z"), tz)), "2028-02-29T00:00:00Z")
        # Strictly after: an occurrence at the given instant is not returned again.
        every_minute = sched.parse_cron("* * * * *")
        self.assertEqual(
            sched.iso_z(every_minute.next_after(utc("2026-12-19T12:00:00Z"), tz)),
            "2026-12-19T12:01:00Z",
        )
        self.assertEqual(
            sched.iso_z(every_minute.latest_on_or_before(utc("2026-12-19T12:00:30Z"), tz)),
            "2026-12-19T12:00:00Z",
        )

    def test_timezone_arithmetic_uses_wall_time(self):
        berlin = ZoneInfo("Europe/Berlin")
        cron = sched.parse_cron("0 2 * * *")
        # 02:00 in Berlin in December is 01:00 UTC.
        self.assertEqual(
            sched.iso_z(cron.next_after(utc("2026-12-19T12:00:00Z"), berlin)),
            "2026-12-20T01:00:00Z",
        )
        # In summer (CEST, UTC+2) it is 00:00 UTC.
        self.assertEqual(
            sched.iso_z(cron.next_after(utc("2026-07-01T12:00:00Z"), berlin)),
            "2026-07-02T00:00:00Z",
        )

    def test_spring_forward_skips_a_missing_local_time(self):
        ny = ZoneInfo("America/New_York")
        cron = sched.parse_cron("30 2 * * *")
        # 2026-03-07 02:30 EST = 07:30Z; 2026-03-08 02:30 does not exist.
        first = cron.next_after(utc("2026-03-07T00:00:00Z"), ny)
        self.assertEqual(sched.iso_z(first), "2026-03-07T07:30:00Z")
        self.assertEqual(sched.iso_z(cron.next_after(first, ny)), "2026-03-09T06:30:00Z")
        # 03:30 on the transition day still exists (EDT, 07:30Z).
        self.assertEqual(
            sched.iso_z(sched.parse_cron("30 3 * * *").next_after(utc("2026-03-08T00:00:00Z"), ny)),
            "2026-03-08T07:30:00Z",
        )

    def test_fall_back_ambiguous_time_fires_once(self):
        ny = ZoneInfo("America/New_York")
        cron = sched.parse_cron("30 1 * * *")
        # 01:30 happens twice on 2026-11-01: 05:30Z (EDT) and 06:30Z (EST).
        first = cron.next_after(utc("2026-11-01T00:00:00Z"), ny)
        self.assertEqual(sched.iso_z(first), "2026-11-01T05:30:00Z")
        self.assertEqual(sched.iso_z(cron.next_after(first, ny)), "2026-11-02T06:30:00Z")
        self.assertEqual(sched.iso_z(cron.latest_on_or_before(utc("2026-11-01T06:45:00Z"), ny)), "2026-11-01T05:30:00Z")


class WindowTests(unittest.TestCase):
    def test_daytime_window_boundaries(self):
        self.assertTrue(sched.window_contains(datetime(2026, 12, 19, 9, 0), "09:00", "17:00"))
        self.assertTrue(sched.window_contains(datetime(2026, 12, 19, 16, 59), "09:00", "17:00"))
        self.assertFalse(sched.window_contains(datetime(2026, 12, 19, 8, 59), "09:00", "17:00"))
        self.assertFalse(sched.window_contains(datetime(2026, 12, 19, 17, 0), "09:00", "17:00"))
        self.assertFalse(sched.window_contains(datetime(2026, 12, 19, 12, 0), "09:00", "09:00"))

    def test_overnight_window_is_open_after_midnight_and_before_start(self):
        for moment in [datetime(2026, 12, 19, 22, 0), datetime(2026, 12, 19, 23, 30), datetime(2026, 12, 20, 0, 0),
                       datetime(2026, 12, 20, 3, 0), datetime(2026, 12, 20, 5, 59)]:
            self.assertTrue(sched.window_contains(moment, "22:00", "06:00"), moment)
        for moment in [datetime(2026, 12, 19, 21, 59), datetime(2026, 12, 20, 6, 0), datetime(2026, 12, 20, 12, 0)]:
            self.assertFalse(sched.window_contains(moment, "22:00", "06:00"), moment)

    def test_opening_instant_of_an_overnight_window_after_midnight_is_the_previous_day(self):
        tz = timezone.utc
        local = datetime(2026, 12, 20, 3, 0, tzinfo=timezone.utc)
        opening = sched.window_opening_utc(local, tz, "22:00", "06:00")
        self.assertEqual(sched.iso_z(opening), "2026-12-19T22:00:00Z")
        self.assertIsNone(sched.window_opening_utc(datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc), tz, "22:00", "06:00"))
        self.assertEqual(
            sched.iso_z(sched.next_window_open(utc("2026-12-20T03:00:00Z"), tz, "22:00", "06:00")),
            "2026-12-20T22:00:00Z",
        )
        self.assertEqual(
            sched.iso_z(sched.next_window_open(utc("2026-12-20T06:00:00Z"), tz, "22:00", "06:00")),
            "2026-12-20T22:00:00Z",
        )
        self.assertEqual(
            sched.iso_z(sched.next_window_open(utc("2026-12-20T22:00:00Z"), tz, "22:00", "06:00")),
            "2026-12-21T22:00:00Z",
        )

    def test_cron_inside_window_skips_occurrences_outside(self):
        tz = timezone.utc
        cron = sched.parse_cron("0 * * * *")
        self.assertEqual(
            sched.iso_z(sched.next_cron_in_window(cron, utc("2026-12-19T08:30:00Z"), tz, "09:00", "17:00")),
            "2026-12-19T09:00:00Z",
        )
        self.assertEqual(
            sched.iso_z(sched.next_cron_in_window(cron, utc("2026-12-19T17:30:00Z"), tz, "09:00", "17:00")),
            "2026-12-20T09:00:00Z",
        )
        overnight = sched.parse_cron("30 23 * * *")
        self.assertEqual(
            sched.iso_z(sched.next_cron_in_window(overnight, utc("2026-12-19T12:00:00Z"), tz, "22:00", "06:00")),
            "2026-12-19T23:30:00Z",
        )


class ScheduleDocumentTests(unittest.TestCase):
    def test_normalize_fills_defaults_and_drops_unknown_keys(self):
        self.assertEqual(
            sched.normalize_schedule({}),
            {"enabled": True, "cron": "0 2 * * *", "window_enabled": False,
             "window_start": "22:00", "window_end": "06:00"},
        )
        self.assertEqual(
            sched.normalize_schedule({"cron": "  */10  8-18 * * 1-5 ", "enabled": "no", "extra": 1}),
            {"enabled": True, "cron": "*/10 8-18 * * 1-5", "window_enabled": False,
             "window_start": "22:00", "window_end": "06:00"},
        )
        self.assertEqual(sched.normalize_schedule({"enabled": False, "cron": ""})["enabled"], False)
        self.assertEqual(sched.normalize_schedule({"window_start": ""})["window_start"], "")
        long_cron = "0 " * 80
        self.assertLessEqual(len(sched.normalize_schedule({"cron": long_cron})["cron"]), 120)

    def test_validate_reports_problem_codes(self):
        def check(raw, code):
            schedule = sched.normalize_schedule(raw)
            self.assertEqual(sched.validate_schedule(schedule), code, raw)

        check({}, None)
        check({"cron": ""}, "needs_trigger")
        check({"cron": "", "enabled": False}, None)
        check({"cron": ""}, "needs_trigger")
        check({"cron": "bad"}, "invalid_cron")
        check({"cron": "0 2 * *", "window_enabled": True}, "invalid_cron")
        check({"cron": "0 2 * * *", "window_enabled": True, "window_start": "9:00", "window_end": "17:00"}, "invalid_window")
        check({"cron": "0 2 * * *", "window_enabled": True, "window_start": "22:00", "window_end": "22:00"}, "invalid_window")
        check({"cron": "", "window_enabled": True, "window_start": "22:00", "window_end": "06:00"}, None)
        check({"cron": "", "window_enabled": True, "window_start": "", "window_end": "06:00"}, "invalid_window")

    def test_fingerprint_tracks_review_affecting_schedule_fields(self):
        base = sched.normalize_schedule({})
        self.assertEqual(sched.schedule_fingerprint(base), sched.schedule_fingerprint(dict(base)))
        for change in [
            {"enabled": False}, {"cron": "0 3 * * *"}, {"window_enabled": True},
            {"window_start": "23:00"}, {"window_end": "07:00"},
        ]:
            changed = dict(base, **change)
            self.assertNotEqual(sched.schedule_fingerprint(base), sched.schedule_fingerprint(changed), change)

    def test_preview_next_runs_for_each_mode(self):
        now = utc("2026-12-19T12:00:00Z")
        cron_only = sched.normalize_schedule({"cron": "0 2 * * *"})
        runs = sched.next_runs(cron_only, "Europe/Berlin", now, 2)
        self.assertEqual([r["at"] for r in runs], ["2026-12-20T01:00:00Z", "2026-12-21T01:00:00Z"])
        self.assertEqual(runs[0]["local"], "2026-12-20 02:00")
        self.assertEqual(runs[0]["kind"], "cron")

        cron_window = sched.normalize_schedule({
            "cron": "0 * * * *", "window_enabled": True, "window_start": "09:00", "window_end": "17:00",
        })
        runs = sched.next_runs(cron_window, "UTC", utc("2026-12-19T17:30:00Z"), 2)
        self.assertEqual([r["at"] for r in runs], ["2026-12-20T09:00:00Z", "2026-12-20T10:00:00Z"])

        window_only = sched.normalize_schedule({
            "cron": "", "window_enabled": True, "window_start": "22:00", "window_end": "06:00",
        })
        outside = sched.next_runs(window_only, "UTC", now, 2)
        self.assertEqual([r["at"] for r in outside], ["2026-12-19T22:00:00Z", "2026-12-20T22:00:00Z"])
        self.assertEqual(outside[0]["kind"], "window")
        inside = sched.next_runs(window_only, "UTC", utc("2026-12-19T23:30:00Z"), 2)
        self.assertEqual([r["at"] for r in inside], ["2026-12-19T23:30:00Z", "2026-12-20T22:00:00Z"])

        disabled = dict(cron_only, enabled=False)
        self.assertEqual(sched.next_runs(disabled, "UTC", now), [])


if __name__ == "__main__":
    unittest.main()

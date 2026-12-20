"""Offline tests: run with `python -m unittest discover -s tests -v` from the project folder.

No network. iCloud events are built from iCalendar text; Google is replaced by an
in-memory fake that mimics the parts of events.list/insert/update/delete this script uses.
"""

import itertools
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sync  # noqa: E402
from icalendar import Calendar  # noqa: E402

TZ = ZoneInfo("America/Detroit")


def comps(ics: str) -> list:
    cal = Calendar.from_ical(ics)
    return [c for c in cal.walk() if c.name == "VEVENT"]


class FakeEvents:
    def __init__(self, store):
        self.store = store  # id -> event dict
        self._ids = itertools.count(1)
        self.calls = []

    def list(self, calendarId, timeMin, timeMax, privateExtendedProperty, **kw):
        tag_key, tag_val = privateExtendedProperty.split("=", 1)
        items = [
            ev for ev in self.store.values()
            if ev.get("extendedProperties", {}).get("private", {}).get(tag_key) == tag_val
        ]
        return _Exec({"items": items})

    def insert(self, calendarId, body, sendUpdates):
        eid = f"copy{next(self._ids)}"
        ev = dict(body, id=eid)
        self.store[eid] = ev
        self.calls.append(("insert", eid))
        return _Exec(ev)

    def update(self, calendarId, eventId, body, sendUpdates):
        self.store[eventId] = dict(body, id=eventId)
        self.calls.append(("update", eventId))
        return _Exec(self.store[eventId])

    def delete(self, calendarId, eventId, sendUpdates):
        self.store.pop(eventId)
        self.calls.append(("delete", eventId))
        return _Exec({})


class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class FakeService:
    def __init__(self):
        self.store = {}
        self._events = FakeEvents(self.store)

    def events(self):
        return self._events


ONE_OFF = """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:dentist-1
DTSTART;TZID=America/Detroit:20260301T090000
DTEND;TZID=America/Detroit:20260301T100000
SUMMARY:Dentist
LOCATION:Main St
DESCRIPTION:Bring insurance card
BEGIN:VALARM
TRIGGER:-PT30M
ACTION:DISPLAY
END:VALARM
END:VEVENT
END:VCALENDAR"""

ALL_DAY = """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:trip-1
DTSTART;VALUE=DATE:20260310
DTEND;VALUE=DATE:20260313
SUMMARY:Trip
END:VEVENT
END:VCALENDAR"""

CANCELLED = """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:gone-1
DTSTART;TZID=America/Detroit:20260302T090000
DTEND;TZID=America/Detroit:20260302T100000
SUMMARY:Cancelled thing
STATUS:CANCELLED
END:VEVENT
END:VCALENDAR"""

# Weekly repeat, expanded by the server into occurrences; the third one was moved.
WEEKLY_EXPANDED = """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:soccer-1
DTSTART;TZID=America/Detroit:20260303T170000
DTEND;TZID=America/Detroit:20260303T180000
SUMMARY:Soccer
END:VEVENT
BEGIN:VEVENT
UID:soccer-1
DTSTART;TZID=America/Detroit:20260310T170000
DTEND;TZID=America/Detroit:20260310T180000
SUMMARY:Soccer
END:VEVENT
BEGIN:VEVENT
UID:soccer-1
RECURRENCE-ID;TZID=America/Detroit:20260317T170000
DTSTART;TZID=America/Detroit:20260317T183000
DTEND;TZID=America/Detroit:20260317T193000
SUMMARY:Soccer (moved)
END:VEVENT
END:VCALENDAR"""


class ConversionTests(unittest.TestCase):
    def test_timed_event_copies_fields_and_drops_alarm(self):
        body = sync.to_google_body(comps(ONE_OFF)[0], TZ)
        self.assertEqual(body["summary"], "Dentist")
        self.assertEqual(body["location"], "Main St")
        self.assertEqual(body["description"], "Bring insurance card")
        self.assertEqual(body["start"]["dateTime"], "2026-03-01T09:00:00-05:00")
        self.assertEqual(body["end"]["dateTime"], "2026-03-01T10:00:00-05:00")
        self.assertEqual(body["reminders"], {"useDefault": False, "overrides": []})
        self.assertNotIn("attendees", body)

    def test_all_day_event_uses_date_fields(self):
        body = sync.to_google_body(comps(ALL_DAY)[0], TZ)
        self.assertEqual(body["start"], {"date": "2026-03-10"})
        self.assertEqual(body["end"], {"date": "2026-03-13"})

    def test_cancelled_event_is_skipped(self):
        self.assertIsNone(sync.to_google_body(comps(CANCELLED)[0], TZ))

    def test_moved_occurrence_gets_its_own_key(self):
        desired = sync.desired_copies(comps(WEEKLY_EXPANDED), TZ)
        self.assertEqual(len(desired), 3)

    def test_key_is_stable_and_google_safe(self):
        a = sync.occurrence_key(comps(ONE_OFF)[0])
        b = sync.occurrence_key(comps(ONE_OFF)[0])
        self.assertEqual(a, b)
        self.assertRegex(a, r"^[0-9a-f]{40}$")  # lowercase; valid as a Google id if ever used

    def test_hash_changes_when_content_changes(self):
        edited = ONE_OFF.replace("SUMMARY:Dentist", "SUMMARY:Dentist (rescheduled)")
        h1 = sync.to_google_body(comps(ONE_OFF)[0], TZ)["extendedProperties"]["private"]["icloudHash"]
        h2 = sync.to_google_body(comps(edited)[0], TZ)["extendedProperties"]["private"]["icloudHash"]
        self.assertNotEqual(h1, h2)


class PlanTests(unittest.TestCase):
    def test_plan_add_update_delete_unchanged(self):
        desired = sync.desired_copies(comps(ONE_OFF) + comps(ALL_DAY), TZ)
        dentist_key = sync.occurrence_key(comps(ONE_OFF)[0])
        existing = {
            dentist_key: {"id": "d1", "summary": "Dentist",
                          "extendedProperties": {"private": {"icloudSync": "1", "icloudKey": dentist_key,
                                                             "icloudHash": "stale"}}},
            "removed-key": {"id": "x1", "summary": "Old",
                            "extendedProperties": {"private": {"icloudSync": "1", "icloudKey": "removed-key",
                                                               "icloudHash": "h"}}},
        }
        creates, updates, deletes, unchanged = sync.plan(desired, existing, [])
        self.assertEqual([c["summary"] for c in creates], ["Trip"])
        self.assertEqual([eid for eid, _ in updates], ["d1"])
        self.assertEqual([d["id"] for d in deletes], ["x1"])
        self.assertEqual(unchanged, 0)


class SyncEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.cfg = sync.Config(
            icloud_user="user@example.com", icloud_password="pw", icloud_calendar="Family",
            google_calendar_id="cal@group.calendar.google.com", client_secret=Path("/nope"),
            token_file=Path("/nope"), tz=TZ, past_days=30, future_days=365, run_at="03:30", max_deletes=25,
        )
        self.service = FakeService()
        self.icloud = []

    def run_sync(self, dry_run=False):
        with mock.patch.object(sync, "fetch_icloud_events", side_effect=lambda cfg, s, e: self.icloud), \
                mock.patch.object(sync, "google_service", return_value=self.service):
            return sync.sync(self.cfg, dry_run=dry_run)

    def titles(self):
        return sorted(ev["summary"] for ev in self.service.store.values())

    def test_first_run_adds_everything(self):
        self.icloud = comps(ONE_OFF) + comps(ALL_DAY) + comps(WEEKLY_EXPANDED)
        s = self.run_sync()
        self.assertEqual(s["added"], 5)
        self.assertEqual(self.titles(), ["Dentist", "Soccer", "Soccer", "Soccer (moved)", "Trip"])

    def test_second_run_is_a_no_op(self):
        self.icloud = comps(ONE_OFF) + comps(ALL_DAY)
        self.run_sync()
        self.service.events().calls.clear()
        s = self.run_sync()
        self.assertEqual((s["added"], s["updated"], s["deleted"]), (0, 0, 0))
        self.assertEqual(s["unchanged"], 2)
        self.assertEqual(self.service.events().calls, [])

    def test_edit_updates_copy_and_removal_deletes_it(self):
        self.icloud = comps(ONE_OFF) + comps(ALL_DAY)
        self.run_sync()
        self.icloud = comps(ONE_OFF.replace("Dentist", "Dentist moved"))
        s = self.run_sync()
        self.assertEqual((s["updated"], s["deleted"]), (1, 1))
        self.assertEqual(self.titles(), ["Dentist moved"])

    def test_empty_icloud_answer_never_deletes(self):
        self.icloud = comps(ONE_OFF) + comps(ALL_DAY)
        self.run_sync()
        self.icloud = []
        s = self.run_sync()
        self.assertEqual(s["deleted"], 0)
        self.assertEqual(len(self.service.store), 2)

    def test_delete_cap_blocks_mass_deletes(self):
        many = "\n".join(
            f"BEGIN:VEVENT\nUID:e{i}\nDTSTART;TZID=America/Detroit:20260401T090000\n"
            f"DTEND;TZID=America/Detroit:20260401T100000\nSUMMARY:E{i}\nEND:VEVENT"
            for i in range(30)
        )
        self.icloud = comps("BEGIN:VCALENDAR\n" + many + "\nEND:VCALENDAR")
        self.run_sync()
        self.cfg.max_deletes = 5
        self.icloud = comps(ONE_OFF)  # 30 copies would go; cap is 5
        s = self.run_sync()
        self.assertEqual(s["deleted"], 0)
        self.assertEqual(len(self.service.store), 30 + 1)

    def test_duplicate_copies_from_interrupted_run_are_removed(self):
        self.icloud = comps(ONE_OFF)
        self.run_sync()
        original = next(iter(self.service.store.values()))
        twin = dict(original, id="twin")
        self.service.store["twin"] = twin
        s = self.run_sync()
        self.assertEqual(s["deleted"], 1)
        self.assertEqual(len(self.service.store), 1)

    def test_dry_run_writes_nothing(self):
        self.icloud = comps(ONE_OFF) + comps(ALL_DAY)
        s = self.run_sync(dry_run=True)
        self.assertEqual(s["added"], 2)
        self.assertEqual(self.service.store, {})


class ScheduleTests(unittest.TestCase):
    def test_next_run_later_today(self):
        now = datetime(2026, 12, 20, 1, 0, tzinfo=TZ)
        self.assertEqual(sync.next_run_after(now, "03:30"), datetime(2026, 12, 20, 3, 30, tzinfo=TZ))

    def test_next_run_rolls_to_tomorrow(self):
        now = datetime(2026, 12, 20, 4, 0, tzinfo=TZ)
        self.assertEqual(sync.next_run_after(now, "03:30"), datetime(2026, 12, 21, 3, 30, tzinfo=TZ))


if __name__ == "__main__":
    unittest.main()

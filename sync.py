#!/usr/bin/env python3
"""One-way sync: an iCloud (CalDAV) calendar -> its own Google calendar.

Modes:
  list                 Print the calendar names iCloud shows for this Apple ID.
  auth                 One-time Google sign-in (prints a URL; listens on port 8765).
  once [--dry-run]     Run one sync pass and exit.
  loop                 Sync once at start, then once a day at RUN_AT (container default).

Only events this script created are ever updated or deleted. Each copy carries a
private Google "extended property" tag, so anything else on the target calendar is
left alone.
"""

import argparse
import hashlib
import html
import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

ICLOUD_URL = "https://caldav.icloud.com/"
GOOGLE_SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
TAG_KEY = "icloudSync"        # marks a copy as ours
KEY_PROP = "icloudKey"        # stable id of the iCloud occurrence
HASH_PROP = "icloudHash"      # hash of the copied content, to detect changes
UID_PROP = "icloudUid"        # hash of the iCloud UID; stays the same when an event moves
GOOGLE_RETRIES = 5            # per Google call, with backoff, for rate limits and outages
RETRY_MINUTES = 15            # wait before repeating a failed daily sync
MAX_SYNC_RETRIES = 3          # then wait for the next scheduled time
AUTH_PORT = 8765
STATUS_PORT = int(os.environ.get("STATUS_PORT", "8080"))  # read-only status page; 0 turns it off

log = logging.getLogger("icloud-gcal-sync")

# Shared between the sync loop and the status page. Holds no secrets: no account names,
# calendar IDs or passwords.
_status_lock = threading.Lock()
STATUS: dict = {
    "running": False,
    "last_run": None,      # ISO time the last sync started
    "last_finished": None,  # ISO time it finished
    "last_result": None,    # "ok", "error", or None before the first run
    "summary": None,        # counts from the last sync
    "error": None,          # short message from the last failure
    "failures": 0,          # failed runs in a row
    "next_run": None,       # ISO time of the next attempt
    "events": [],           # copies in the Google calendar from the last sync (shown on the page only)
    "events_total": 0,
}

EVENT_ROWS_MAX = 200  # the status page lists at most this many copies


def _set_status(**changes) -> None:
    with _status_lock:
        STATUS.update(changes)


def status_snapshot() -> dict:
    with _status_lock:
        return dict(STATUS, summary=dict(STATUS["summary"]) if STATUS["summary"] else None)


# --------------------------------------------------------------------------- config

@dataclass
class Config:
    icloud_user: str
    icloud_password: str
    icloud_calendar: str
    google_calendar_id: str
    client_secret: Path
    token_file: Path
    tz: ZoneInfo
    past_days: int
    future_days: int
    run_at: str
    max_deletes: int
    service_account: Path = Path("/nope")  # robot key; preferred when present


def load_config() -> Config:
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    pw_file = Path(os.environ.get("ICLOUD_APP_PASSWORD_FILE", data_dir / "icloud_app_password"))
    tz_name = os.environ.get("TZ", "UTC")
    cfg = Config(
        icloud_user=os.environ.get("ICLOUD_USER", ""),
        icloud_password=pw_file.read_text().strip() if pw_file.exists() else "",
        icloud_calendar=os.environ.get("ICLOUD_CALENDAR", "Calendar"),
        google_calendar_id=os.environ.get("GOOGLE_CALENDAR_ID", ""),
        client_secret=Path(os.environ.get("GOOGLE_CLIENT_SECRET", data_dir / "client_secret.json")),
        token_file=Path(os.environ.get("GOOGLE_TOKEN_FILE", data_dir / "google_token.json")),
        tz=ZoneInfo(tz_name),
        past_days=int(os.environ.get("PAST_DAYS", "30")),
        future_days=int(os.environ.get("FUTURE_DAYS", "365")),
        run_at=os.environ.get("RUN_AT", "03:30"),
        max_deletes=int(os.environ.get("MAX_DELETES", "25")),
        service_account=Path(os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", data_dir / "service_account.json")),
    )
    return cfg


def require(cfg: Config, *, google: bool = False) -> None:
    missing = []
    if not cfg.icloud_user:
        missing.append("ICLOUD_USER")
    if not cfg.icloud_password:
        missing.append("icloud_app_password file (ICLOUD_APP_PASSWORD_FILE)")
    if google and not cfg.google_calendar_id:
        missing.append("GOOGLE_CALENDAR_ID")
    if missing:
        sys.exit("Missing configuration: " + ", ".join(missing))


# --------------------------------------------------------------------------- iCloud

def icloud_calendar(cfg: Config):
    import caldav

    client = caldav.DAVClient(url=ICLOUD_URL, username=cfg.icloud_user, password=cfg.icloud_password)
    return client.principal().calendars()


def list_icloud_calendars(cfg: Config) -> None:
    for cal in icloud_calendar(cfg):
        print(cal.get_display_name())


def fetch_icloud_events(cfg: Config, start: datetime, end: datetime) -> list:
    """Return VEVENT components in [start, end). Repeating events come back expanded,
    one component per occurrence (server-side expansion)."""
    calendars = icloud_calendar(cfg)
    matches = [c for c in calendars if c.get_display_name() == cfg.icloud_calendar]
    if not matches:
        names = ", ".join(repr(c.get_display_name()) for c in calendars) or "(none)"
        raise RuntimeError(f"No iCloud calendar named {cfg.icloud_calendar!r}. Found: {names}")
    results = matches[0].search(start=start, end=end, event=True, server_expand=True, split_expanded=True)
    return [r.icalendar_component for r in results]


# --------------------------------------------------------------------------- conversion

def occurrence_key(comp) -> str:
    """Stable id for one occurrence: UID, plus RECURRENCE-ID for moved/overridden instances,
    plus DTSTART so each expanded occurrence of a repeating event is distinct."""
    uid = str(comp.get("UID", ""))
    rid = comp.get("RECURRENCE-ID")
    rid_text = rid.dt.isoformat() if rid is not None else ""
    start = comp.get("DTSTART")
    start_text = start.dt.isoformat() if start is not None else ""
    return hashlib.sha256(f"{uid}|{rid_text}|{start_text}".encode()).hexdigest()[:40]


def uid_hash(comp) -> str:
    return hashlib.sha256(str(comp.get("UID", "")).encode()).hexdigest()[:40]


def _aware(dt: datetime, tz: ZoneInfo) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=tz)


def to_google_body(comp, tz: ZoneInfo) -> dict | None:
    """Turn one iCloud VEVENT into a Google event body. Returns None to skip a
    cancelled event; raises if the event can't be read."""
    if str(comp.get("STATUS", "")).upper() == "CANCELLED":
        return None
    start_prop = comp.get("DTSTART")
    if start_prop is None:
        raise ValueError("event has no start time")
    s = start_prop.dt

    if comp.get("DTEND") is not None:
        e = comp.get("DTEND").dt
    elif comp.get("DURATION") is not None:
        e = s + comp.get("DURATION").dt
    else:
        e = s + timedelta(days=1) if not isinstance(s, datetime) else s

    if not isinstance(s, datetime):  # all-day: Google's end date is exclusive, like iCalendar's
        if e <= s:
            e = s + timedelta(days=1)
        start, end = {"date": s.isoformat()}, {"date": e.isoformat()}
    else:
        s = _aware(s, tz)
        e = _aware(e, tz)
        if e <= s:  # zero-length timed event: Google needs an end after the start
            e = s + timedelta(minutes=30)
        start, end = {"dateTime": s.isoformat()}, {"dateTime": e.isoformat()}

    content = {
        "summary": str(comp.get("SUMMARY", "(no title)")),
        "start": start,
        "end": end,
        # iPhone already alerts you; no reminders or invitee emails on the copy.
        "reminders": {"useDefault": False, "overrides": []},
    }
    if comp.get("DESCRIPTION"):
        content["description"] = str(comp.get("DESCRIPTION"))
    if comp.get("LOCATION"):
        content["location"] = str(comp.get("LOCATION"))

    digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    body = dict(content)
    body["extendedProperties"] = {"private": {
        TAG_KEY: "1", KEY_PROP: occurrence_key(comp), HASH_PROP: digest, UID_PROP: uid_hash(comp)}}
    return body


def desired_copies(components: list, tz: ZoneInfo) -> tuple[dict[str, dict], int]:
    """Return (key -> Google body, de-duplicated; number of events that couldn't be read)."""
    out: dict[str, dict] = {}
    unreadable = 0
    for comp in components:
        try:
            body = to_google_body(comp, tz)
        except Exception as exc:  # one bad event must not stop the rest
            unreadable += 1
            title = comp.get("SUMMARY", "(no title)") if comp is not None else "(empty event)"
            log.error("can't read iCloud event %s: %s", title, exc)
            continue
        if body is not None:
            out[_private(body, KEY_PROP)] = body
    return out, unreadable


# --------------------------------------------------------------------------- Google

def _private(ev: dict, prop: str) -> str | None:
    return ev.get("extendedProperties", {}).get("private", {}).get(prop)


def _status(exc: Exception) -> int | None:
    return getattr(getattr(exc, "resp", None), "status", None)


def add_copy(service, cal_id: str, body: dict) -> None:
    """Insert a copy under an id derived from its key, so adding it twice can't make two."""
    events = service.events()
    event_id = _private(body, KEY_PROP)
    try:
        events.insert(calendarId=cal_id, body=dict(body, id=event_id),
                      sendUpdates="none").execute(num_retries=GOOGLE_RETRIES)
        return
    except Exception as exc:
        if _status(exc) != 409:
            raise
    # The id is taken: added moments ago (lost reply, overlapping run) or deleted earlier.
    # "confirmed" brings a deleted copy back.
    try:
        events.update(calendarId=cal_id, eventId=event_id, body=dict(body, status="confirmed"),
                      sendUpdates="none").execute(num_retries=GOOGLE_RETRIES)
    except Exception as exc:
        if _status(exc) not in (404, 410):
            raise
        # Google won't revive that id, so let it choose a new one.
        events.insert(calendarId=cal_id, body=body, sendUpdates="none").execute(num_retries=GOOGLE_RETRIES)


def google_service(cfg: Config):
    from googleapiclient.discovery import build

    if cfg.service_account.exists():
        # Robot account: no sign-in, no expiry. The calendar must be shared with its email.
        from google.oauth2.service_account import Credentials as ServiceCredentials

        creds = ServiceCredentials.from_service_account_file(str(cfg.service_account), scopes=GOOGLE_SCOPES)
        return build("calendar", "v3", credentials=creds, cache_discovery=False)

    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not cfg.token_file.exists():
        sys.exit("Not signed in to Google yet. Run the 'auth' step first.")
    creds = Credentials.from_authorized_user_file(str(cfg.token_file), GOOGLE_SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            cfg.token_file.write_text(creds.to_json())
        else:
            sys.exit("Google sign-in expired or revoked. Run the 'auth' step again.")
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def existing_copies(service, cal_id: str, tmin: datetime, tmax: datetime) -> tuple[dict[str, dict], list[dict]]:
    """Return (key -> event, duplicate events) for copies made by this script in the window."""
    found: dict[str, dict] = {}
    dupes: list[dict] = []
    token = None
    while True:
        resp = service.events().list(
            calendarId=cal_id,
            timeMin=tmin.isoformat(),
            timeMax=tmax.isoformat(),
            privateExtendedProperty=f"{TAG_KEY}=1",
            singleEvents=False,
            showDeleted=False,
            maxResults=2500,
            pageToken=token,
        ).execute(num_retries=GOOGLE_RETRIES)
        for ev in resp.get("items", []):
            key = _private(ev, KEY_PROP)
            if not key:
                continue
            if key in found:
                dupes.append(ev)  # left over from an interrupted run; keep one copy
            else:
                found[key] = ev
        token = resp.get("nextPageToken")
        if not token:
            return found, dupes


# --------------------------------------------------------------------------- sync

def plan(desired: dict[str, dict], existing: dict[str, dict], dupes: list[dict]):
    creates, updates, deletes, unchanged = [], [], [], 0
    for key, body in desired.items():
        ev = existing.get(key)
        if ev is None:
            creates.append(body)
        elif any(_private(ev, p) != _private(body, p) for p in (HASH_PROP, UID_PROP)):
            # A missing UID_PROP means an older version made the copy; updating it adds the tag.
            updates.append((ev["id"], body))
        else:
            unchanged += 1
    deletes = [ev for key, ev in existing.items() if key not in desired] + dupes
    return creates, updates, deletes, unchanged


def event_rows(desired: dict[str, dict]) -> list[dict]:
    """Title and times of each copy, soonest first, for the status page."""
    rows = []
    for body in desired.values():
        start = body["start"].get("dateTime") or body["start"].get("date", "")
        end = body["end"].get("dateTime") or body["end"].get("date", "")
        rows.append({"summary": body["summary"], "start": start, "end": end})
    return sorted(rows, key=lambda r: r["start"])


def sync(cfg: Config, dry_run: bool = False) -> dict:
    require(cfg, google=True)
    now = datetime.now(cfg.tz)
    tmin = now - timedelta(days=cfg.past_days)
    tmax = now + timedelta(days=cfg.future_days)

    components = fetch_icloud_events(cfg, tmin, tmax)
    desired, unreadable = desired_copies(components, cfg.tz)
    log.info("iCloud: %d events in window (%d after de-duplication)", len(components), len(desired))
    rows = event_rows(desired)
    _set_status(events=rows[:EVENT_ROWS_MAX], events_total=len(rows))

    service = google_service(cfg)
    existing, dupes = existing_copies(service, cfg.google_calendar_id, tmin, tmax)
    creates, updates, deletes, unchanged = plan(desired, existing, dupes)

    # Safety stops: an empty iCloud answer usually means a failed login or a glitch,
    # and a big delete count usually means the calendar was renamed or emptied.
    # Moved events and duplicate copies don't count: the event itself is still there.
    live_uids = {_private(body, UID_PROP) for body in desired.values()}
    dupe_ids = {ev["id"] for ev in dupes}
    vanished = [ev for ev in deletes if ev["id"] not in dupe_ids and _private(ev, UID_PROP) not in live_uids]
    planned_adds, planned_deletes = len(creates), len(deletes)
    if unreadable:
        log.warning("%d iCloud events could not be read; skipping deletes this run", unreadable)
        deletes = []
    elif desired == {} and existing:
        log.warning("iCloud returned no events but %d copies exist; skipping deletes", len(existing))
        deletes = []
    elif len(vanished) > cfg.max_deletes:
        # Hold the adds too, or moved events would appear at both the old and new times.
        log.warning("%d events are gone from iCloud, above MAX_DELETES=%d; skipping adds and deletes this run",
                    len(vanished), cfg.max_deletes)
        creates, deletes = [], []
    adds_skipped = planned_adds - len(creates)
    deletes_skipped = planned_deletes - len(deletes)

    added = updated = deleted = errors = 0
    if dry_run:
        for body in creates:
            log.info("[dry-run] would add: %s %s", body["summary"], body["start"])
        for eid, body in updates:
            log.info("[dry-run] would update: %s %s", body["summary"], body["start"])
        for ev in deletes:
            log.info("[dry-run] would delete: %s", ev.get("summary", "(no title)"))
        added, updated, deleted = len(creates), len(updates), len(deletes)
    else:
        cal = cfg.google_calendar_id
        for body in creates:
            try:
                add_copy(service, cal, body)
                added += 1
            except Exception as exc:  # keep going; the next run retries
                errors += 1
                log.error("add failed for %s: %s", body["summary"], exc)
        for eid, body in updates:
            try:
                service.events().update(calendarId=cal, eventId=eid, body=body,
                                        sendUpdates="none").execute(num_retries=GOOGLE_RETRIES)
                updated += 1
            except Exception as exc:
                errors += 1
                log.error("update failed for %s: %s", body["summary"], exc)
        for ev in deletes:
            try:
                service.events().delete(calendarId=cal, eventId=ev["id"],
                                        sendUpdates="none").execute(num_retries=GOOGLE_RETRIES)
                deleted += 1
            except Exception as exc:
                if _status(exc) in (404, 410):
                    continue  # already gone
                errors += 1
                log.error("delete failed for %s: %s", ev.get("summary", "(no title)"), exc)

    summary = {
        "in_icloud": len(desired),
        "added": added,
        "updated": updated,
        "deleted": deleted,
        "unchanged": unchanged,
        "adds_skipped": adds_skipped,
        "deletes_skipped": deletes_skipped,
        "unreadable": unreadable,
        "errors": errors,
    }
    log.info("%ssync done: %d in iCloud window, %d added, %d updated, %d deleted, %d unchanged, "
             "%d adds skipped, %d deletes skipped, %d unreadable, %d errors",
             "[dry-run] " if dry_run else "", *summary.values())
    return summary


# --------------------------------------------------------------------------- auth + loop

def auth(cfg: Config) -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow

    if not cfg.client_secret.exists():
        sys.exit(f"Missing {cfg.client_secret}. Copy client_secret.json into the data folder.")
    flow = InstalledAppFlow.from_client_secrets_file(str(cfg.client_secret), GOOGLE_SCOPES)
    creds = flow.run_local_server(
        host="localhost",
        bind_addr="0.0.0.0",  # listen inside the container; Docker publishes it on the host
        port=AUTH_PORT,
        open_browser=False,
        authorization_prompt_message="Open this link on your PC and sign in:\n{url}\n",
        timeout_seconds=600,
    )
    cfg.token_file.write_text(creds.to_json())
    os.chmod(cfg.token_file, 0o600)
    print(f"Saved Google token to {cfg.token_file}")


def next_run_after(now: datetime, run_at: str) -> datetime:
    hour, minute = (int(x) for x in run_at.split(":"))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return target if target > now else target + timedelta(days=1)


def next_attempt(now: datetime, run_at: str, failures: int) -> datetime:
    """Next daily run, or sooner if the last sync failed and has retries left."""
    scheduled = next_run_after(now, run_at)
    if 0 < failures <= MAX_SYNC_RETRIES:
        return min(scheduled, now + timedelta(minutes=RETRY_MINUTES))
    return scheduled


class _StatusHandler(BaseHTTPRequestHandler):
    """Read-only: GET and HEAD for the page and its JSON. Every other method is refused."""

    def _send(self, code: int, body: str, ctype: str) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, render_status_html(status_snapshot(), datetime.now().astimezone()), "text/html; charset=utf-8")
        elif path == "/status.json":
            self._send(200, json.dumps(status_snapshot(), indent=2), "application/json")
        else:
            self._send(404, "Not found", "text/plain; charset=utf-8")

    do_HEAD = do_GET

    def _refuse(self) -> None:
        self._send(405, "Read-only status page", "text/plain; charset=utf-8")

    do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

    def log_message(self, fmt, *args) -> None:  # keep request noise out of the container log
        pass


def render_status_html(snap: dict, now: datetime) -> str:
    def fmt(value) -> str:
        return html.escape(value.replace("T", " ")[:16]) if value else "never"

    result = snap["last_result"] or "no run yet"
    colour = {"ok": "#1a7f37", "error": "#cf222e"}.get(snap["last_result"], "#57606a")
    if snap["running"]:
        result = "running now"
        colour = "#0969da"
    rows = []
    if snap["summary"]:
        s = snap["summary"]
        for label, key in [
            ("In iCloud window", "in_icloud"), ("Added", "added"), ("Updated", "updated"),
            ("Deleted", "deleted"), ("Unchanged", "unchanged"), ("Adds skipped (safety)", "adds_skipped"),
            ("Deletes skipped (safety)", "deletes_skipped"), ("Unreadable iCloud events", "unreadable"),
            ("Errors", "errors"),
        ]:
            rows.append(f"<tr><th>{label}</th><td>{html.escape(str(s.get(key, 0)))}</td></tr>")
    error = f'<p class="err">Last error: {html.escape(snap["error"])}</p>' if snap["error"] else ""
    table = f"<table>{''.join(rows)}</table>" if rows else "<p>No sync has finished yet.</p>"
    events = snap.get("events") or []
    total = snap.get("events_total") or 0
    if events:
        items = "".join(
            f"<tr><td>{html.escape(e['start'].replace('T', ' ')[:16])}</td>"
            f"<td>{html.escape(e['end'].replace('T', ' ')[:16])}</td>"
            f"<td>{html.escape(e['summary'])}</td></tr>"
            for e in events)
        more = f"<p class=\"muted\">Showing {len(events)} of {total}.</p>" if total > len(events) else ""
        event_html = (f"<h2>Copied events ({total})</h2>"
                      f"<table><tr><th>Start</th><th>End</th><th>Title</th></tr>{items}</table>{more}")
    else:
        event_html = "<h2>Copied events</h2><p>None in the sync window.</p>"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>icloud-gcal-sync status</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 640px; margin: 32px auto; padding: 0 16px; color: #1f2328; }}
h1 {{ font-size: 1.4rem; }}
.status {{ font-weight: 600; color: {colour}; }}
table {{ border-collapse: collapse; width: 100%; margin-top: 12px; }}
th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid #d0d7de; }}
th {{ font-weight: 500; }}
.err {{ color: #cf222e; }}
.muted {{ color: #57606a; font-size: .9rem; }}
</style></head>
<body>
<h1>icloud-gcal-sync</h1>
<p>Last result: <span class="status">{html.escape(result)}</span></p>
<p>Last run started: {fmt(snap["last_run"])} &middot; finished: {fmt(snap["last_finished"])}</p>
<p>Next run: {fmt(snap["next_run"])}</p>
{error}
{table}
{event_html}
<p class="muted">Read-only. Refreshes every minute. JSON at <a href="/status.json">/status.json</a>. Page generated {html.escape(now.strftime("%Y-%m-%d %H:%M"))}.</p>
</body></html>
"""


def start_status_server(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", port), _StatusHandler)
    threading.Thread(target=server.serve_forever, daemon=True, name="status-page").start()
    log.info("Status page on port %d", server.server_address[1])
    return server


def loop(cfg: Config) -> None:
    log.info("Starting: one sync now, then daily at %s (%s)", cfg.run_at, cfg.tz.key)
    if STATUS_PORT > 0:
        try:
            start_status_server(STATUS_PORT)
        except OSError as exc:  # port taken: the sync still runs
            log.warning("status page not started on port %d: %s", STATUS_PORT, exc)
    failures = 0  # in a row, since the last success or the last time retries ran out
    while True:
        started = datetime.now(cfg.tz)
        _set_status(running=True, last_run=started.isoformat(timespec="seconds"))
        try:
            summary = sync(cfg)
            failed = summary["errors"] > 0
            _set_status(summary=summary, error=None)
        except (Exception, SystemExit) as exc:  # sys.exit() is used for "not signed in yet" etc.
            log.error("sync failed: %s", exc)
            failed = True
            _set_status(error=str(exc)[:300] or exc.__class__.__name__)
        failures = failures + 1 if failed else 0
        nxt = next_attempt(datetime.now(cfg.tz), cfg.run_at, failures)
        _set_status(running=False, last_finished=datetime.now(cfg.tz).isoformat(timespec="seconds"),
                    last_result="error" if failed else "ok", failures=failures,
                    next_run=nxt.isoformat(timespec="minutes"))
        if failures > MAX_SYNC_RETRIES:
            failures = 0
        log.info("next sync at %s", nxt.isoformat(timespec="minutes"))
        # Sleep in short steps so a clock change or container restart is handled cleanly.
        while datetime.now(cfg.tz) < nxt:
            time.sleep(min(60, max(1, (nxt - datetime.now(cfg.tz)).total_seconds())))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["list", "auth", "once", "loop"])
    parser.add_argument("--dry-run", action="store_true", help="with 'once': show what would change, write nothing")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    cfg = load_config()

    if args.command == "list":
        require(cfg)
        list_icloud_calendars(cfg)
    elif args.command == "auth":
        auth(cfg)
    elif args.command == "once":
        summary = sync(cfg, dry_run=args.dry_run)
        return 1 if summary["errors"] or summary["unreadable"] else 0
    elif args.command == "loop":
        require(cfg, google=True)
        loop(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())

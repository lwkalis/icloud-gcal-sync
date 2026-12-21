# icloud-gcal-sync

Copies one iCloud (CalDAV) calendar into its own Google calendar once a day, on an Unraid server.

It is one-way and only touches its own copies. Events you add by hand on the Google calendar are left alone.

## Why it exists

Many people keep their calendar in iCloud, but the AI assistants that can read a calendar (such as Claude's Google Calendar connector) only see Google Calendar. This tool mirrors one iCloud calendar into a Google calendar every day, so an assistant can read the whole schedule in one place.

That makes a daily personal briefing possible: Claude can check the Google calendar each morning and summarize the day ahead, such as today's events, travel time, and upcoming deadlines, without you copying anything by hand.

The data path is one way, iCloud to Google. Nothing is written back to iCloud, and nothing is sent anywhere else.

## Setup on Unraid

1. **iCloud app-specific password.** At appleid.apple.com, sign in, go to Sign-In and Security > App-Specific Passwords, and create one named `icloud-gcal-sync`. Save it into a file named `icloud_app_password` in the data folder (below). Do not put it in the template.
2. **Google API client.** In Google Cloud Console, create a project, enable the Google Calendar API, configure the OAuth consent screen (add yourself as a test user), and create an OAuth client of type "Desktop app". Download the JSON and save it as `client_secret.json` in the data folder.
3. **Google calendar ID.** In Google Calendar settings for the target calendar, copy the Calendar ID under "Integrate calendar".
4. **Create the data folder.** On the server, make `/mnt/user/appdata/icloud-gcal-sync/data`.
5. **Install the template.** Download [`icloud-gcal-sync.xml`](https://github.com/lwkalis/unraid-templates/blob/main/icloud-gcal-sync.xml) from the unraid-templates repository and copy it to `/boot/config/plugins/dockerMan/templates-user/` on the flash drive. Unraid downloads the image itself, so there is nothing to build.
6. **Add the container.** Docker tab > Add Container > Template > icloud-gcal-sync. Fill in your Apple ID, the Google calendar ID and the time zone. Do not press Apply until steps 1 to 3 are done.
7. **Google sign-in (once).** Open the container console and run `python sync.py auth`. It prints a link. Open it on your PC, sign in, and approve. The sign-in listens on port 8765, so that port must be reachable from your PC during this step.
8. **First run.** Run `python sync.py once --dry-run` to see what would change, then `python sync.py once`. After that the container keeps running and syncs daily at `RUN_AT`.

## Recommended: Google service account

This is the simplest option and does not expire. Do this instead of the sign-in steps below.

1. In Google Cloud Console, open IAM & Admin > Service accounts, create one, and open it.
2. Under Keys, choose Add key > Create new key > JSON. Save the file as `service_account.json` in the data folder. Treat it like a password.
3. In Google Calendar, open the target calendar's settings > Share with specific people, add the service account's email address (it ends in `.iam.gserviceaccount.com`), and give it **Make changes to events** permission.

The container uses the service account whenever `service_account.json` is present. The sign-in steps below are only needed if you don't use a service account.

## Google setup in detail

Step 2 above, step by step:

1. Go to console.cloud.google.com and create a project.
2. Enable the **Google Calendar API** (APIs & Services > Library).
3. Set up the **OAuth consent screen** (Google Auth Platform > Audience): choose External, add your own Google address under Test users.
4. Create an **OAuth client ID** of type **Desktop app** (Clients > Create client), then download the JSON and save it as `client_secret.json`.

**Testing mode warning.** While the app is in Testing mode, Google expires its sign-in after about seven days, and the sync stops until you sign in again. To avoid that, publish the app in the Google Auth Platform (Audience > Publish app). Publishing may ask you to verify the app; the calendar scope is sensitive, so verification can take a while. Until then, expect to re-run the sign-in weekly.

## Troubleshooting

- **`Unauthorized` from iCloud:** the app-specific password is wrong or truncated. Create a new one at appleid.apple.com and replace the one-line `icloud_app_password` file. Check that `ICLOUD_USER` is the Apple ID that owns the calendar.
- **`No iCloud calendar named ...`:** the name in `ICLOUD_CALENDAR` must match exactly, including spaces. Run `python sync.py list` to see the names. A calendar can have a trailing space; if so, copy the name exactly.
- **`Not signed in to Google yet`:** run `python sync.py auth`. The sign-in runs on the machine where you run it; if the browser can't reach the container's port 8765, run the sign-in on your PC with the same `client_secret.json` and copy the resulting `google_token.json` into the data folder.
- **`Access blocked` at Google sign-in:** the Google account you use isn't on the Test users list. Add it under Audience, or publish the app.
- **`above MAX_DELETES`:** many events are gone from iCloud, so the sync is holding its adds and deletes. If that is expected, run `docker exec -e MAX_DELETES=200 icloud-gcal-sync python sync.py once --dry-run`, check the list, then run it again without `--dry-run`.
- **`can't read iCloud event ...`:** the log names the event. Deletes stay off until you fix or remove it in iCloud.
- **Nothing copied:** `python sync.py once --dry-run` shows what would change. Check the calendar name first.
- **Copies are created on every container start.** The container runs one sync as soon as it starts, then daily at `RUN_AT`. Restart it only when you want a sync.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `ICLOUD_USER` | (required) | Apple ID email |
| `ICLOUD_CALENDAR` | `Calendar` | Exact name of the iCloud calendar |
| `GOOGLE_CALENDAR_ID` | (required) | Target Google calendar ID |
| `TZ` | `America/Detroit` | Time zone |
| `RUN_AT` | `03:30` | Daily sync time, 24-hour |
| `PAST_DAYS` | `30` | Days back to copy |
| `FUTURE_DAYS` | `365` | Days ahead to copy |
| `MAX_DELETES` | `25` | If more events than this are gone from iCloud, the run skips adds and deletes |

## Status page

The container serves a read-only status page on port 8080 (set `STATUS_PORT`, or the port in the Unraid template; `0` turns it off). It shows the last run's result and counts, the last error, and when the next run is due. It refreshes every minute. The same data is at `/status.json`.

The page also lists the copied events from the last sync (start, end and title), so you can see the copies are really there. Event titles are visible to anyone who can reach the port, but the page never shows account names, calendar IDs, or passwords, and `/status.json` leaves the event list out. Open it from your network only: don't forward the port on your router.

## Safety

- If iCloud returns no events, deletes are skipped.
- If more than `MAX_DELETES` events are gone from iCloud, adds and deletes are skipped that run. Moved events and duplicate copies don't count toward the limit.
- If an iCloud event can't be read, the others are still copied, but deletes are skipped that run.
- A failed sync is retried after 15 minutes, up to three times, then at the next daily run.
- Only events tagged by this script are ever changed or removed.

## Local tests

```
python -m unittest discover -s tests -v
```

The tests are offline. They need `icalendar`, which `caldav` installs.

## Files

- `sync.py`: the sync script (`list`, `auth`, `once [--dry-run]`, `loop`)
- `Dockerfile`, `build.sh`: container image (`build.sh` makes a local copy for testing)
- The Unraid template is in [unraid-templates](https://github.com/lwkalis/unraid-templates/blob/main/icloud-gcal-sync.xml).
- `data/`: secrets and tokens. Never commit it.

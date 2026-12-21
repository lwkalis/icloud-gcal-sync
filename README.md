# icloud-gcal-sync

Copies one iCloud (CalDAV) calendar into its own Google calendar once a day, running as a Docker container on Unraid.

It is one-way and only touches its own copies. Events you add by hand on the Google calendar are left alone.

## Why it exists

Many people keep their calendar in iCloud, but the AI assistants that can read a calendar (such as Claude's Google Calendar connector) only see Google Calendar. This tool mirrors one iCloud calendar into a Google calendar every day, so an assistant can read the whole schedule in one place.

That makes a daily personal briefing possible: Claude can check the Google calendar each morning and summarize the day ahead, such as today's events, travel time, and upcoming deadlines, without you copying anything by hand.

The data path is one way, iCloud to Google. Nothing is written back to iCloud, and nothing is sent anywhere else.

## Before you start

You need:

- An Unraid server (7.x) with Docker enabled.
- An Apple ID with two-factor authentication turned on. The sync uses an app-specific password, not your normal Apple password.
- A Google account that owns, or can share, the Google calendar you want to copy into.
- About 30 minutes for the first setup.

Nothing needs to be built. The container image is published at `ghcr.io/lwkalis/icloud-gcal-sync:latest`, and Unraid downloads it.

## Step 1: Create the iCloud app-specific password

1. Go to [appleid.apple.com](https://appleid.apple.com), sign in, and open **Sign-In and Security > App-Specific Passwords**.
2. Create a password named `icloud-gcal-sync`. Copy it; Apple shows it only once.
3. Keep it for step 3. Do not put it in the Unraid template.

## Step 2: Create the Google service account

The service account lets the container write to your calendar without signing in, and it doesn't expire.

1. Go to [console.cloud.google.com](https://console.cloud.google.com) and create a project (any name).
2. Enable the **Google Calendar API**: **APIs & Services > Library**, search for "Google Calendar API", and click **Enable**.
3. Go to **IAM & Admin > Service accounts**, click **Create service account**, and give it any name. You don't need to grant it any roles.
4. Open the new service account, go to **Keys > Add key > Create new key**, choose **JSON**, and download the file. Save it on your PC as `service_account.json`. Treat it like a password.
5. Copy the service account's email address. It ends in `.iam.gserviceaccount.com`.
6. In Google Calendar, open the target calendar's **Settings and sharing > Share with specific people**, add that email address, and give it **Make changes to events** permission.
7. In the same settings page, copy the **Calendar ID** under **Integrate calendar**. You'll need it in step 3.

If you can't use a service account, see [Alternative: Google sign-in with OAuth](#alternative-google-sign-in-with-oauth) below.

## Step 3: Set up the data folder on Unraid

1. Create the folder `/mnt/user/appdata/icloud-gcal-sync/data` on the server (Unraid's Shares page or the terminal).
2. Put two files in it:
   - `icloud_app_password`: the app-specific password from step 1, as one line of text.
   - `service_account.json`: the key file from step 2.
3. The data folder holds your secrets. Don't share it or put it in a repository.

## Step 4: Install the container

1. Open the Unraid web page, go to the **Docker** tab, and click **Add Container**.
2. Under **Template**, choose `icloud-gcal-sync`. If it isn't listed, copy the template file into the flash drive first:
   - Download `https://raw.githubusercontent.com/lwkalis/unraid-templates/main/icloud-gcal-sync.xml`.
   - Copy it to `/boot/config/plugins/dockerMan/templates-user/` on the flash drive, then reload the Docker page.
   - Once the template is in Community Applications, you can install it from there instead.
3. Fill in the fields:
   - **iCloud Apple ID:** the Apple ID email that owns the calendar.
   - **iCloud calendar name:** the exact name of the iCloud calendar (default `Calendar`). Use `python sync.py list` to see the names (see Troubleshooting).
   - **Google calendar ID:** the Calendar ID from step 2.
   - **Time zone** and **Daily run time:** leave the defaults unless you need different ones.
4. Leave **Status page port** at `8090`, or change it to any free port on the server.
5. Click **Apply**. Unraid pulls the image and starts the container.

The container's **Data folder** must point to the data folder from step 3. Don't change it.

## Step 5: Check that it works

1. Open the status page at `http://<your-server-ip>:8090` (use the port you chose).
2. Run a dry run first to see what would change, without writing anything:

   ```
   docker exec icloud-gcal-sync python sync.py once --dry-run
   ```

3. Run the real sync:

   ```
   docker exec icloud-gcal-sync python sync.py once
   ```

4. Refresh the status page. It should show **ok**, the counts, and the copied events.
5. Open Google Calendar. The iCloud events should appear on the target calendar.

After this the container runs by itself and syncs every day at `RUN_AT`.

**You're done when:** the status page shows a successful run, and the events appear in Google Calendar.

## Alternative: Google sign-in with OAuth

Use this only if you can't create a service account. The sign-in expires, so the sync stops until you sign in again.

1. In Google Cloud Console, create a project and enable the **Google Calendar API** (same as step 2 above).
2. Set up the **OAuth consent screen** (**Google Auth Platform > Audience**): choose External, and add your own Google address under **Test users**.
3. Create an **OAuth client ID** of type **Desktop app** (**Clients > Create client**). Download the JSON and save it as `client_secret.json` in the data folder.
4. Run the sign-in once from the container:

   ```
   docker exec -it icloud-gcal-sync python sync.py auth
   ```

   It prints a link. Open it on your PC, sign in, and approve. The sign-in listens on port 8765 inside the container, so that port must be reachable from your PC during this step. If it isn't, run the sign-in on your PC with the same `client_secret.json` and copy the resulting `google_token.json` into the data folder.

**Testing mode warning.** While the app is in Testing mode, Google expires its sign-in after about seven days. To avoid that, publish the app in the Google Auth Platform (**Audience > Publish app**). Publishing may ask you to verify the app, and verification can take a while. Until then, expect to sign in again weekly.

## Troubleshooting

- **`Unauthorized` from iCloud:** the app-specific password is wrong or truncated. Create a new one at appleid.apple.com and replace the one-line `icloud_app_password` file. Check that the Apple ID is the one that owns the calendar.
- **`No iCloud calendar named ...`:** the name in `ICLOUD_CALENDAR` must match exactly, including spaces. Run `docker exec icloud-gcal-sync python sync.py list` to see the names. A calendar can have a trailing space; if so, copy the name exactly.
- **`Not signed in to Google yet`:** you have no service account file, and no OAuth sign-in yet. Follow step 2 or the OAuth section.
- **`Access blocked` at Google sign-in:** the Google account you use isn't on the Test users list. Add it under Audience, or publish the app.
- **`add failed for ...` or `update failed for ...` in the log:** Google refused the write. Usually the service account hasn't been given **Make changes to events** on the target calendar (step 2, item 6). Check the Calendar ID too.
- **`above MAX_DELETES`:** many events are gone from iCloud, so the sync is holding its adds and deletes. If that is expected, run `docker exec -e MAX_DELETES=200 icloud-gcal-sync python sync.py once --dry-run`, check the list, then run it again without `--dry-run`.
- **`can't read iCloud event ...`:** the log names the event. Deletes stay off until you fix or remove it in iCloud.
- **Status page doesn't load:** check the port in the container settings, and that nothing else on the server uses it. Port 8080 is often taken (for example by Immich), so 8090 is the default here.
- **Nothing copied:** run the dry run from step 5 first. Check the calendar name.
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
| `STATUS_PORT` | `8080` inside the container | Port for the status page. `0` turns it off. The Unraid template maps it to host port 8090. |

## Status page

The container serves a read-only status page (port 8080 inside the container; the Unraid template maps it to host port 8090). It shows the last run's result and counts, the last error, and when the next run is due. It refreshes every minute. The same data is at `/status.json`.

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
- `Dockerfile`, `build.sh`: the container image. The published image is built from these on every push to `main`. `build.sh` makes a local copy for testing only.
- The Unraid template is in [unraid-templates](https://github.com/lwkalis/unraid-templates/blob/main/icloud-gcal-sync.xml).
- `data/`: secrets and tokens on your server. Never commit it.

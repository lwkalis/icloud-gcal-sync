# Privacy policy: icloud-gcal-sync

icloud-gcal-sync is a self-hosted tool. It runs on your own server and copies events from one of your iCloud calendars into one of your Google calendars.

## What it accesses

- **iCloud:** it reads the events of the iCloud calendar you name, using your Apple ID and an app-specific password that you create.
- **Google Calendar:** it reads and writes only the calendar you name. It requests the `calendar.events` scope, which lets it add, change and remove events on that calendar.

## What it stores

Everything is stored on your server, in the data folder you choose: the app-specific password, the Google client secret and the Google sign-in token. The developer does not receive or store any of this data.

## What it sends and where

Events are sent only between iCloud, Google, and your server. Nothing is sent to the developer or any third party.

## What it changes

It only changes events it created. Each copy is tagged with a private Google property, and events without that tag are never edited or deleted.

## Revoking access

You can revoke access at any time under your Google Account, at https://myaccount.google.com/permissions, or by removing the container and its data folder.

## Contact

Questions: lwkalis@gmail.com

# SafeKeep Viewer for OverDrive

Shows the footage that OverDrive's SafeKeep uploaded from your BYD, using OverDrive's
own Recordings page: the Surveillance / Normal / Proximity tabs, the person / vehicle,
severity (Critical, Alert…) and distance (Very close, Close…) filters, the calendar,
the timeline, and the player with event markers. It opens from the sidebar ("Dashcam")
and needs the car to be neither awake nor reachable.

The page is OverDrive's work, by Yash Srivastava (MIT licence). This add-on is not an
official OverDrive product.

## Setup

1. Make the SafeKeep destination visible to Home Assistant. If SafeKeep uploads to a
   NAS or another machine, add it under **Settings → System → Storage → Network
   storage** with usage **Media**. It then appears under `/media/<name>`.
2. In this add-on's **Configuration**, set `sources` to the folder that holds
   OverDrive's `Events` and `Recordings` folders, for example
   `/media/dashcam/OverDrive/My Car`. Several sources (several cars, or old
   and new destinations) can be listed, each with its own `name`.
3. Start the add-on and open **Dashcam** in the sidebar.

## Options

- `sources`: list of `{name, path}`. `path` is a folder inside the add-on (`/media/…`
  or `/share/…`).
- `timezone`: the car's time zone, for example `Europe/Amsterdam`. OverDrive names files
  in the car's local time. Empty means Home Assistant's time zone.
- `rescan_seconds`: how often new uploads are picked up (default 60).
- `use_24h`: 24-hour clock in the list and the timeline.

## Read-only

The viewer never changes or deletes footage; delete buttons are hidden. Watched
markers are kept by the add-on, separately from the car.

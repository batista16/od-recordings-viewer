# SafeKeep Viewer for OverDrive

Browse the dashcam and sentry footage that [OverDrive](https://github.com/yash-srivastava/Overdrive-release)'s
SafeKeep uploads from a BYD, **in OverDrive's own Recordings page**, without the car:
the Surveillance / Normal / Proximity tabs, class (person, vehicle…), severity
(Critical, Alert…) and distance (Very close, Close…) filters, calendar, the Timeline view
with continuous playback across clips, and the player with its event markers.

> **Unofficial.** The Recordings page is OverDrive's work, by Yash Srivastava, under the
> MIT licence, and is used here with his OK ([#2046](https://github.com/yash-srivastava/Overdrive-release/issues/2046)). This project only serves it from your
> storage. It is not an official OverDrive product: please report problems with the
> viewer here, not to OverDrive. See [NOTICE](NOTICE).

| Timeline | List |
|---|---|
| ![Timeline view](docs/timeline.png) | ![List view](docs/list.png) |

<sub>Screenshots from real footage, blurred.</sub>

## Install

### Home Assistant add-on

1. **Settings → Add-ons → Add-on store → ⋮ → Repositories**, add
   `https://github.com/batista16/od-recordings-viewer`.
2. Install **SafeKeep Viewer for OverDrive** (amd64 and aarch64; the image is prebuilt).
3. Make the SafeKeep destination visible to Home Assistant (for a NAS: **Settings →
   System → Storage → Network storage**, usage *Media*), set `sources` in the add-on's
   configuration, start it, and open **Dashcam** in the sidebar. Details in
   [the add-on docs](od_recordings_viewer/DOCS.md).

It opens through ingress, so Home Assistant's login protects it.

### Docker

```sh
docker run -d --name safekeep-viewer -p 8099:8099 \
  -v /path/to/OverDrive/My\ Car:/footage:ro -v safekeep-viewer:/data \
  -e TZ=Europe/Amsterdam ghcr.io/batista16/od-recordings-viewer
```

Point `/footage` at the folder that holds OverDrive's `Events` and `Recordings` folders,
then open `http://<host>:8099/`. For several folders, mount a JSON config (see
*Configuration* below) at `/config/config.json`.

### Directly

On the machine SafeKeep uploads to (an SFTP server, a NAS):
`python3 -m odviewer --config config.json` (Python 3.9+, standard library only; `ffmpeg` on
PATH enables thumbnails for driving clips and Timeline scrub stills). A systemd unit is in
`hosting/systemd/`.

Outside Home Assistant there is **no login**. Keep it on your LAN, or put it behind a
reverse proxy with authentication. Set `base_path` if the proxy serves it on a sub-path.

## How it works

```
 browser ──▶ OverDrive's events.html, unmodified (upstream/web)
              │  + overlay/ (injected at serve time: URL shim, hide car-only bits)
              ▼
         odviewer HTTP server ── answers the page's Recordings API
              │                  (/api/recordings, /video/id/…, /thumb/id/…,
              │                   /api/timeline…, /hls/…)
              ▼
         Library ── indexes clips and their .json sidecars
              │
              ▼
         Storage backends ── local folder today; SFTP/WebDAV/S3… later
```

Three layers, kept apart on purpose:

1. **`upstream/`: OverDrive's web UI, byte for byte.** Never edited by hand.
   `tools/sync_upstream.py <Overdrive-release checkout>` refreshes it and records the
   commit in `upstream/UPSTREAM.json`. Updating to a newer OverDrive is one command.
2. **`overlay/`: everything we change on the page.** It's injected when the HTML is
   served, so upstream files stay untouched:
   - `shim.js` runs first and prefixes the page's root-relative URLs when served under
     a sub-path (Home Assistant ingress, a reverse proxy). It also stops the search
     palette's page crawl and the service worker.
   - `overlay.css` / `overlay.js` hide what only makes sense on the car (app
     navigation, delete, multi-select, Factory DVR, the car's storage filter), make
     the page read-only, and add the attribution line.

     If an OverDrive update renames something we hide, it simply shows again. Nothing
     breaks.
3. **`odviewer/`: a small, dependency-free Python server** that answers the endpoints
   the page calls with the same JSON the car's daemon returns. The indexing and filter
   rules are ports of OverDrive's `RecordingsIndex` / `RecordingsApiHandler`; the
   Timeline's spans, marks, playback plan and HLS repackaging are ports of its
   `TimelineData`, `TimelinePlan`, `SpanRules`, `SidecarTimeline`, `Mp4Index`,
   `Fmp4Writer` and `HlsPlaylists` (`odviewer/timeline.py`, `odviewer/mp4.py`). Anything
   the page asks for that a footage viewer can't do (settings, updates, AI, SafeKeep
   status) gets a clean "unavailable" answer, which the page already handles.

## Storage

The viewer reads the folder layout SafeKeep writes (`Events/…/event_*.mp4|.json|.jpg`,
`Recordings/<day>/cam_*.mp4|.json`, `Proximity/…`). Any folder layout works, because
clips are recognised by OverDrive's filenames.

| Backend | Status |
|---|---|
| `local`: a folder, or a mount of the SafeKeep destination (NFS, SMB, sshfs, rclone mount…) | ✅ |
| `sftp`, `webdav`/Nextcloud, `s3`/MinIO, Google Drive, OneDrive, Dropbox (same list as SafeKeep) | planned: one class each in `odviewer/storage/`, nothing else changes |

Several `sources` can be listed (several cars, or old and new destinations).

## Configuration

Config is JSON (the add-on's options use the same keys):

```json
{
  "port": 8099,
  "timezone": "Europe/Amsterdam",
  "sources": [{ "type": "local", "name": "car", "path": "/srv/footage/OverDrive/My Car" }],
  "data_dir": "./data",
  "rescan_seconds": 60
}
```

`timezone` is the car's: OverDrive names files in local time. `data_dir` keeps watched
state and the thumbnail cache; the footage itself is only read.

## What works, what doesn't (yet)

- ✅ List, tabs, filters, calendar, paging, "Resume unwatched" playlist, previous/next,
  event timeline markers, download, watched state (kept by the viewer).
- ✅ Thumbnails: sentry snapshots as uploaded. Driving clips are generated with ffmpeg
  and cached.
- ➖ Place chips only appear if the sidecars carry a reverse-geocoded place.
- ➖ Read-only by design: no delete.
- ✅ Timeline view: the day strip with footage and detection marks, the Moments list,
  continuous playback across clips with the same seam rules as the car (normal driving
  beats sentry, which beats proximity…; gaps between clips are skipped), 2×/4×/8× and
  keyframe skim, the per-day footage calendar. Like the car, it repackages the MP4s into
  fMP4 HLS segments on the fly (no transcoding, no ffmpeg needed): each GOP is one segment
  whose sample bytes are read straight from the clip.
- ✅ Timeline scrub stills are cut with ffmpeg and cached; without ffmpeg the strip just
  shows no still while scrubbing.
- ➖ The Timeline's parking sessions, trips, recorder states (armed, off, driving…),
  deleted-clip and road-event bands come from the car's own databases, which SafeKeep
  doesn't upload, so those bands stay empty. Clip spans are anchored from the sidecars
  and the MP4 durations, not from the recorder's in-memory start times.
- ✅ Save as one video: picked clips are joined as the recorded 2×2 grid with ffmpeg
  (stream copy, no re-encoding, sound optional, up to 60 minutes). The video is saved
  as a replay on the viewer and listed in Replays; the newest 5 are kept (10 GB at most).
  Nothing runs on the car.
- ➖ Dashcam-view and one-camera exports (re-encoded on the car), and AI incident
  summaries, depend on car-side services and are not served.

## Development

`python -m odviewer --config config.json`, then open `http://127.0.0.1:8099/`.
To test the ingress path handling, put any prefix-stripping proxy in front that sends
`X-Ingress-Path`.

- `tools/sync_upstream.py <Overdrive-release checkout>` refreshes `upstream/` (check out a
  release tag first). `upstream/UPSTREAM.json` says which release is bundled.
- `tools/build_addon.py` assembles a *local* add-on in `dist/` that Home Assistant builds
  itself, for testing changes before a release. It is named "… (dev)" with a "Dashcam (dev)"
  panel, so it can be installed next to the store add-on; each keeps its own watched state.
- Releases: bump `odviewer/__init__.py` and `od_recordings_viewer/config.yaml` (CI checks
  they agree), add a `CHANGELOG.md` entry, and push a `vX.Y.Z` tag. The workflow publishes
  `ghcr.io/batista16/od-recordings-viewer:X.Y.Z` for amd64 and arm64.

## Licence

MIT, see [LICENSE](LICENSE). OverDrive's web UI under `upstream/` keeps its own MIT
notice, see [NOTICE](NOTICE).

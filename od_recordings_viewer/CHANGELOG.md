# Changelog

## 0.4.0

- Recordings page updated to OverDrive 71.0.
- Save as one video: pick recordings and save them as one video of all cameras, joined on
  the viewer with ffmpeg (no re-encoding, sound optional, up to 60 minutes). It shows up
  in Replays; the newest 5 saves are kept, 10 GB at most. Nothing runs on the car.

## 0.3.1

- Stops cleanly: stopping or restarting the add-on no longer ends in an error state after
  the kill timeout.

## 0.3.0

- First public release, as "SafeKeep Viewer for OverDrive".
- Prebuilt images for amd64 and aarch64, so Home Assistant no longer builds the add-on itself.
- Recordings page updated to OverDrive 68.1 (sizes now follow the page language).

## 0.2.2

- Timeline: the page fits the window without scrolling.

## 0.2.1

- Timeline: tapping the red "now" dot no longer tries to open the car's live view.

## 0.2.0

- Timeline view: day strip, Moments list, continuous playback across clips via on-the-fly
  HLS repackaging (no transcoding), per-day footage calendar.

## 0.1.0

- List view with OverDrive's tabs, filters, calendar and player, served from SafeKeep uploads.

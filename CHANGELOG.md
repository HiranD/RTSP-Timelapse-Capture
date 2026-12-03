# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Fixed
- **Video export no longer fails when "Preserve original filenames (create temp copies)" is
  unticked.** With the box unticked, the export told FFmpeg to read frames named `000000.jpg`,
  `000001.jpg`, … straight from the source folder. The app names its snapshots by capture time,
  so FFmpeg found nothing and the export stopped with "Could not find no file with path
  …%06d.jpg". The automatic video after a session failed the same way if the selected preset had
  the box unticked and there were no session events to draw. Now the export makes the numbered
  copies whenever the frames aren't already named that way, and says so in the export log.
- **A sudden power cut no longer wipes the app's settings.** Settings were saved by emptying
  `config\app_config.json` and then writing it again. A power cut in the few seconds after a save
  (the app saves at every start) could leave the file empty, and the next start went back to
  defaults without saying so. Settings, video export presets and session history are now written
  to a temporary file first and swapped in only once they're safely on disk. Each start also
  keeps a copy of the settings as `app_config.json.bak`. If the settings file is ever found
  damaged, the app sets it aside as `app_config.json.damaged-<time>`, loads the copy instead, and
  says so in the Activity Log.
- **The camera no longer becomes "unreachable" after the app has run for days.** The exe unpacks
  itself into Windows' temp folder at start, and some of those files are only used later. One is
  the video plugin needed to connect to the camera. Windows Storage Sense ("delete temporary
  files that my apps aren't using", which runs when disk space is low) deleted them from a running
  app. Every camera connection after that failed instantly with "Camera unreachable" until the app
  was restarted. The app now keeps all its unpacked files open while it runs, so temp cleaners
  can't delete them. Windows still removes the folder as usual when the app exits.

## [3.8.0] - 2026-11-07

### Added
- **Find button next to the camera's IP Address.** It searches the local network and lists the
  cameras that answer (IP address, model, MAC), and picking one fills in the address. A custom
  port you typed is kept. It uses ONVIF discovery, which most camera brands support, plus
  Hikvision's SADP, which covers Hikvision and OEMs such as Annke. That helps when you don't
  know the camera's IP, and above all when a camera on DHCP has moved to a new address.
- **Find recognises your camera after its address changes.** After each successful connection
  the app saves the camera's MAC address, which never changes, in `config\app_config.json`. If
  the router gives the camera a new IP, Find picks it out by its MAC, marks it "(your camera)",
  and says where it moved from and to. Use Selected then updates the address. This works even
  when another device has taken the old address. Existing setups learn the MAC on their first
  successful connection after upgrading. If the camera reports that it uses DHCP, the dialog
  also suggests reserving its address in the router.
- Find only sends the two read-only "who's there?" messages: it changes nothing on the camera and
  needs no password. It works only when the camera and PC are on the same network.

## [3.7.1] - 2026-10-23

### Fixed
- **The remote API no longer leaks memory on every request.** Each request is served on a new
  thread, and that thread scheduled its Tk work itself. Tcl allocates per-thread state on a
  thread's first Tk call and never frees it for Python threads, so every request leaked about
  17 KB and one handle. The NINA plugin's status panel polls `/status` every 3 seconds, which is
  about 0.5 GB a day. On a test rig left running for four weeks the app reached 11 GB and
  starved the PC of memory: PHD2's guide camera hung and the NINA sequence stalled behind it.
  Request threads now only queue their work, and the Tk thread runs it, so memory stays flat
  however long the panel polls. **If you run the NINA status panel on an older build, restart the
  app every few days until you upgrade.**

## [3.7.0] - 2026-09-26

### Added
- **The calendar now distinguishes how a night was captured.** Days captured by the astronomical
  scheduler stay green; days captured via the Start button or the remote API (NINA plugin) get
  their own plum color, with legend entries for both. **Hovering any captured day shows its
  sessions** — source (Scheduled / Manual / Remote), start–end times, frame count, and whether a
  video was created.

### Fixed
- **Manual and NINA nights could stay gray on the calendar until the app was restarted, and the
  history file could lose sessions.** The shared capture history was loaded twice, once per import
  path (`capture_history` and `src.capture_history`), so the session recorder and the calendar held
  different copies of the history file and each copy's save overwrote the other's. Every module now
  imports shared code the same way, so there is exactly one history in memory (and one copy of every
  other module in the exe). In 3.6.x the same double load reverted a scheduled night's "video
  created" mark when the next night was recorded.
- **The diagnostic log file no longer contains the Discord webhook URL.** Since v3.6.1, with
  "Write a log file" enabled, the config snapshot written at every capture start masked only
  password fields, so `discord_webhook_url` went into `logs\app.log` in clear text. A webhook URL
  lets anyone who has it post into that channel. The masker now also hides any config key whose
  name contains `webhook`, `token`, `secret`, or `key`. **If you have shared an `app.log` (or its
  rotated `app.log.1`–`.3` backups) from a build with a webhook configured, regenerate the webhook
  in Discord's channel settings and paste the new URL into the app.**
- **The app no longer crashes when a reconnect happens while the camera has stalled a read.** Every
  5-minute proactive reconnect (and every outage reconnect) released the stream handle even when the
  background reader thread was still blocked inside a read on it — a use-after-free in OpenCV's FFmpeg
  backend that killed the app with no Python traceback (Windows records it as an APPCRASH in
  `opencv_videoio_ffmpeg`, or later in `ntdll`). Present since the bufferless capture was introduced;
  it only needed the camera to stall at the wrong moment, and until v3.6.1's log file there was nothing
  to see but a vanished app. The reader thread now owns the handle and releases it once its in-flight
  read returns, so a stalled old session briefly lingers alongside the new one instead of crashing.
- **Manual and NINA/remote capture sessions are now recorded to capture history.** Previously only
  scheduler sessions were recorded — a day captured manually or via the NINA plugin was green only
  while its snapshot folder survived, and silently lost its calendar mark once "Delete snapshots
  after creating video" cleaned up. Every session now persists (with what started it), on both the
  Stop button and natural end-of-schedule/error stops. One exception: a manual session that saved
  no frames (a Start/Stop while testing) is not recorded, so it leaves no "failed" line behind;
  remote sessions are recorded even when empty, as evidence that an unattended night failed.
- Removed a calendar-wide tooltip that had never displayed (it queried a widget option `ttk.Frame`
  doesn't have, and died before the popup was built); the per-day hover details replace it.
- **Turning the frame counter overlay off now actually turns it off.** The counter was a field of
  the selected video preset, so unticking the checkbox saved nothing: scheduled and remote-API
  renders build their settings from the *saved* preset and kept stamping the counter onto every
  video, and each restart silently re-ticked the checkbox from the preset. The setting now lives
  in `config\app_config.json` (like the event-overlay options), is saved the moment the checkbox
  is toggled, and is honoured identically by every render path — scheduled sessions, videos
  created via the remote API, and the Export button.

### Changed
- **`user_data\capture_history.json` now keeps every session of a day** (previously one, last-wins:
  a short morning test could overwrite the real night's record), and each entry carries a `source`
  field. Existing files load unchanged; entries from older versions count as scheduled, which is
  what wrote them. Days whose only evidence is frames on disk (no history entry) now show plum
  rather than green — without a record there's no proof the schedule was involved. Note for anyone
  downgrading later: builds older than this release ignore the whole history file once it contains
  the new field, so keep a backup copy if you plan to roll back.
- **"Add frame counter overlay" is no longer part of video presets.** Presets saved by older
  versions that still carry the old `add_timestamp` field load fine — the stale field is ignored
  and dropped on the next preset save. After upgrading, anyone who *wants* the counter ticks the
  checkbox once; it then sticks for all renders until unticked.

## [3.6.1] - 2026-08-29

### Fixed
- **Cameras whose first frame takes longer than 5 seconds can now capture at all.** On some rigs
  (seen on a high-latency link with an H.265 camera) the stream opens fine but the first decodable
  frame arrives a fixed ~6 seconds later — deterministically just past the capture loop's 5-second
  read timeout. Every session died one second short of its first frame, forever: connect, fail at
  exactly 5s, reconnect, repeat all night with zero frames — while **Test Connection passed**,
  because it waits as long as the first frame needs. A freshly opened stream now gets a 15-second
  first-frame grace before the connection is judged dead; the steady-state timeout is unchanged.
- **A connection now only counts once it has delivered a frame.** Reconnects used to be declared
  successful as soon as the stream *opened*, so against a camera that opens but never feeds frames
  the escalating outage backoff never engaged and the camera was reopened every ~12 seconds all
  night. Open-but-frameless is now a failed attempt like any other, and the backoff paces retries.
- **Test Connection now reports timing** — `(open X.Xs, first frame +Y.Ys)` — so a slow-to-first-frame
  camera is diagnosable from the success message alone.
- **Log messages arriving from background threads (remote API, session events, video export) no
  longer touch the UI off the main thread** — a latent crash risk; they are now marshalled onto the
  Tk main loop.

### Added
- **Optional diagnostic log file** (Integrations tab → Application → *Write a log file*). Writes a
  detailed log to `logs\app.log` beside the app (rotating, ~5 MB × 3 files kept): everything the
  Activity Log and Export Log show, plus fine-grained DEBUG detail from every part of the app —
  stream opens with timing, per-frame saves, state transitions, the exact (password-masked)
  configuration each capture session starts with, render pipeline steps and the full FFmpeg
  command, remote API requests, scheduler decisions, and settings changes. Each line carries the
  area (`rtsp.capture`, `rtsp.export`, …) and the thread it came from, and the file opens with the
  app version that wrote it. Off by default; turn it on when reporting a problem, reproduce it, and
  send the `logs` folder. Deliberately quiet paths: mouse-hover tooltips, the once-a-second status
  tick, and the per-frame stream reader log only meaningful transitions, so a night's log stays
  readable instead of drowning in repeats.

## [3.6.0] - 2026-08-17

### Added
- **MQTT broker delivery for the nightly video.** The Integrations tab's Discord Upload section
  is now **Video Delivery**, with a **Delivery method** dropdown: *Discord webhook* (unchanged)
  or *MQTT broker*. With MQTT the finished video is published to `<base>/metadata` (JSON) and
  then `<base>/video` (raw bytes) instead of being uploaded — so a capture PC with **no internet**
  can hand the video to a local broker and let another machine relay it. Broker host/port,
  credentials, base topic, QoS and TLS are configurable; the existing size limit, auto quality
  reduction and delete-after options apply to both methods. Existing configs keep uploading to
  Discord — the new setting defaults to `discord`.
- **Folder Rollover Hour is now editable in the app** (Capture tab → Capture Settings, next to
  Output Folder). Frames saved before this hour go into the previous day's folder, so an overnight
  session stays in one folder. Previously it could only be changed by hand-editing
  `config/app_config.json`. Locked while capture is running.

### Changed
- **All renders now name videos `timelapse-YYYY-MM-DD.<ext>`.** The scheduled-stop render, remote
  `/video/create`, and the scheduler's nightly auto-video used `timelapse_YYYYMMDD` while the
  Video Export tab suggested the dashed form — two formats side by side in the output folder.
  Everything now uses the dashed name (the companion `.events.csv` follows automatically).
- **Renders driven by a session start time are now session-aware.** `POST /video/create` with
  `since` (and no `date`), the scheduled-stop render, and the scheduler's nightly auto-video now
  cover **every** date folder from the session's start onward — merged into one video, sorted by
  capture time, with events picked up from each folder touched — instead of assuming the newest
  folder holds the whole session. A session that crosses the rollover hour renders whole; whatever
  rollover hour you pick, videos come out right. The nightly auto-video consequently renders
  **exactly the session**: frames captured earlier the same day (e.g. an afternoon framing check)
  are no longer swept into — or deleted with — the night's video.

### Fixed
- **An Integrations setting typed just before closing the app is no longer lost.** Those fields
  save when they lose focus or you press Enter — neither of which happens if you close the
  window while still in the field, so the last thing you typed (a broker host, a webhook URL,
  the API port) was silently discarded. The tab is now flushed to `config/app_config.json` as
  part of shutdown.
- **A delivered video now always keeps its own name.** When a video was re-encoded to fit the
  size limit, it was sent under the scratch encode's name — `discord_crf32.mp4` — so every
  night's Discord post (and every MQTT `filename`) looked identical and would overwrite the
  previous one if saved. It is now always `timelapse-YYYY-MM-DD.<ext>`, with the extension
  following the bytes actually sent.
- **A camera outage no longer ends the session.** Capture used to give up after 3 quick reconnect
  attempts (~4 seconds) and stop with an error — a brief stream failure could silently end an
  overnight session hours early. The engine now keeps retrying with escalating backoff (5s up to
  2 minutes between attempts, shown as an orange "Reconnecting" status) until capture is stopped
  or the schedule window ends. A camera that is down when the session *starts* is retried the
  same way instead of failing after the first few attempts.
- **A scheduled stop's "create video" now survives capture ending early.** If the session stops
  on its own (outage, window end, error) while a `/capture/schedule` stop with `create_video` is
  pending, the session is rendered immediately — previously the render was cancelled along with
  the stop timer, so a mid-night failure produced no video at all.
- **"Delete snapshots after creating video" now deletes exactly the frames that went into the
  video**, not the whole date folder. Previously a `since`-filtered render (one session among
  several sharing a folder) deleted the entire folder, destroying frames that were never in any
  video. A folder is removed only once nothing but its `events.jsonl` remains; folders still
  holding other frames are kept, events file included.

## [3.6.0] - 2026-07-25

### Changed
- **"Delete snapshots after creating video" moved to the Video Export tab, and now applies to every
  video.** It previously lived on the Scheduling tab but was only honoured by scheduled sessions and
  by videos created through the remote API — never by the Video Export tab's own Export button. That
  meant a setting on the scheduling page was silently deleting frames for people driving the app
  from NINA (who never open that tab, since the scheduler and the remote API are mutually
  exclusive), while not doing anything for the button most obviously associated with making a video.
  All three paths now honour it. Exports started from the Video Export tab **ask for confirmation
  first**; scheduled and remote renders don't, as they run unattended. Your existing setting is
  migrated automatically.

### Fixed
- The Video Export tab wrote its "last used output folder" to a stray `camera_config.json` in the
  working directory instead of the app's real config, so the folder never persisted after a manual
  export.

### Added
- **Session events and event overlays** ([#15](https://github.com/HiranD/RTSP-Timelapse-Capture/issues/15)).
  External programs can now tell the app what happened during the night, and have it show up on the
  timelapse:
  - **`POST /events`** on the Remote Control API records a timestamped event —
    `{"title": "Autofocus Complete", "detail": "HFR 2.31 -> 1.62", "category": "autofocus"}`.
    `GET /events` lists what the current session has recorded. No new port or setting: the existing
    **Integrations → Remote Control** toggle governs it. Events are accepted only while capture is
    running (there are no frames to attach them to otherwise); the endpoint returns **409** when
    stopped, which callers should treat as "skip" rather than an error.
  - Events are appended to **`events.jsonl`** in that night's snapshot folder, beside the frames
    they describe.
  - **Overlay session events** on the **Video Export** tab burns them into the video as captions at
    the point in the night they happened, holding for a configurable few seconds of finished video.
  - **The imaging target is drawn as a standing label in the bottom-right corner**, not as a
    caption. A target applies to a whole stretch of footage rather than a moment, so it persists on
    every frame until it changes — you can scrub anywhere and see what was being imaged. Target
    events still appear in the events CSV. Note that a session with a target means every frame is
    re-encoded during export, since the label is on all of them.
  - **Write events CSV** (also on the Video Export tab, and independent of the overlay) writes a
    **`<video-name>.events.csv`** next to the rendered video, with both the wall-clock time and the
    video timecode of each event — so a session can be lined up against the footage or imported
    into a video editor. Off by default. Note that `events.jsonl` sits inside the snapshot folder
    and is deleted with it when *Delete snapshots after video* is enabled, so with that on and this
    off a session's events are not retained anywhere.
  - See [`examples/README.md`](examples/README.md) for the endpoint reference and
    `examples/nina_send_event.ps1` for a ready-made sender.
  - The **RTSP Timelapse Control** NINA plugin (1.5.0+) sends these automatically: add its
    *Report Timelapse Events* trigger to a sequence and autofocus runs, filter changes, meridian
    flips, target changes and guiding loss are reported as they happen.

### Fixed
- **A UTF-8 BOM in `app_config.json` no longer wipes every setting.** Editing the config in
  Notepad, or writing it from PowerShell, prepends a byte-order mark; the loader read the file
  with the system locale encoding and failed on it, and because a failed load falls back to
  defaults the result was silent and total — camera, output folders and API port all appeared to
  reset themselves, and videos started landing in the app's working directory instead of the
  configured export folder. The file is now read as `utf-8-sig` (BOM tolerated) and written as
  plain UTF-8, which also stops non-ASCII paths being mangled on save.

## [3.5.0] - 2026-07-24

### Added
- **Start Now** on the Capture tab. The Capture Window now offers a **Start** choice — *At time*
  (wait until the Start Time, as before) or *Now* (begin capturing immediately). "Now" still
  auto-stops at the End Time, and **Stop** ends it early at any point. No more setting a Start Time
  in the past just to start right away. The choice is session-only and defaults to *At time*, so
  scheduled behavior is unchanged.
- **Reorganized Capture tab.** The single "Camera Configuration" box is split into three clearer
  groups — **Camera** (connection), **Capture Window** (when capture runs), and **Capture Settings**
  (how it captures) — so the schedule fields no longer sit under a "camera" heading.

### Fixed
- **Stream Path is finally used** ([#16](https://github.com/HiranD/RTSP-Timelapse-Capture/issues/16)).
  The RTSP URL was built with a hardcoded `/stream1` and the configured **Stream Path** was
  discarded, so every camera serving a different path — Hikvision `/Streaming/Channels/101`, Dahua
  `/cam/realmonitor?channel=1&subtype=0`, UniFi `/s0` — failed to connect no matter what you typed,
  in both **Test Connection** and **Start Capture**. The path is now used exactly as entered
  (query strings included); a blank field falls back to `/stream1`, and a missing leading slash is
  added for you.
- The URL is no longer mangled by a `?tcp` suffix, which turned a Dahua path into a doubled query
  string. It was never a real RTSP or FFmpeg option — transport is set by the FFmpeg options the app
  applies at startup, not by anything in the URL.
- The **Activity Log** now prints the stream URL being opened, with the password masked, for both
  Test Connection and Start Capture. A wrong path used to fail with no indication of what was
  actually dialled.
- A config file containing settings this version no longer has is no longer rejected outright.
  Previously one unknown key failed the entire load and silently reset every setting to defaults;
  unknown keys are now ignored and disappear on the next save.

### Removed
- The **Force TCP** checkbox (and its `camera.force_tcp` config key). It never switched transport —
  TCP is applied unconditionally to every connection through `OPENCV_FFMPEG_CAPTURE_OPTIONS` — so
  its only effect was appending the bogus `?tcp`. Behavior is unchanged: connections were always
  TCP, ticked or not. Existing config files load fine and the stale key is dropped automatically.

### Note when upgrading
If you previously typed a wrong Stream Path while troubleshooting a camera that also happens to
serve `/stream1`, that camera was connecting by accident and will now fail, because your setting is
finally being honored. The Activity Log shows the exact URL — correct the field, or clear it to fall
back to `/stream1`.

## [3.4.0] - 2026-06-28

### Added
- **Remote Control HTTP API** (opt-in, localhost-only) so external software (e.g. **N.I.N.A.**) can
  drive capture — enable it on the Integrations tab → Remote Control. Bound to `127.0.0.1` with no
  auth token; mutually exclusive with automatic scheduling (enforced in the UI). Endpoints:
  `GET /health`, `GET /status`, `POST /capture/start`, `POST /capture/stop`,
  `POST /capture/schedule`, `POST /video/create`.
- **`/capture/schedule`** — starts capture if needed and arms an app-owned timer that auto-stops at
  a given time (and optionally renders the video), so the stop fires regardless of the external
  sequence.
- **`/video/create`** — trigger video creation for the newest or a given session, with an optional
  `since` filter so one session renders cleanly when several share a date folder.
- **`/status`** exposes `session_start_time` so a client can render exactly the current/most-recent
  session (read it, pass it back as `since`).
- Ready-to-use NINA example scripts (`.bat` + a PowerShell variant) bundled under `examples/`, with
  setup steps in `examples/README.md`.

## [3.3.0] - 2026-06-20

### Added
- New **Integrations** tab consolidating optional, set-once integrations and unattended-operation
  options (Discord upload + application/startup options), with hover tooltips on every control.
- Discord webhook upload: automatically posts the generated timelapse video to a Discord
  channel after each night's session, with a configurable max upload size, optional auto
  quality reduction (re-encodes to fit the limit), and an export-resolution selector.
- Option to delete the generated video file after a successful Discord webhook upload.
  - Configurable on the Integrations tab under Discord Upload.
  - Config key: `astro_schedule.delete_video_after_discord_upload`.
- Option to keep the re-encoded copy that was uploaded to Discord — saved as a date-stamped file
  inside the `.discord_encode` folder instead of being deleted (config key
  `astro_schedule.discord_keep_reencoded`).
- **Minimize to tray** option (Integrations tab): hides the window to the system tray instead of the
  taskbar — the app can start minimized in the tray on launch, and the minimize button also sends it
  there (config key `ui.minimize_to_tray`).
- Custom application icon (`assets/icon.svg`) for the window, taskbar, tray, and executable, with a
  build script (`scripts/build_icon.py`) to regenerate `icon.ico`/`icon.png` from the SVG.

### Changed
- "Start automatically when Windows starts" (added in v3.2.0) moved from the Scheduling tab to the
  new Integrations tab.

## [3.2.1] - 2026-05-30
### Fixed
- Scheduler status label could get stuck on "Capturing" after a scheduled session ended; it now
  reflects the scheduler's real state via a corrected stop sequence and periodic refresh.

## [3.2.0] - 2026-05-29
- Initial changelog entry created from README version history.

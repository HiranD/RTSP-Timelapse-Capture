"""
RTSP Timelapse Capture System - GUI Application
Phase 3.5: Video Export Feature Added

A Tkinter-based GUI for managing RTSP camera timelapse captures with live preview
and video export capabilities.
"""

import os
import sys
import re
import json
import logging
import logging.handlers
import mimetypes
import uuid
import urllib.request
import urllib.error
import subprocess
import shutil
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, filedialog
import threading
import queue
from datetime import datetime
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageTk
import numpy as np


def get_app_base_dir() -> Path:
    """Get the application's base directory (where exe or main script is located)."""
    if getattr(sys, 'frozen', False):
        # Running as PyInstaller bundle - use exe's directory
        return Path(sys.executable).parent
    else:
        # Running from source - use src's parent directory
        return Path(__file__).parent.parent


def get_config_path() -> Path:
    """Get the path to the config file."""
    return get_app_base_dir() / "config" / "app_config.json"


def video_filename(date_str: str, fmt: str) -> str:
    """Output name for a render of YYYYMMDD `date_str`.

    Dashed for readability, and the one convention every render path shares -
    the Video Export tab suggests the same shape from the first frame's date.
    """
    return f"timelapse-{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}.{fmt}"


def get_resource_path(relative: str) -> Path:
    """Resolve a bundled resource (e.g. assets/icon.ico).

    PyInstaller one-file builds extract bundled data to a temp dir exposed as
    ``sys._MEIPASS`` (not the exe's folder), so check that first. From source,
    resolve relative to the repo root (src's parent).
    """
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / relative
    return Path(__file__).parent.parent / relative


def get_app_icon_path() -> Path:
    """Path to the application icon (.ico)."""
    return get_resource_path("assets/icon.ico")

from app_logging import get_logger, mask_secrets
from config_manager import ConfigManager
from capture_engine import CaptureEngine, CaptureState, effective_date
from video_export_panel import VideoExportPanel
from scheduling_panel import SchedulingPanel
from integrations_panel import IntegrationsPanel
from video_export_controller import VideoExportController
from preset_manager import PresetManager
from tooltip import ToolTip
from capture_tooltips import CAPTURE_TOOLTIPS
from camera_discovery import discover, entry_host, lookup_mac, match_configured, replace_host
from capture_history import get_capture_history
from remote_api import RemoteControlServer
from event_log import EventLog
import startup_manager
from unpacked_files import protect_unpacked_files

# App version reported by the remote API's /health endpoint. Keep in sync with
# src/__init__.py / version_info.txt on release.
APP_VERSION = "3.8.0"

# Activity-log level names -> logging module levels, for the optional file log.
_FILE_LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "SUCCESS": logging.INFO,
}

# App-level detail (user actions, session parameters) for the file log.
_LOG = get_logger("app")

# How often the Tk main loop runs work queued by background threads (_post_to_ui).
_UI_PUMP_MS = 50

# Configure FFmpeg environment for Annke camera compatibility
# These settings improve RTSP stream stability for IP cameras
os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = (
    'rtsp_transport;tcp|'           # Force TCP transport for reliability
    'stimeout;5000000|'             # Socket timeout: 5 seconds (in microseconds)
    'rw_timeout;10000000|'          # Read/write timeout: 10 seconds
    'rtsp_flags;prefer_tcp|'        # Prefer TCP over UDP
    'buffer_size;1024000|'          # Increase buffer for network jitter
    'max_delay;500000'              # Max demux delay: 0.5 seconds
)


def resolve_start_time(mode: str, now: datetime, configured: str) -> str:
    """Return the start_time (HH:MM) the capture engine should use.

    'now' -> the current minute (floored, so it is <= now: the engine starts
    immediately and the End Time still bounds the session). Any other mode ->
    the configured value unchanged.
    """
    return now.strftime("%H:%M") if mode == "now" else configured


class RTSPTimelapseGUI:
    """Main GUI application for RTSP timelapse capture"""

    def __init__(self, root):
        self.root = root
        # Work handed to the Tk thread by background threads (see _post_to_ui).
        # Pumping starts before anything below can spawn a thread that logs.
        self._ui_calls = queue.SimpleQueue()
        self._pump_ui_calls()
        # Camera host whose MAC was last looked up (see _learn_camera_mac).
        self._mac_lookup_host = None
        self.root.title("RTSP Timelapse Capture System")
        self.root.geometry("1200x900")
        self.root.minsize(1000, 850)
        self._set_window_icon()

        # Configuration and engine
        self.config_manager = ConfigManager()
        self.capture_engine = None
        self.is_capturing = False
        self.remote_server = None
        # App-owned timer for a scheduled (/capture/schedule) auto-stop.
        self._sched_cancel = None
        self._sched_thread = None
        # (create_video, since) while a scheduled stop is armed, else None. Kept
        # outside the waiter closure so a natural stop (camera outage, window
        # end) can still honour the render instead of losing it with the timer.
        self._sched_pending = None
        self.tray_icon = None
        self.pystray = None
        self._pystray_available = None

        # Preview variables
        self.preview_enabled = tk.BooleanVar(value=self.config_manager.ui.preview_enabled)
        self.current_preview_image = None
        self.preview_photo = None

        # Statistics
        self.total_captures = 0
        self.failed_captures = 0
        self.session_start_time = None
        # What started the current/last session ("scheduled"|"remote"|"manual");
        # None until the first start. Drives capture-history recording on stop.
        self._session_source = None
        # When the current/last session's first frame arrived (set by the
        # engine's frame callback). In "At time" start mode the engine can wait
        # hours between the Start click and the first frame, so this - not the
        # click - is what dates the session in capture history.
        self._first_frame_time = None

        # Load existing config if available
        self.load_config()

        # Optional file log (Integrations tab). The root "rtsp" logger always
        # exists - log_message and every module's get_logger(area) child write
        # to it unconditionally, and the attached handler is what turns writing
        # on. NullHandler so that with file logging off, records go nowhere
        # instead of hitting logging's last-resort stderr handler; the WARNING
        # level makes the app-wide DEBUG detail calls near-free while off
        # (_set_file_logging raises it to DEBUG). The handler is re-adopted from
        # the (process-wide) named logger so a re-created GUI can't attach a
        # duplicate.
        self._file_logger = get_logger()
        self._file_logger.setLevel(logging.WARNING)
        self._file_logger.propagate = False
        if not any(isinstance(h, logging.NullHandler) for h in self._file_logger.handlers):
            self._file_logger.addHandler(logging.NullHandler())
        self._file_log_handler = next(
            (h for h in self._file_logger.handlers
             if isinstance(h, logging.handlers.RotatingFileHandler)), None)
        # Enabled before the widgets exist on purpose, so the startup sequence
        # (remote API listening, tray, scheduler restore) reaches the file; a
        # failure is reported once the Activity Log can show it (below).
        file_logging_error = None
        if self.config_manager.ui.file_logging:
            ok, err = self._set_file_logging(True)
            if not ok:
                file_logging_error = err

        # Started once file logging is on, so its result reaches the log file.
        protect_unpacked_files()

        # Build GUI
        self.create_widgets()
        self.setup_callbacks()
        self.setup_keyboard_shortcuts()

        if file_logging_error:
            self.log_message("WARNING", f"Could not enable file logging: {file_logging_error}")
            self.integrations_panel.sync_file_logging_enabled(False)
        # A damaged settings file (e.g. after a power cut) was set aside at load.
        if self.config_manager.load_warning:
            self.log_message("WARNING", self.config_manager.load_warning)

        # Update status initially
        self.update_status()

        # Setup tray icon and optionally start minimized
        self.setup_system_tray()
        if self.config_manager.ui.minimize_to_tray:
            self.root.after(100, self.hide_window_to_tray)

        # When "Minimize to tray" is enabled, the native minimize button hides
        # the window to the tray instead of the taskbar.
        self.root.bind("<Unmap>", self._on_minimize)

        # If "Start with Windows" is on, ensure its registry entry points at this
        # exe — self-heals after an upgrade/move so auto-start keeps working.
        try:
            if startup_manager.sync():
                self.log_message("INFO", "Updated 'Start with Windows' to the current app location.")
        except Exception:
            pass

    def create_widgets(self):
        """Create all GUI widgets with tabbed interface"""

        # Configure root grid
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)

        # Create notebook (tabbed interface)
        self.notebook = ttk.Notebook(self.root)
        self.notebook.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S), padx=5, pady=5)

        # Tab 1: Capture (existing functionality)
        self.capture_tab = ttk.Frame(self.notebook, padding="10")
        self.notebook.add(self.capture_tab, text="  Capture  ")
        self.create_capture_tab()

        # Tab 2: Video Export
        self.video_export_panel = VideoExportPanel(
            self.notebook,
            default_snapshots_dir=self.config_manager.capture.output_folder,
            config_manager=self.config_manager
        )
        self.notebook.add(self.video_export_panel, text="  Video Export  ")

        # Tab 3: Scheduling
        self.scheduling_panel = SchedulingPanel(
            self.notebook,
            config_manager=self.config_manager
        )
        self.notebook.add(self.scheduling_panel, text="  Scheduling  ")

        # Tab 4: Integrations (Discord upload + application/startup options)
        self.integrations_panel = IntegrationsPanel(
            self.notebook,
            config_manager=self.config_manager
        )
        self.notebook.add(self.integrations_panel, text="  Integrations  ")

        # Bind tab change event for auto-save
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        # Set up scheduling panel callbacks
        self.scheduling_panel.set_callbacks(
            start_capture=self.start_capture,
            stop_capture=self.stop_capture,
            create_video=self._scheduler_create_video,
            log=self.log_message
        )

        # Restore scheduler enabled state from last session (must be after set_callbacks)
        self.scheduling_panel.restore_scheduler_state()

        # Route Integrations-tab messages (e.g. start-with-Windows) to the main log
        self.integrations_panel.set_log_callback(self.log_message)

        # Let the Integrations tab's "Write a log file" checkbox attach/detach
        # the file handler live.
        self.integrations_panel.set_file_logging_callback(self._set_file_logging)

        # Set up video export panel callback to get current snapshots dir from Capture tab
        self.video_export_panel.set_snapshots_dir_callback(
            lambda: self.output_entry.get()
        )

        # Remote-control HTTP API + mutual exclusion with the scheduler.
        # (After both panels exist and the scheduler state is restored.)
        self._setup_remote_api()

    def _encode_multipart_formdata(self, fields):
        """Encode a multipart/form-data request body.

        Each field is a ``(name, value)`` pair. A simple field's value is
        bytes/str; a file field's value is a ``(filename, content, content_type)``
        tuple. Branch on the value type — both pairs are length 2, so a length
        check cannot tell them apart.
        """
        boundary = uuid.uuid4().hex
        body = bytearray()

        for name, value in fields:
            if isinstance(value, tuple):
                filename, content, content_type = value
                content_bytes = content if isinstance(content, (bytes, bytearray)) else content.encode('utf-8')
                body.extend(f"--{boundary}\r\n".encode('utf-8'))
                body.extend(
                    f"Content-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
                    .encode('utf-8')
                )
                body.extend(f"Content-Type: {content_type}\r\n\r\n".encode('utf-8'))
                body.extend(content_bytes)
                body.extend(b"\r\n")
            else:
                value_bytes = value if isinstance(value, (bytes, bytearray)) else str(value).encode('utf-8')
                body.extend(f"--{boundary}\r\n".encode('utf-8'))
                body.extend(f"Content-Disposition: form-data; name=\"{name}\"\r\n\r\n".encode('utf-8'))
                body.extend(value_bytes)
                body.extend(b"\r\n")

        body.extend(f"--{boundary}--\r\n".encode('utf-8'))
        content_type = f"multipart/form-data; boundary={boundary}"
        return bytes(body), content_type

    def _reencode_for_discord(self, output_file: Path, max_size_mb: int) -> Path:
        """
        Re-encode video with progressively lower quality if it exceeds Discord size limit.
        Uses FFmpeg directly with quality degradation sequence.
        
        Args:
            output_file: Original video file path
            max_size_mb: Maximum allowed size in MB
        
        Returns:
            Path to Discord-compatible video (original or re-encoded)
        """
        file_size_mb = output_file.stat().st_size / (1024 * 1024)
        if file_size_mb <= max_size_mb:
            return output_file  # Already under limit

        self.log_message(
            "INFO",
            f"[Discord] Video {file_size_mb:.1f} MB exceeds limit {max_size_mb} MB. Re-encoding..."
        )

        try:
            discord_folder = None
            from ffmpeg_wrapper import FFmpegWrapper

            ffmpeg_wrapper = FFmpegWrapper()
            ffmpeg_path = ffmpeg_wrapper.ffmpeg_path
            
            if not ffmpeg_path:
                raise RuntimeError("FFmpeg not found")

            discord_folder = output_file.parent / ".discord_encode"
            discord_folder.mkdir(parents=True, exist_ok=True)

            # Get Discord settings
            discord_res = self.config_manager.astro_schedule.discord_export_resolution
            resolution_map = {
                "720p": "1280:720",
                "480p": "854:480",
                "360p": "640:360",
                "original": None
            }
            target_scale = resolution_map.get(discord_res)

            # Quality degradation sequence (CRF values: lower = better quality, larger file)
            quality_sequence = [20, 25, 28, 32, 35, 40, 45]

            for crf in quality_sequence:
                discord_file = discord_folder / f"discord_crf{crf}.mp4"
                
                self.log_message(
                    "INFO",
                    f"[Discord] Attempting encode: CRF {crf} {target_scale or 'original resolution'}..."
                )

                # Build FFmpeg command for re-encoding
                cmd = [ffmpeg_path, "-i", str(output_file), "-c:v", "libx264", "-preset", "fast"]
                cmd.extend(["-crf", str(crf)])
                
                # Add resolution scaling if needed
                if target_scale:
                    cmd.extend(["-vf", f"scale={target_scale}"])
                
                cmd.extend(["-c:a", "aac", "-y", str(discord_file)])

                try:
                    result = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        timeout=300  # 5 minute timeout per encoding attempt
                    )

                    if result.returncode != 0:
                        self.log_message(
                            "WARNING",
                            f"[Discord] CRF {crf} encode failed. Trying next quality..."
                        )
                        try:
                            discord_file.unlink(missing_ok=True)
                        except Exception:
                            pass
                        continue

                except subprocess.TimeoutExpired:
                    self.log_message(
                        "WARNING",
                        f"[Discord] CRF {crf} encode timed out. Trying next quality..."
                    )
                    try:
                        discord_file.unlink(missing_ok=True)
                    except Exception:
                        pass
                    continue

                # Check resulting file size
                new_size_mb = discord_file.stat().st_size / (1024 * 1024)
                self.log_message(
                    "INFO",
                    f"[Discord] CRF {crf} result: {new_size_mb:.1f} MB (limit: {max_size_mb} MB)"
                )

                if new_size_mb <= max_size_mb:
                    self.log_message(
                        "INFO",
                        f"[Discord] Re-encoded successfully. Using quality level CRF {crf}"
                    )
                    return discord_file

                # Still too large — drop this copy before trying the next quality step,
                # so oversized encodes don't pile up in .discord_encode/ during the loop.
                try:
                    discord_file.unlink(missing_ok=True)
                except Exception:
                    pass

            # All qualities failed or still too large
            self.log_message(
                "WARNING",
                f"[Discord] Could not reduce video below {max_size_mb} MB. Upload will be skipped."
            )
            
            # Cleanup temp folder
            try:
                shutil.rmtree(discord_folder)
            except Exception:
                pass
            
            return output_file

        except Exception as e:
            self.log_message(
                "ERROR",
                f"[Discord] Re-encoding failed: {str(e)}. Using original file."
            )
            if discord_folder is not None and discord_folder.exists():
                shutil.rmtree(discord_folder, ignore_errors=True)
            return output_file

    def _send_discord_webhook(self, output_file: Path, date_str: str) -> bool:
        """Send the generated video file to a Discord webhook."""
        webhook_url = self.config_manager.astro_schedule.discord_webhook_url.strip()
        if not webhook_url:
            return False

        max_size_mb = self.config_manager.astro_schedule.discord_max_video_size_mb
        if max_size_mb <= 0:
            max_size_mb = 8

        if not output_file.exists():
            self.log_message("ERROR", f"Discord upload failed: video file not found: {output_file}")
            return False

        # Check if auto quality reduction is enabled
        auto_quality_reduce = self.config_manager.astro_schedule.discord_auto_quality_reduction
        file_size_mb = output_file.stat().st_size / (1024 * 1024)

        # The file we actually upload may be a re-encoded temp copy living in a
        # ".discord_encode" scratch folder. Track it so we can always clean up.
        upload_file = output_file
        temp_dir = None

        try:
            # If file is too large and auto-reduce is enabled, try re-encoding
            if auto_quality_reduce and file_size_mb > max_size_mb:
                upload_file = self._reencode_for_discord(output_file, max_size_mb)
                if upload_file != output_file:
                    temp_dir = upload_file.parent
                file_size_mb = upload_file.stat().st_size / (1024 * 1024)

            if file_size_mb > max_size_mb:
                self.log_message(
                    "WARNING",
                    f"Discord upload skipped: {upload_file.name} is {file_size_mb:.1f} MB, exceeds limit {max_size_mb} MB"
                )
                return False

            self.log_message("INFO", f"Uploading video to Discord ({file_size_mb:.1f} MB)...")

            mime_type, _ = mimetypes.guess_type(str(upload_file))
            if not mime_type:
                mime_type = "application/octet-stream"

            with upload_file.open('rb') as f:
                file_bytes = f.read()

            payload = json.dumps({
                "content": f"Timelapse video completed for {date_str}",
                "username": "RTSP Timelapse Bot"
            }).encode('utf-8')

            # Always deliver under the render's own name - uploading the scratch
            # encode as "discord_crf32.mp4" made every night's post look identical.
            # Stem from the render, suffix from what is actually being sent, so a
            # re-encoded .webm render is still labelled .mp4.
            delivered_name = output_file.stem + upload_file.suffix

            fields = [
                ("payload_json", ("payload.json", payload, "application/json")),
                ("file", (delivered_name, file_bytes, mime_type))
            ]
            body, content_type = self._encode_multipart_formdata(fields)

            request = urllib.request.Request(webhook_url, data=body, method="POST")
            request.add_header("Content-Type", content_type)
            request.add_header("User-Agent", "RTSP-Timelapse-Capture")

            with urllib.request.urlopen(request, timeout=60) as response:
                # urlopen raises HTTPError for any non-2xx response (handled by the
                # except below), so reaching here means the upload succeeded.
                self.log_message("INFO", "Discord upload successful")
                # Optionally keep the re-encoded copy that was just uploaded, as a
                # date-stamped file inside .discord_encode (the finally below then
                # only clears the scratch attempts, not this kept copy).
                if (self.config_manager.astro_schedule.discord_keep_reencoded
                        and temp_dir is not None and upload_file != output_file):
                    try:
                        kept = temp_dir / output_file.name
                        upload_file.replace(kept)
                        self.log_message("INFO", f"Kept Discord copy: {kept}")
                    except Exception as e:
                        self.log_message("WARNING", f"Could not keep Discord copy: {e}")
                return True

        except urllib.error.HTTPError as e:
            self.log_message("ERROR", f"Discord upload failed: HTTP {e.code} {e.reason}")
        except urllib.error.URLError as e:
            self.log_message("ERROR", f"Discord upload failed: {e.reason}")
        except Exception as e:
            self.log_message("ERROR", f"Discord upload error: {e}")
        finally:
            # Clean up the re-encode scratch folder: always drop the scratch attempts,
            # then remove the folder only if it is now empty. This preserves any kept
            # date-stamped copies (even if "keep re-encoded" was turned off afterwards)
            # while never leaving stray temp files behind.
            if temp_dir is not None and temp_dir.name == ".discord_encode" and temp_dir.exists():
                try:
                    for f in temp_dir.glob("discord_crf*.mp4"):
                        f.unlink(missing_ok=True)
                    if not any(temp_dir.iterdir()):
                        temp_dir.rmdir()
                except Exception:
                    pass

        return False

    def _send_mqtt(self, output_file: Path, date_str: str) -> bool:
        """Publish the finished video to the configured MQTT broker.

        For rigs with no internet: nothing is uploaded from here, the video is
        published to a local broker and an external consumer relays it onward.
        Metadata goes out first on <base>/metadata, then the raw bytes on
        <base>/video.

        Short-lived connection: connect, publish, confirm, disconnect. The size
        limit and auto-reduce settings are shared with the Discord path, so the
        same .discord_encode scratch dir and cleanup contract apply.
        """
        cfg = self.config_manager.astro_schedule
        host = cfg.mqtt_broker_host.strip()
        if not host:
            self.log_message("WARNING", "[MQTT] No broker host configured; delivery skipped")
            return False

        if not output_file.exists():
            self.log_message("ERROR", f"[MQTT] Delivery failed: video file not found: {output_file}")
            return False

        # Imported here (not at module scope) so the app still runs without
        # paho-mqtt installed; the .spec lists it in hiddenimports for the exe.
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            self.log_message("ERROR", "[MQTT] paho-mqtt is not installed; delivery skipped")
            return False

        max_size_mb = cfg.discord_max_video_size_mb
        if max_size_mb <= 0:
            max_size_mb = 8
        file_size_mb = output_file.stat().st_size / (1024 * 1024)

        # As on the Discord path, what we publish may be a re-encoded temp copy
        # living in a ".discord_encode" scratch folder. Track it for cleanup.
        upload_file = output_file
        temp_dir = None

        try:
            if cfg.discord_auto_quality_reduction and file_size_mb > max_size_mb:
                upload_file = self._reencode_for_discord(output_file, max_size_mb)
                if upload_file != output_file:
                    temp_dir = upload_file.parent
                file_size_mb = upload_file.stat().st_size / (1024 * 1024)

            if file_size_mb > max_size_mb:
                self.log_message(
                    "WARNING",
                    f"[MQTT] Delivery skipped: {upload_file.name} is {file_size_mb:.1f} MB, "
                    f"exceeds limit {max_size_mb} MB"
                )
                return False

            with upload_file.open('rb') as f:
                video_bytes = f.read()

            base_topic = cfg.mqtt_base_topic.strip().strip('/') or "rtsp-timelapse"
            qos = cfg.mqtt_qos if cfg.mqtt_qos in (0, 1) else 1
            # Always the render's own name, never the scratch encode's
            # ("discord_crf32.mp4") - a consumer saving by this name would
            # otherwise overwrite the same file every night. Stem from the render,
            # suffix from what is actually published (a re-encoded .webm is .mp4).
            delivered_name = output_file.stem + upload_file.suffix
            metadata = json.dumps({
                "message": f"Timelapse video completed for {date_str}",
                "filename": delivered_name,
                "date": date_str,
                "size_bytes": len(video_bytes),
            })

            self.log_message(
                "INFO",
                f"[MQTT] Publishing video to {host}:{cfg.mqtt_broker_port} on "
                f"{base_topic}/video ({file_size_mb:.1f} MB, QoS {qos})..."
            )

            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
            if cfg.mqtt_username:
                client.username_pw_set(cfg.mqtt_username, cfg.mqtt_password)
            if cfg.mqtt_use_tls:
                client.tls_set()

            try:
                client.connect(host, cfg.mqtt_broker_port, keepalive=30)
                # Required: without the network loop running, the QoS-1 PUBACK is
                # never read and wait_for_publish() blocks until its timeout.
                client.loop_start()
                try:
                    info_meta = client.publish(
                        f"{base_topic}/metadata", metadata, qos=qos, retain=False)
                    info_meta.wait_for_publish(timeout=30)
                    info_video = client.publish(
                        f"{base_topic}/video", video_bytes, qos=qos, retain=False)
                    info_video.wait_for_publish(timeout=120)
                finally:
                    # disconnect first so the DISCONNECT packet is still written by
                    # the running loop, then join the loop thread.
                    client.disconnect()
                    client.loop_stop()
            except (OSError, ValueError, RuntimeError) as e:
                self.log_message("ERROR", f"[MQTT] Delivery failed: {e}")
                return False

            # wait_for_publish() returns None, so confirmation has to be read back.
            if not (info_meta.is_published() and info_video.is_published()):
                self.log_message("ERROR", "[MQTT] Broker did not confirm publish (timeout)")
                return False

            self.log_message("INFO", "[MQTT] Video published successfully")

            # Same option as the Discord path: keep the smaller re-encoded copy
            # that was actually published, date-stamped inside .discord_encode.
            if (cfg.discord_keep_reencoded and temp_dir is not None
                    and upload_file != output_file):
                try:
                    kept = temp_dir / output_file.name
                    upload_file.replace(kept)
                    self.log_message("INFO", f"[MQTT] Kept re-encoded copy: {kept}")
                except Exception as e:
                    self.log_message("WARNING", f"[MQTT] Could not keep re-encoded copy: {e}")
            return True

        except Exception as e:
            self.log_message("ERROR", f"[MQTT] Delivery error: {e}")
            return False
        finally:
            # Identical scratch-dir cleanup contract as _send_discord_webhook.
            if temp_dir is not None and temp_dir.name == ".discord_encode" and temp_dir.exists():
                try:
                    for f in temp_dir.glob("discord_crf*.mp4"):
                        f.unlink(missing_ok=True)
                    if not any(temp_dir.iterdir()):
                        temp_dir.rmdir()
                except Exception:
                    pass

    def _deliver_video(self, output_file: Path, date_str: str) -> bool:
        """Route the finished video to the configured delivery method."""
        _LOG.debug("delivering %s via %s", output_file,
                   self.config_manager.astro_schedule.delivery_method)
        if self.config_manager.astro_schedule.delivery_method == "mqtt":
            return self._send_mqtt(output_file, date_str)
        return self._send_discord_webhook(output_file, date_str)

    def create_capture_tab(self):
        """Create the capture tab (original main view)"""
        # Main container
        main_frame = self.capture_tab
        main_frame.columnconfigure(1, weight=0)  # Middle column (status/controls) - fixed width
        main_frame.columnconfigure(2, weight=1)  # Right column (preview) - expandable
        main_frame.rowconfigure(2, weight=1)

        # === LEFT COLUMN: Configuration ===
        self.create_config_panel(main_frame)

        # === MIDDLE COLUMN: Status and Controls ===
        middle_frame = ttk.Frame(main_frame)
        middle_frame.grid(row=0, column=1, rowspan=2, sticky=(tk.W, tk.E, tk.N, tk.S), padx=(10, 0))
        middle_frame.columnconfigure(0, weight=1)
        middle_frame.rowconfigure(1, weight=1)

        self.create_status_panel(middle_frame)
        self.create_control_panel(middle_frame)

        # === RIGHT COLUMN: Preview and Statistics ===
        right_frame = ttk.Frame(main_frame)
        right_frame.grid(row=0, column=2, rowspan=2, sticky=(tk.W, tk.E, tk.N, tk.S), padx=(10, 0))
        right_frame.columnconfigure(0, weight=1)
        right_frame.rowconfigure(0, weight=1)
        right_frame.rowconfigure(1, weight=0)

        self.create_preview_panel(right_frame)
        self.create_statistics_panel(right_frame)

        # === BOTTOM: Activity Log ===
        self.create_log_panel(main_frame)

    def create_config_panel(self, parent):
        """Create configuration input panel.

        Three grouped boxes stacked in the left column: Camera (connection),
        Capture Window (when capture runs), and Capture Settings (how it captures).
        """

        container = ttk.Frame(parent)
        container.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N), pady=(0, 10))
        container.columnconfigure(0, weight=1)

        # ---------------------------------------------------------------- Camera
        camera_frame = ttk.LabelFrame(container, text="Camera", padding="10")
        camera_frame.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N), pady=(0, 10))
        camera_frame.columnconfigure(1, weight=1)
        row = 0

        # Camera IP, with Find (network discovery) beside it - laid out like Output Folder
        ttk.Label(camera_frame, text="IP Address:").grid(row=row, column=0, sticky=tk.W, pady=2)
        ip_frame = ttk.Frame(camera_frame)
        ip_frame.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))
        ip_frame.columnconfigure(0, weight=1)

        self.ip_entry = ttk.Entry(ip_frame, width=14)
        self.ip_entry.grid(row=0, column=0, sticky=(tk.W, tk.E))
        self.ip_entry.insert(0, self.config_manager.camera.ip_address)
        ToolTip(self.ip_entry, CAPTURE_TOOLTIPS["ip_address"])

        self.find_camera_btn = ttk.Button(ip_frame, text="Find", width=6, command=self.find_camera)
        self.find_camera_btn.grid(row=0, column=1, padx=(5, 0))
        ToolTip(self.find_camera_btn, CAPTURE_TOOLTIPS["find_camera"])
        row += 1

        # Username
        ttk.Label(camera_frame, text="Username:").grid(row=row, column=0, sticky=tk.W, pady=2)
        self.username_entry = ttk.Entry(camera_frame, width=20)
        self.username_entry.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))
        self.username_entry.insert(0, self.config_manager.camera.username)
        ToolTip(self.username_entry, CAPTURE_TOOLTIPS["username"])
        row += 1

        # Password
        ttk.Label(camera_frame, text="Password:").grid(row=row, column=0, sticky=tk.W, pady=2)
        self.password_entry = ttk.Entry(camera_frame, width=20, show="*")
        self.password_entry.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))
        self.password_entry.insert(0, self.config_manager.camera.password)
        ToolTip(self.password_entry, CAPTURE_TOOLTIPS["password"])
        row += 1

        # Stream Path
        ttk.Label(camera_frame, text="Stream Path:").grid(row=row, column=0, sticky=tk.W, pady=2)
        self.stream_path_entry = ttk.Entry(camera_frame, width=20)
        self.stream_path_entry.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))
        self.stream_path_entry.insert(0, self.config_manager.camera.stream_path)
        ToolTip(self.stream_path_entry, CAPTURE_TOOLTIPS["stream_path"])
        row += 1

        # -------------------------------------------------------- Capture Window
        window_frame = ttk.LabelFrame(container, text="Capture Window", padding="10")
        window_frame.grid(row=1, column=0, sticky=(tk.W, tk.E, tk.N), pady=(0, 10))
        window_frame.columnconfigure(1, weight=1)
        row = 0

        # Start: "At time [HH:MM]" or "Now". "Now" begins immediately and still
        # stops at the End Time (see start_capture / resolve_start_time). The mode
        # is session-only and defaults to "at time".
        self.start_mode_var = tk.StringVar(value="at_time")

        ttk.Label(window_frame, text="Start:").grid(row=row, column=0, sticky=(tk.W, tk.N), pady=2)
        start_choice = ttk.Frame(window_frame)
        start_choice.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))

        self.start_at_radio = ttk.Radiobutton(
            start_choice, text="At time", variable=self.start_mode_var,
            value="at_time", command=self._apply_start_mode_ui)
        self.start_at_radio.grid(row=0, column=0, sticky=tk.W)
        self.start_time_entry = ttk.Entry(start_choice, width=10)
        self.start_time_entry.grid(row=0, column=1, sticky=tk.W, padx=(5, 0))
        self.start_time_entry.insert(0, self.config_manager.schedule.start_time)
        ToolTip(self.start_time_entry, CAPTURE_TOOLTIPS["start_time"])

        self.start_now_radio = ttk.Radiobutton(
            start_choice, text="Now", variable=self.start_mode_var,
            value="now", command=self._apply_start_mode_ui)
        self.start_now_radio.grid(row=1, column=0, sticky=tk.W, pady=(2, 0))

        ToolTip(self.start_at_radio, CAPTURE_TOOLTIPS["start_mode_at_time"])
        ToolTip(self.start_now_radio, CAPTURE_TOOLTIPS["start_mode_now"])
        row += 1

        # End Time
        ttk.Label(window_frame, text="End Time (HH:MM):").grid(row=row, column=0, sticky=tk.W, pady=2)
        self.end_time_entry = ttk.Entry(window_frame, width=20)
        self.end_time_entry.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))
        self.end_time_entry.insert(0, self.config_manager.schedule.end_time)
        ToolTip(self.end_time_entry, CAPTURE_TOOLTIPS["end_time"])
        row += 1

        # ------------------------------------------------------ Capture Settings
        settings_frame = ttk.LabelFrame(container, text="Capture Settings", padding="10")
        settings_frame.grid(row=2, column=0, sticky=(tk.W, tk.E, tk.N))
        settings_frame.columnconfigure(1, weight=1)
        row = 0

        ttk.Label(settings_frame, text="Interval (seconds):").grid(row=row, column=0, sticky=tk.W, pady=2)
        self.interval_entry = ttk.Entry(settings_frame, width=20)
        self.interval_entry.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))
        self.interval_entry.insert(0, str(self.config_manager.capture.interval_seconds))
        ToolTip(self.interval_entry, CAPTURE_TOOLTIPS["interval"])
        row += 1

        ttk.Label(settings_frame, text="Output Folder:").grid(row=row, column=0, sticky=tk.W, pady=2)
        output_frame = ttk.Frame(settings_frame)
        output_frame.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))
        output_frame.columnconfigure(0, weight=1)

        self.output_entry = ttk.Entry(output_frame)
        self.output_entry.grid(row=0, column=0, sticky=(tk.W, tk.E))
        self.output_entry.insert(0, self._resolve_output_path(self.config_manager.capture.output_folder))
        ToolTip(self.output_entry, CAPTURE_TOOLTIPS["output_folder"])

        browse_btn = ttk.Button(output_frame, text="...", width=3, command=self.browse_output_dir)
        browse_btn.grid(row=0, column=1, padx=(5, 0))
        ToolTip(browse_btn, CAPTURE_TOOLTIPS["browse_output"])
        row += 1

        # Governs which date subfolder frames land in (schedule.folder_rollover_hour);
        # lives here beside Output Folder because it's about how snapshots are filed.
        ttk.Label(settings_frame, text="Folder Rollover Hour (0-23):").grid(row=row, column=0, sticky=tk.W, pady=2)
        self.rollover_hour_spinbox = ttk.Spinbox(settings_frame, from_=0, to=23, increment=1, width=20)
        self.rollover_hour_spinbox.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))
        self.rollover_hour_spinbox.set(str(self.config_manager.schedule.folder_rollover_hour))
        ToolTip(self.rollover_hour_spinbox, CAPTURE_TOOLTIPS["folder_rollover_hour"])
        row += 1

        ttk.Label(settings_frame, text="JPEG Quality (1-100):").grid(row=row, column=0, sticky=tk.W, pady=2)
        self.jpeg_quality_entry = ttk.Entry(settings_frame, width=20)
        self.jpeg_quality_entry.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))
        self.jpeg_quality_entry.insert(0, str(self.config_manager.capture.jpeg_quality))
        ToolTip(self.jpeg_quality_entry, CAPTURE_TOOLTIPS["jpeg_quality"])
        row += 1

        ttk.Label(settings_frame, text="Proactive Reconnect (s):").grid(row=row, column=0, sticky=tk.W, pady=2)
        self.proactive_reconnect_entry = ttk.Entry(settings_frame, width=20)
        self.proactive_reconnect_entry.grid(row=row, column=1, sticky=(tk.W, tk.E), pady=2, padx=(5, 0))
        self.proactive_reconnect_entry.insert(0, str(self.config_manager.capture.proactive_reconnect_seconds))
        ToolTip(self.proactive_reconnect_entry, CAPTURE_TOOLTIPS["proactive_reconnect"])
        row += 1

    def _apply_start_mode_ui(self):
        """Grey the Start Time field when 'Now' is selected, as a UX signal that it
        is ignored. Validation safety comes from update_config_from_ui skipping the
        copy in 'Now' mode - not from greying, since a disabled field can still hold
        an invalid value."""
        if self.start_mode_var.get() == "now":
            self.start_time_entry.configure(state=tk.DISABLED)
        else:
            self.start_time_entry.configure(state=tk.NORMAL)

    def create_status_panel(self, parent):
        """Create status display panel"""

        status_frame = ttk.LabelFrame(parent, text="Status", padding="10")
        status_frame.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N), pady=(0, 10))

        # Connection status
        ttk.Label(status_frame, text="Connection:").grid(row=0, column=0, sticky=tk.W, pady=2)
        self.connection_label = ttk.Label(status_frame, text="Disconnected", foreground="red")
        self.connection_label.grid(row=0, column=1, sticky=tk.W, pady=2, padx=(5, 0))

        # Capture state
        ttk.Label(status_frame, text="State:").grid(row=1, column=0, sticky=tk.W, pady=2)
        self.state_label = ttk.Label(status_frame, text="Stopped", foreground="gray")
        self.state_label.grid(row=1, column=1, sticky=tk.W, pady=2, padx=(5, 0))
        ToolTip(self.state_label, CAPTURE_TOOLTIPS["status_state"])

        # Frame count
        ttk.Label(status_frame, text="Frames Captured:").grid(row=2, column=0, sticky=tk.W, pady=2)
        self.frames_label = ttk.Label(status_frame, text="0")
        self.frames_label.grid(row=2, column=1, sticky=tk.W, pady=2, padx=(5, 0))
        ToolTip(self.frames_label, CAPTURE_TOOLTIPS["status_frames"])

        # Uptime
        ttk.Label(status_frame, text="Uptime:").grid(row=3, column=0, sticky=tk.W, pady=2)
        self.uptime_label = ttk.Label(status_frame, text="0:00:00")
        self.uptime_label.grid(row=3, column=1, sticky=tk.W, pady=2, padx=(5, 0))
        ToolTip(self.uptime_label, CAPTURE_TOOLTIPS["status_uptime"])

        # Last capture
        ttk.Label(status_frame, text="Last Capture:").grid(row=4, column=0, sticky=tk.W, pady=2)
        self.last_capture_label = ttk.Label(status_frame, text="Never")
        self.last_capture_label.grid(row=4, column=1, sticky=tk.W, pady=2, padx=(5, 0))
        ToolTip(self.last_capture_label, CAPTURE_TOOLTIPS["status_last_capture"])

        status_frame.columnconfigure(1, weight=1)

    def create_control_panel(self, parent):
        """Create control buttons panel"""

        control_frame = ttk.LabelFrame(parent, text="Controls", padding="10")
        control_frame.grid(row=1, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        # Test connection button
        self.test_btn = ttk.Button(control_frame, text="Test Connection", command=self.test_connection)
        self.test_btn.pack(fill=tk.X, pady=5)
        ToolTip(self.test_btn, CAPTURE_TOOLTIPS["test_connection"])

        # Start/Stop button
        self.start_stop_btn = ttk.Button(control_frame, text="Start Capture", command=self.toggle_capture)
        self.start_stop_btn.pack(fill=tk.X, pady=5)
        self.start_stop_tooltip = ToolTip(self.start_stop_btn, CAPTURE_TOOLTIPS["start_capture"])

        # Status indicator: a dot-sized canvas + label, centered under the buttons.
        # The canvas is only as big as the dot and takes the theme background, so it
        # reads as a status line rather than a stray white strip.
        indicator_frame = ttk.Frame(control_frame)
        indicator_frame.pack(pady=10)  # pack without fill centers it under the buttons
        # The vista theme often returns "" from Style().lookup - fall back to the
        # Windows default face color.
        bg = ttk.Style().lookup("TLabelframe", "background") or "SystemButtonFace"
        self.status_indicator = tk.Canvas(indicator_frame, width=20, height=20, bg=bg,
                                          highlightthickness=0, borderwidth=0)
        self.status_indicator.pack(side="left")
        self.indicator_circle = self.status_indicator.create_oval(2, 2, 18, 18,
                                                                  fill="gray", outline="darkgray")
        self.indicator_label = ttk.Label(indicator_frame, text="Ready", font=("Arial", 10))
        self.indicator_label.pack(side="left", padx=(8, 0))

    def create_log_panel(self, parent):
        """Create activity log panel"""

        log_frame = ttk.LabelFrame(parent, text="Activity Log", padding="10")
        log_frame.grid(row=2, column=0, columnspan=2, sticky=(tk.W, tk.E, tk.N, tk.S), pady=(10, 0))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        # Scrolled text widget for log
        self.log_text = scrolledtext.ScrolledText(log_frame, wrap=tk.WORD, height=10, state=tk.DISABLED)
        self.log_text.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        # Configure text tags for different log levels
        self.log_text.tag_config("INFO", foreground="black")
        self.log_text.tag_config("WARNING", foreground="orange")
        self.log_text.tag_config("ERROR", foreground="red")
        self.log_text.tag_config("SUCCESS", foreground="green")

        # Clear log button
        clear_log_btn = ttk.Button(log_frame, text="Clear Log", command=self.clear_log)
        clear_log_btn.grid(row=1, column=0, sticky=tk.E, pady=(5, 0))
        ToolTip(clear_log_btn, CAPTURE_TOOLTIPS["clear_log"])

    def create_preview_panel(self, parent):
        """Create live preview panel"""

        preview_frame = ttk.LabelFrame(parent, text="Live Preview", padding="10")
        preview_frame.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        preview_frame.columnconfigure(0, weight=1)
        preview_frame.rowconfigure(1, weight=1)

        # Preview controls
        controls_frame = ttk.Frame(preview_frame)
        controls_frame.grid(row=0, column=0, sticky=(tk.W, tk.E), pady=(0, 10))

        preview_check = ttk.Checkbutton(controls_frame, text="Enable Preview", variable=self.preview_enabled,
                       command=self.toggle_preview)
        preview_check.pack(side=tk.LEFT)
        ToolTip(preview_check, CAPTURE_TOOLTIPS["enable_preview"])

        # Preview canvas
        self.preview_canvas = tk.Canvas(preview_frame, bg="black", highlightthickness=1, highlightbackground="gray")
        self.preview_canvas.grid(row=1, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        # Bind canvas resize event to update preview
        self.preview_canvas.bind("<Configure>", self.on_canvas_resize)

        # Placeholder text
        self.preview_placeholder = self.preview_canvas.create_text(
            200, 150,
            text="No preview available\n\nStart capture to see live frames",
            fill="white",
            font=("Arial", 12),
            justify=tk.CENTER
        )

    def create_statistics_panel(self, parent):
        """Create statistics display panel"""

        stats_frame = ttk.LabelFrame(parent, text="Session Statistics", padding="10")
        stats_frame.grid(row=1, column=0, sticky=(tk.W, tk.E), pady=(10, 0))

        # Total captures
        ttk.Label(stats_frame, text="Total Captures:").grid(row=0, column=0, sticky=tk.W, pady=2)
        self.total_captures_label = ttk.Label(stats_frame, text="0")
        self.total_captures_label.grid(row=0, column=1, sticky=tk.W, pady=2, padx=(5, 0))
        ToolTip(self.total_captures_label, CAPTURE_TOOLTIPS["stats_total_captures"])

        # Success rate
        ttk.Label(stats_frame, text="Success Rate:").grid(row=1, column=0, sticky=tk.W, pady=2)
        self.success_rate_label = ttk.Label(stats_frame, text="100%")
        self.success_rate_label.grid(row=1, column=1, sticky=tk.W, pady=2, padx=(5, 0))
        ToolTip(self.success_rate_label, CAPTURE_TOOLTIPS["stats_success_rate"])

        # Average interval
        ttk.Label(stats_frame, text="Avg Interval:").grid(row=2, column=0, sticky=tk.W, pady=2)
        self.avg_interval_label = ttk.Label(stats_frame, text="N/A")
        self.avg_interval_label.grid(row=2, column=1, sticky=tk.W, pady=2, padx=(5, 0))
        ToolTip(self.avg_interval_label, CAPTURE_TOOLTIPS["stats_avg_interval"])

        # Session duration
        ttk.Label(stats_frame, text="Session Duration:").grid(row=3, column=0, sticky=tk.W, pady=2)
        self.session_duration_label = ttk.Label(stats_frame, text="0:00:00")
        self.session_duration_label.grid(row=3, column=1, sticky=tk.W, pady=2, padx=(5, 0))
        ToolTip(self.session_duration_label, CAPTURE_TOOLTIPS["stats_session_duration"])

        stats_frame.columnconfigure(1, weight=1)

    def setup_callbacks(self):
        """Set up capture engine callbacks (will be called when engine is created)"""
        pass

    def setup_keyboard_shortcuts(self):
        """Set up keyboard shortcuts"""
        self.root.bind('<Control-t>', lambda e: self.test_connection())
        self.root.bind('<space>', lambda e: self.toggle_capture() if not self.is_capturing else None)
        self.root.bind('<Escape>', lambda e: self.stop_capture() if self.is_capturing else None)

    def _set_window_icon(self):
        """Set the window/taskbar icon from the bundled .ico (best-effort)."""
        try:
            icon_path = get_app_icon_path()
            if icon_path.exists():
                self.root.iconbitmap(default=str(icon_path))
        except Exception:
            pass

    def _load_pystray(self):
        if self._pystray_available is False:
            return
        if self.pystray is not None:
            return

        try:
            import importlib
            self.pystray = importlib.import_module("pystray")
            self._pystray_available = True
        except Exception as e:
            self.pystray = None
            self._pystray_available = False
            self.log_message("WARNING", f"System tray support unavailable: {e}")

    def _create_tray_image(self):
        # Prefer the real application icon so the tray matches the window/taskbar.
        try:
            icon_path = get_app_icon_path()
            if icon_path.exists():
                with Image.open(str(icon_path)) as im:
                    return im.convert("RGBA")
        except Exception as e:
            self.log_message("WARNING", f"Could not load tray icon, using fallback: {e}")

        # Fallback: a simple generated "RT" badge.
        size = 64
        image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.ellipse((4, 4, size - 4, size - 4), fill=(30, 120, 215, 255))

        try:
            font = ImageFont.load_default()
            text = "RT"
            # Center via the "mm" anchor (Pillow >= 8). ImageDraw.textsize was
            # removed in Pillow 10, which requirements.txt pins, so measuring
            # with it would raise and silently skip the label.
            draw.text(
                (size / 2, size / 2),
                text,
                fill="white",
                font=font,
                anchor="mm"
            )
        except Exception:
            pass

        return image

    def setup_system_tray(self):
        """Initialize the system tray icon if tray support is enabled."""
        if not self.config_manager.ui.minimize_to_tray:
            return
        if self.tray_icon is not None:
            return

        self._load_pystray()
        if not self.pystray:
            return

        icon_image = self._create_tray_image()
        menu = self.pystray.Menu(
            self.pystray.MenuItem("Open", self._on_tray_open, default=True),
            self.pystray.MenuItem("Quit", self._on_tray_quit)
        )

        try:
            self.tray_icon = self.pystray.Icon(
                "RTSP Timelapse Capture",
                icon_image,
                "RTSP Timelapse Capture",
                menu=menu
            )
            self.tray_icon.run_detached(lambda icon: setattr(icon, 'visible', True))
        except Exception as e:
            self.log_message("WARNING", f"Could not start tray icon: {e}")
            self.tray_icon = None

    def hide_window_to_tray(self):
        """Minimize the application to the system tray."""
        self.setup_system_tray()
        if not self.tray_icon:
            self.log_message(
                "WARNING",
                "Tray icon unavailable; cannot start minimized to system tray."
            )
            return

        try:
            self.tray_icon.visible = True
        except Exception:
            pass

        self.root.withdraw()
        self.log_message("INFO", "Application started minimized to system tray.")

    def restore_from_tray(self, icon=None, item=None):
        """Restore the application window from the tray."""
        if self.root.state() == 'withdrawn':
            self.root.deiconify()

        self.root.lift()
        self.root.attributes('-topmost', True)
        self.root.attributes('-topmost', False)
        self.root.focus_force()

    def _on_minimize(self, event):
        """Divert the native minimize to the tray when 'Minimize to tray' is on."""
        if (event.widget is self.root
                and self.root.state() == 'iconic'
                and self.config_manager.ui.minimize_to_tray):
            self.hide_window_to_tray()

    def _on_tray_open(self, icon, item):
        self.root.after(0, self.restore_from_tray)

    def _on_tray_quit(self, icon, item):
        self.root.after(0, self.on_closing)

    def cleanup_tray(self):
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None

    def _set_file_logging(self, enabled) -> tuple:
        """Attach/detach the rotating file handler behind the Integrations checkbox.

        Returns (ok, error) so the panel can untick and report when the log
        folder can't be written (read-only install dir must never crash the app).
        """
        if enabled:
            if self._file_log_handler is not None:
                # Handler re-adopted from a prior GUI instance: __init__ resets
                # the process-wide logger to WARNING, so the level must still be
                # raised or the app-wide DEBUG detail silently stops.
                self._file_logger.setLevel(logging.DEBUG)
                return True, None  # already on - idempotent
            try:
                log_dir = get_app_base_dir() / "logs"
                log_dir.mkdir(parents=True, exist_ok=True)
                handler = logging.handlers.RotatingFileHandler(
                    log_dir / "app.log", maxBytes=5_000_000, backupCount=3,
                    encoding="utf-8", delay=True)
                # Logger name carries the area ("rtsp.capture", "rtsp.export"),
                # threadName tells the capture/export/HTTP threads apart - both
                # earn their columns in a file meant for remote debugging.
                handler.setFormatter(logging.Formatter(
                    "[%(asctime)s] [%(levelname)s] [%(name)s] [%(threadName)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S"))
                self._file_logger.addHandler(handler)
                # DEBUG only while a real handler listens: this is what turns on
                # the app-wide detail logging (module get_logger(...) children).
                self._file_logger.setLevel(logging.DEBUG)
                self._file_log_handler = handler
                # Which build wrote this file - the first question in any
                # remote-debugging exchange.
                exe = sys.executable if getattr(sys, "frozen", False) else __file__
                self._file_logger.info(
                    f"File logging enabled - RTSP Timelapse {APP_VERSION} ({exe})")
                return True, None
            except OSError as e:
                return False, str(e)
        else:
            if self._file_log_handler is not None:
                self._file_logger.info("File logging disabled")
                self._file_logger.removeHandler(self._file_log_handler)
                self._file_log_handler.close()
                self._file_log_handler = None
            self._file_logger.setLevel(logging.WARNING)
            return True, None

    def log_message(self, level, message):
        """Add a timestamped message to the activity log (and the file log, if on).

        Safe to call from any thread: the remote API and the event log invoke it
        from HTTP worker threads. The file write is thread-safe as-is; the Tk
        widget update is marshalled onto the main thread when needed.
        """
        # File first - a no-op unless the Integrations checkbox attached a handler.
        self._file_logger.log(_FILE_LOG_LEVELS.get(level, logging.INFO), message)

        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_entry = f"[{timestamp}] {message}\n"

        def append():
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, log_entry, level)
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)

        if threading.current_thread() is threading.main_thread():
            append()
        else:
            self._post_to_ui(append)

    def clear_log(self):
        """Clear the activity log"""
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete(1.0, tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def browse_output_dir(self):
        """Browse for output directory"""
        # Get current path and create if it doesn't exist
        current_path = self.output_entry.get()
        if current_path:
            path = Path(current_path)
            if not path.exists():
                try:
                    path.mkdir(parents=True, exist_ok=True)
                except Exception:
                    pass  # If creation fails, dialog will use default
        directory = filedialog.askdirectory(initialdir=current_path)
        if directory:
            self.output_entry.delete(0, tk.END)
            self.output_entry.insert(0, directory)

    def _resolve_output_path(self, path_str: str) -> str:
        """Resolve output path - if relative, resolve from app base directory."""
        path = Path(path_str)
        if path.is_absolute():
            return str(path)
        else:
            return str((get_app_base_dir() / path).resolve())

    def _make_path_relative(self, path_str: str) -> str:
        """Convert absolute path to relative if it's within app base directory."""
        path = Path(path_str)
        if not path.is_absolute():
            return path_str  # Already relative

        base_dir = get_app_base_dir()
        try:
            # Check if path is within base directory
            rel_path = path.relative_to(base_dir)
            return str(rel_path)
        except ValueError:
            # Path is not within base directory, keep absolute
            return path_str

    def load_config(self):
        """Load configuration from default file"""
        config_file = get_config_path()
        if config_file.exists():
            success, message = self.config_manager.load_from_file(str(config_file))
            if not success:
                # Try migrating from old config.py
                self.config_manager.migrate_from_old_config()
        else:
            # Try migrating from old config.py
            self.config_manager.migrate_from_old_config()

    def save_config(self):
        """Auto-save configuration to default file"""
        self.update_config_from_ui()
        config_file = get_config_path()
        # Ensure config directory exists
        config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_manager.save_to_file(str(config_file))

    def _on_tab_changed(self, event=None):
        """Auto-save when switching tabs"""
        try:
            tab = self.notebook.tab(self.notebook.select(), "text").strip()
        except tk.TclError:
            tab = "?"
        _LOG.debug("tab changed to '%s' - auto-saving config", tab)
        self.save_config()

    def update_config_from_ui(self, skip_schedule_times: bool = False):
        """Update ConfigManager from UI inputs

        Args:
            skip_schedule_times: If True, don't update schedule times (used when
                               astronomical scheduler has already set the times)
        """
        self._sync_camera_address(self.ip_entry.get())
        self.config_manager.camera.username = self.username_entry.get()
        self.config_manager.camera.password = self.password_entry.get()
        self.config_manager.camera.stream_path = self.stream_path_entry.get()

        if not skip_schedule_times:
            # In "Now" mode the Start Time field is greyed and ignored, so don't
            # copy it: a stale/invalid value left there must not fail validation
            # or overwrite the saved scheduled Start Time (which "At time" reuses).
            if self.start_mode_var.get() != "now":
                self.config_manager.schedule.start_time = self.start_time_entry.get()
            self.config_manager.schedule.end_time = self.end_time_entry.get()

        self.config_manager.capture.interval_seconds = int(self.interval_entry.get())
        # Save the full path as shown in UI
        self.config_manager.capture.output_folder = self.output_entry.get()
        self.config_manager.capture.jpeg_quality = int(self.jpeg_quality_entry.get())
        self.config_manager.capture.proactive_reconnect_seconds = int(self.proactive_reconnect_entry.get())

        # Guarded rather than bare int(): this runs on every tab change, and a
        # half-typed spinbox value must not abort the whole auto-save.
        try:
            rollover = int(self.rollover_hour_spinbox.get())
        except (ValueError, tk.TclError):
            rollover = self.config_manager.schedule.folder_rollover_hour
        self.config_manager.schedule.folder_rollover_hour = max(0, min(23, rollover))

    def update_config_ui(self):
        """Update UI inputs from ConfigManager"""
        self.ip_entry.delete(0, tk.END)
        self.ip_entry.insert(0, self.config_manager.camera.ip_address)

        self.username_entry.delete(0, tk.END)
        self.username_entry.insert(0, self.config_manager.camera.username)

        self.password_entry.delete(0, tk.END)
        self.password_entry.insert(0, self.config_manager.camera.password)

        self.stream_path_entry.delete(0, tk.END)
        self.stream_path_entry.insert(0, self.config_manager.camera.stream_path)

        # Enable before editing in case "Now" mode has greyed the field, then
        # re-apply the mode so it stays greyed when appropriate.
        self.start_time_entry.configure(state=tk.NORMAL)
        self.start_time_entry.delete(0, tk.END)
        self.start_time_entry.insert(0, self.config_manager.schedule.start_time)
        self._apply_start_mode_ui()

        self.end_time_entry.delete(0, tk.END)
        self.end_time_entry.insert(0, self.config_manager.schedule.end_time)

        self.interval_entry.delete(0, tk.END)
        self.interval_entry.insert(0, str(self.config_manager.capture.interval_seconds))

        self.output_entry.delete(0, tk.END)
        self.output_entry.insert(0, self._resolve_output_path(self.config_manager.capture.output_folder))

        self.jpeg_quality_entry.delete(0, tk.END)
        self.jpeg_quality_entry.insert(0, str(self.config_manager.capture.jpeg_quality))

        self.proactive_reconnect_entry.delete(0, tk.END)
        self.proactive_reconnect_entry.insert(0, str(self.config_manager.capture.proactive_reconnect_seconds))

        self.rollover_hour_spinbox.set(str(self.config_manager.schedule.folder_rollover_hour))

    def test_connection(self):
        """Test camera connection"""
        self.log_message("INFO", "Testing camera connection...")
        self.test_btn.configure(state=tk.DISABLED)

        # Update config from UI
        self.update_config_from_ui()

        # Create temporary engine for testing
        def test_thread():
            try:
                test_engine = CaptureEngine(self.config_manager.to_dict())
                # Without this the engine's log calls (including the target URL)
                # go nowhere, which is what made issue #16 hard to diagnose.
                test_engine.set_log_callback(self.on_log_message)
                success, message = test_engine.test_connection()

                # Update UI from main thread
                self.root.after(0, lambda: self.test_connection_complete(success, message))
            except Exception as e:
                self.root.after(0, lambda: self.test_connection_complete(False, str(e)))

        threading.Thread(target=test_thread, daemon=True).start()

    def test_connection_complete(self, success, message):
        """Handle test connection completion"""
        if success:
            self.log_message("SUCCESS", f"Connection test passed: {message}")
            self.connection_label.configure(text="Connected", foreground="green")
            self._learn_camera_mac(self.config_manager.camera.ip_address, force=True)
            messagebox.showinfo("Connection Test", message)
        else:
            self.log_message("ERROR", f"Connection test failed: {message}")
            self.connection_label.configure(text="Failed", foreground="red")
            messagebox.showerror("Connection Test", message)

        self.test_btn.configure(state=tk.NORMAL)

    def _sync_camera_address(self, new_value):
        """Copy the IP Address field into the config (Tk thread).

        Typing a different host may mean a different camera, so the saved MAC is
        dropped; the next successful connection learns the right one. Find's Use
        Selected sets address and MAC together, so it never trips this.
        """
        camera = self.config_manager.camera
        if entry_host(new_value) != entry_host(camera.ip_address):
            camera.mac_address = ""
        camera.ip_address = new_value

    def _learn_camera_mac(self, address, force=False):
        """Remember the camera's MAC so Find recognises it after a DHCP move (Tk thread).

        Called after a successful connection, when Windows has the camera in its
        ARP cache. Off the local network (public IP, VPN) the lookup gives up after
        ~3 s with nothing, so it runs on a background thread. Once per host per run
        unless forced (Test Connection), since capture reconnects every few minutes.
        """
        host = entry_host(address)
        if not host or (host == self._mac_lookup_host and not force):
            return
        self._mac_lookup_host = host

        def worker():
            # No Tk calls here - hand back via _post_to_ui (see its docstring).
            mac = lookup_mac(host)
            if mac:
                self._post_to_ui(lambda: self._store_camera_mac(host, mac))

        threading.Thread(target=worker, daemon=True, name="camera-mac").start()

    def _store_camera_mac(self, host, mac):
        """Save a looked-up MAC if it's new and still for the configured camera (Tk thread)."""
        camera = self.config_manager.camera
        # The address may have been changed while the lookup ran.
        if entry_host(camera.ip_address) != host or camera.mac_address == mac:
            return
        camera.mac_address = mac
        # Written now rather than at the next auto-save: the MAC is what finds the
        # camera after the app restarts on a night the router moved it.
        self._save_config_model()
        self.log_message("INFO", f"Camera MAC {mac} saved - Find Camera will recognise "
                                 "this camera if its address changes")

    def _save_config_model(self):
        """Write the in-memory config as-is (Tk thread).

        Unlike save_config() this doesn't re-read every input first, so a
        half-typed value elsewhere on the tab can't make it fail.
        """
        config_file = get_config_path()
        config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_manager.save_to_file(str(config_file))

    def find_camera(self):
        """Find Camera dialog: search the local network, fill in the IP Address.

        Read-only on the network: it changes nothing on the camera. Use Selected
        fills the entry box and saves address + MAC; the user still tests the
        connection. The camera is recognised by its saved MAC first (it survives a
        DHCP move), by IP otherwise - see camera_discovery.match_configured.
        """
        dialog = tk.Toplevel(self.root)
        dialog.title("Find Camera")
        # Over the main window - a bare size opens it at the screen's top-left corner
        width, height = 640, 340
        x = self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - height) // 3
        dialog.geometry(f"{width}x{height}+{max(x, 0)}+{max(y, 0)}")
        dialog.minsize(460, 260)
        dialog.transient(self.root)
        dialog.grab_set()

        status_var = tk.StringVar()
        ttk.Label(dialog, textvariable=status_var, wraplength=610,
                  justify=tk.LEFT).pack(fill=tk.X, padx=10, pady=(10, 5))

        tree_frame = ttk.Frame(dialog)
        tree_frame.pack(fill=tk.BOTH, expand=True, padx=10)
        # IP wide enough for "192.168.171.123 (your camera)", Model for "(not activated)"
        columns = (("ip", "IP Address", 190), ("model", "Model", 170),
                   ("mac", "MAC", 130), ("via", "Found via", 100))
        tree = ttk.Treeview(tree_frame, columns=[c[0] for c in columns],
                            show="headings", selectmode="browse", height=6)
        for key, heading, col_width in columns:
            tree.heading(key, text=heading, anchor=tk.W)
            tree.column(key, width=col_width, anchor=tk.W)
        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # Per-selection hint (DHCP), kept apart from the search result line above
        hint_var = tk.StringVar()
        ttk.Label(dialog, textvariable=hint_var, wraplength=610, justify=tk.LEFT,
                  foreground="#8a6d00").pack(fill=tk.X, padx=10, pady=(5, 0))

        button_frame = ttk.Frame(dialog)
        button_frame.pack(fill=tk.X, padx=10, pady=10)
        ttk.Button(button_frame, text="Cancel", command=dialog.destroy).pack(side=tk.RIGHT)
        use_btn = ttk.Button(button_frame, text="Use Selected", state=tk.DISABLED)
        use_btn.pack(side=tk.RIGHT, padx=(0, 5))
        search_btn = ttk.Button(button_frame, text="Search Again")
        search_btn.pack(side=tk.LEFT)

        cameras = {}  # tree iid -> DiscoveredCamera
        current_host = entry_host(self.ip_entry.get())
        # The saved MAC describes the configured address. If the field already holds
        # a different, not-yet-saved host, the MAC is about the old camera - ignore it.
        camera_config = self.config_manager.camera
        saved_mac = (camera_config.mac_address
                     if entry_host(camera_config.ip_address) == current_host else "")

        def selected():
            return cameras.get(next(iter(tree.selection()), None))

        def on_select(_event=None):
            cam = selected()
            use_btn.configure(state=tk.NORMAL if cam else tk.DISABLED)
            hint_var.set(
                "This camera gets its address from DHCP, so it can change. Reserving "
                "its address in your router keeps it fixed." if cam and cam.dhcp else "")

        def use_selected(event=None):
            if event is not None and tree.identify_region(event.x, event.y) != "cell":
                return  # double-click on a heading or empty space
            cam = selected()
            if cam is None:
                return
            if str(self.ip_entry.cget("state")) == tk.DISABLED:
                messagebox.showwarning(
                    "Find Camera", "Stop capture before changing the camera address.",
                    parent=dialog)
                return
            new_value = replace_host(self.ip_entry.get(), cam.ip)
            self.ip_entry.delete(0, tk.END)
            self.ip_entry.insert(0, new_value)
            # Address and MAC change together (so _sync_camera_address keeps the
            # MAC) and are saved now, like a learned MAC. Unknown MAC -> cleared,
            # learned on the next successful connection.
            camera_config.ip_address = new_value
            camera_config.mac_address = cam.mac or ""
            self._save_config_model()
            self.log_message("INFO", f"Camera address set to {new_value} (Find Camera) "
                                     "- click Test Connection to check")
            dialog.destroy()

        def show_results(found, error):
            # The user may have closed the dialog while the search ran.
            if not dialog.winfo_exists():
                return
            search_btn.configure(state=tk.NORMAL)
            if error is not None:
                status_var.set(f"The search could not run: {error}")
                self.log_message("WARNING", f"Find Camera: search failed: {error}")
                return
            mine, moved = match_configured(found, current_host, saved_mac)
            for cam in found:
                model = cam.model or "-"
                if cam.activated is False:
                    model += " (not activated)"
                ip_text = cam.ip
                if cam is mine:
                    ip_text += " (your camera)" if moved else " (current)"
                iid = tree.insert("", tk.END, values=(ip_text, model, cam.mac or "-",
                                                      cam.sources_label))
                cameras[iid] = cam
                if cam is mine:
                    tree.selection_set(iid)
                    tree.see(iid)
            if found:
                summary = ", ".join(f"{c.ip} ({c.model or 'unknown model'})" for c in found)
                self.log_message("INFO", f"Find Camera: found {summary}")
                if moved:
                    status_var.set(
                        f"Your camera has moved from {current_host} to {mine.ip} (recognised "
                        f"by its MAC, {mine.mac}). Click Use Selected to update the address.")
                    self.log_message("WARNING", f"Find Camera: camera {mine.mac} moved from "
                                                f"{current_host} to {mine.ip}")
                elif saved_mac and mine is None:
                    other = (f" The device at {current_host} is a different camera."
                             if any(c.ip == current_host for c in found) else "")
                    status_var.set(
                        f"Found {len(found)} camera{'s' if len(found) != 1 else ''}, but not "
                        f"yours (MAC {saved_mac}).{other} Check that your camera is powered "
                        "on and connected, or pick another camera.")
                else:
                    status_var.set(
                        f"Found {len(found)} camera{'s' if len(found) != 1 else ''}. "
                        "Select one and click Use Selected.")
            else:
                status_var.set(
                    "No cameras answered. Check that the camera is powered on and on the "
                    "same network as this PC. Some cameras ship with discovery (ONVIF) "
                    "turned off. You can still type the IP address.")
                self.log_message("INFO", "Find Camera: no cameras answered")

        def start_search():
            search_btn.configure(state=tk.DISABLED)
            use_btn.configure(state=tk.DISABLED)
            tree.delete(*tree.get_children())
            cameras.clear()
            hint_var.set("")
            status_var.set("Searching the network...")

            def worker():
                # No Tk calls on this thread - the result goes back via _post_to_ui
                # (root.after() here would leak Tcl per-thread state, see _post_to_ui).
                try:
                    found, error = discover(), None
                except Exception as e:  # DiscoveryError, or anything unexpected
                    found, error = [], e
                self._post_to_ui(lambda: show_results(found, error))

            threading.Thread(target=worker, daemon=True, name="find-camera").start()

        tree.bind("<<TreeviewSelect>>", on_select)
        tree.bind("<Double-1>", use_selected)
        use_btn.configure(command=use_selected)
        search_btn.configure(command=start_search)
        start_search()

    def toggle_capture(self):
        """Start or stop capture"""
        if not self.is_capturing:
            self.start_capture()
        else:
            self.stop_capture()

    def start_capture(self, from_scheduler: bool = False, show_dialogs: bool = True,
                      immediate: bool = False, source: str = "manual"):
        """Start the capture process

        Args:
            from_scheduler: If True, called from astronomical scheduler (don't override schedule times)
            show_dialogs: If False (remote API / scheduler triggers), route failures
                to the log and return instead of popping a modal dialog that would
                block an unattended/headless run.
            immediate: If True (remote API / NINA), ignore the Capture-tab schedule
                window and capture right away until explicitly stopped. Transient —
                does not change the saved schedule.
            source: What started the session, recorded into capture history on
                stop: "manual" (default, the Start button) or "remote" (API/NINA).
                Scheduler starts are tagged from from_scheduler instead.

        Returns:
            (success: bool, error: str | None)
        """
        # Update config from UI (skip schedule times if from scheduler)
        self.update_config_from_ui(skip_schedule_times=from_scheduler)

        # Validate
        valid, errors = self.config_manager.validate()
        if not valid:
            error_msg = "\n".join(errors)
            self.log_message("ERROR", f"Invalid configuration: {error_msg}")
            if show_dialogs:
                messagebox.showerror("Invalid Configuration", error_msg)
            return False, error_msg

        # Reset statistics for new session
        self.total_captures = 0
        self.failed_captures = 0
        self.session_start_time = datetime.now()
        self._session_source = "scheduled" if from_scheduler else source
        self._first_frame_time = None
        self.update_statistics()

        # Create capture engine
        try:
            cfg = self.config_manager.to_dict()
            if immediate:
                # Remote/NINA-triggered: bypass the schedule window, run until stopped.
                cfg["schedule"]["ignore_window"] = True
            elif not from_scheduler and self.start_mode_var.get() == "now":
                # Capture Window "Now": start immediately but keep the End Time
                # bound. Transient - the saved Start Time is left untouched.
                cfg["schedule"]["start_time"] = resolve_start_time(
                    "now", datetime.now(), cfg["schedule"]["start_time"])
            # The exact configuration this session will run with - the first
            # thing to check in a remote log. Secrets (passwords, webhook) masked.
            _LOG.debug("starting capture (from_scheduler=%s, immediate=%s, start_mode=%s): %s",
                       from_scheduler, immediate, self.start_mode_var.get(), mask_secrets(cfg))
            self.capture_engine = CaptureEngine(cfg)

            # Set up callbacks
            self.capture_engine.set_status_callback(self.on_status_update)
            self.capture_engine.set_frame_callback(self.on_frame_captured)
            self.capture_engine.set_log_callback(self.on_log_message)

            # Start capture
            self.capture_engine.start_capture()

            self.is_capturing = True
            # Open the event log for this session - events are only accepted while
            # capture is running, since there are no frames to attach them to otherwise.
            self.event_log.begin_session()
            self.start_stop_btn.configure(text="Stop Capture")
            self.start_stop_tooltip.update_text(CAPTURE_TOOLTIPS["stop_capture"])
            self.log_message("INFO", "Capture started")

            # Disable config inputs during capture
            self.set_config_inputs_state(tk.DISABLED)

            # Start status update timer
            self.update_status()

            return True, None

        except Exception as e:
            self.log_message("ERROR", f"Failed to start capture: {e}")
            if show_dialogs:
                messagebox.showerror("Error", f"Failed to start capture: {e}")
            return False, str(e)

    def stop_capture(self):
        """Stop the capture process"""
        _LOG.debug("stop_capture requested (is_capturing=%s)", self.is_capturing)
        # Snapshot before teardown: the natural-stop branch in
        # update_status_from_engine also records sessions, and both paths run on
        # the Tk main thread flipping is_capturing - so whichever runs first
        # records, the other sees False and skips. Exactly one record per session.
        was_capturing = self.is_capturing

        # A manual stop (button, Stop block, or /capture/stop) cancels any pending scheduled stop.
        self._cancel_scheduled_stop()

        # Close the event log before dropping the engine: end_session() takes the log's
        # lock, so it waits for any in-flight write and blocks later ones. Clearing
        # self.capture_engine first would leave a racing writer with no date folder.
        self.event_log.end_session()

        if self.capture_engine:
            self.capture_engine.stop_capture()
            self.capture_engine = None

        self.is_capturing = False
        self.start_stop_btn.configure(text="Start Capture")
        self.start_stop_tooltip.update_text(CAPTURE_TOOLTIPS["start_capture"])
        self.log_message("INFO", "Capture stopped")

        if was_capturing:
            self._record_own_session()

        # Re-enable config inputs
        self.set_config_inputs_state(tk.NORMAL)
        self._apply_start_mode_ui()

        # Update status one last time
        self.update_status()

    def _record_own_session(self):
        """Record a finished manual/remote session to capture history (main thread).

        Scheduler-started sessions are deliberately skipped: the scheduler's own
        on_session_complete path records those (scheduling_panel), and recording
        here too would double-count the night. Manual sessions that saved no
        frames are skipped as well - see below.
        """
        if self._session_source in (None, "scheduled") or self.session_start_time is None:
            return
        if self._session_source == "manual" and self.total_captures == 0:
            # Almost always a Start/Stop while testing, with the user watching the
            # log: a "0 frames (failed)" line in the calendar's hover text would be
            # clutter, and with no frames the date is only a guess anyway. Remote
            # (and scheduled) sessions run unattended, so their empty runs stay
            # recorded as evidence that the night failed.
            _LOG.debug("manual session saved no frames - not recorded to history")
            return
        try:
            # The session starts when frames start, not when Start was clicked:
            # in "At time" mode the engine waits for the window, so a morning
            # click for tonight's window would otherwise be filed - via the
            # rollover rule below - under the previous night, with the click
            # shown as the start. With no frames at all the click is all there is.
            started = self._first_frame_time or self.session_start_time
            # The owning night: a post-midnight start belongs to the previous
            # date - the same rule the snapshot folders follow.
            rollover = self.config_manager.schedule.folder_rollover_hour
            date_str = effective_date(started, rollover).strftime("%Y%m%d")
            get_capture_history().record_session(
                date=date_str,
                start_time=started,
                end_time=datetime.now(),
                # Per-session counter - unlike a folder glob, still correct when
                # the session crossed the folder rollover.
                image_count=self.total_captures,
                video_created=False,
                source=self._session_source)
            self.log_message("INFO", f"Session recorded to history: "
                             f"{self.total_captures} frame(s), {self._session_source}")
            if hasattr(self, "scheduling_panel"):
                self.scheduling_panel.refresh_calendar()
        except Exception as e:
            self.log_message("WARNING", f"Could not record session to history: {e}")

    # ------------------------------------------------- Remote control HTTP API

    def _setup_remote_api(self):
        """Create the remote-control server and enforce scheduler exclusivity.

        Called once at startup after both the Scheduling and Integrations panels
        exist (and the scheduler state has been restored).
        """
        # Session event log. Its directory provider resolves to the live capture
        # engine's date folder, so events land beside the frames they describe.
        self.event_log = EventLog(dir_provider=self._event_dir, log=self.log_message)

        self.remote_server = RemoteControlServer(
            on_start=self._remote_start_capture,
            on_stop=self._remote_stop_capture,
            on_create_video=self._remote_create_video,
            on_schedule=self._remote_schedule,
            on_event=self._remote_record_event,
            get_events=self.event_log.recent,
            get_status=self._remote_status,
            version=APP_VERSION,
            host="127.0.0.1",
            port=self.config_manager.remote_api.port,
            log=self.log_message,
        )

        # Let the Integrations panel drive the server + the mutual-exclusion lock,
        # and let the Scheduling panel tell us when its toggle changes.
        self.integrations_panel.set_remote_api_callback(self._on_remote_api_toggle)
        self.scheduling_panel.set_toggle_callback(self._on_scheduler_toggled)

        api_on = self.config_manager.remote_api.enabled
        scheduler_on = self.config_manager.astro_schedule.scheduler_enabled

        # Auto-start on launch if enabled. A busy port logs + unticks (no dialog
        # during startup); the scheduler stays available in that case.
        if api_on:
            try:
                self.remote_server.start()
            except OSError as e:
                self.log_message("ERROR", f"Remote control API failed to start: {e}")
                self.integrations_panel.sync_remote_api_enabled(False)
                api_on = False

        # Enforce mutual exclusion from the effective states. If both were somehow
        # enabled in config, the API wins (this turns the scheduler off).
        if api_on:
            self.scheduling_panel.set_scheduler_control_enabled(False)
        elif scheduler_on:
            self.integrations_panel.set_remote_api_control_enabled(False)

    def _on_remote_api_toggle(self, enabled):
        """Start/stop the server when the Integrations checkbox toggles.

        Returns (ok, error) so the panel can resync its checkbox if start fails.
        """
        if enabled:
            try:
                self.remote_server.port = self.config_manager.remote_api.port
                self.remote_server.start()
            except OSError as e:
                return False, str(e)
            self.scheduling_panel.set_scheduler_control_enabled(False)
            return True, None
        else:
            if self.remote_server:
                self.remote_server.stop()
            # Disabling the integration also drops any pending /capture/schedule auto-stop,
            # so a stale timer can't later stop capture or render after the user turned it off.
            self._cancel_scheduled_stop()
            self.scheduling_panel.set_scheduler_control_enabled(True)
            return True, None

    def _on_scheduler_toggled(self, enabled):
        """Lock/unlock the Remote API control so the two stay mutually exclusive."""
        self.integrations_panel.set_remote_api_control_enabled(not enabled)

    def _post_to_ui(self, func):
        """Queue func to run on the Tk main thread. Safe to call from any thread.

        Don't call root.after() from a background thread instead. The first Tk call
        on a thread makes Tcl allocate per-thread state that only Tcl_FinalizeThread
        frees, and Python threads never run it. The remote API serves each request
        on a new thread, so one after() per /status poll leaked ~17 KB and a handle
        per request: 11 GB over three weeks of the NINA dock panel polling every 3 s.
        A plain queue drained by _pump_ui_calls keeps every Tcl call on the Tk thread.
        """
        self._ui_calls.put(func)

    def _pump_ui_calls(self):
        """Run the work background threads queued via _post_to_ui, then re-arm (Tk thread).

        Polled rather than woken: any wake-up (after(), event_generate()) would itself
        be a Tk call from the background thread.
        """
        try:
            while True:
                try:
                    func = self._ui_calls.get_nowait()
                except queue.Empty:
                    break
                try:
                    func()
                except Exception:
                    # One failing call must not stop the pump - every remote API
                    # request waits on it.
                    _LOG.exception("UI call queued from a background thread failed")
        finally:
            try:
                self.root.after(_UI_PUMP_MS, self._pump_ui_calls)
            except tk.TclError:
                pass  # window destroyed - nothing left to pump

    def _run_on_ui(self, func, timeout=20):
        """Run func on the Tk main thread and return its result.

        The HTTP server runs on daemon threads and Tk is not thread-safe, so we
        hand func to the main loop via _post_to_ui and block the caller until it
        finishes.
        """
        result = {}
        done = threading.Event()

        def runner():
            try:
                result["value"] = func()
            except Exception as e:  # propagate to the HTTP handler
                result["error"] = e
            finally:
                done.set()

        self._post_to_ui(runner)
        if not done.wait(timeout):
            raise TimeoutError("UI call timed out")
        if "error" in result:
            raise result["error"]
        return result["value"]

    def _remote_start_capture(self):
        """Thread-safe capture start for the remote API. Returns (ok, error, status).

        Uses immediate=True so an API/NINA trigger starts capturing right away
        and runs until /capture/stop, ignoring the Capture-tab schedule window.
        A start while already capturing is an idempotent no-op (don't replace the
        running engine and orphan its thread). The status snapshot is built in the
        same UI hop so the HTTP handler needs only one round-trip.
        """
        def _start():
            if self.is_capturing:
                return True, None, self._build_status()  # already capturing — idempotent
            ok, err = self.start_capture(show_dialogs=False, immediate=True, source="remote")
            return ok, err, (self._build_status() if ok else None)
        return self._run_on_ui(_start)

    def _remote_stop_capture(self):
        """Thread-safe capture stop for the remote API. Returns (ok, error, status)."""
        def _stop():
            self.stop_capture()
            return True, None, self._build_status()
        return self._run_on_ui(_stop)

    def _remote_schedule(self, stop_at, create_video):
        """Thread-safe scheduled capture: start now and auto-stop at stop_at (optionally
        rendering). The app owns the stop timer, so it fires regardless of the NINA
        sequence. Returns (ok, error, status) - status built in the same UI hop.
        """
        def _do():
            try:
                stop_at_dt = datetime.strptime(stop_at, "%Y%m%d-%H%M%S")
            except (ValueError, TypeError):
                return False, "invalid stop_at (expected YYYYMMDD-HHMMSS)", None
            if stop_at_dt <= datetime.now():
                return False, "stop_at is in the past", None
            if not self.is_capturing:
                ok, err = self.start_capture(show_dialogs=False, immediate=True, source="remote")
                if not ok:
                    return False, err, None
            # Derive 'since' from the live session start (not "now"), so the render covers the whole
            # session whether we just started it or adopted a capture that was already running.
            started = self.capture_engine.session_start_time if self.capture_engine else None
            since = (started or datetime.now()).strftime("%Y%m%d-%H%M%S")
            self._schedule_auto_stop(stop_at_dt, create_video, since)
            return True, None, self._build_status()
        return self._run_on_ui(_do)

    def _schedule_auto_stop(self, stop_at_dt, create_video, since):
        """(Re)arm an app-owned daemon timer that stops capture (and optionally renders)
        at stop_at_dt, replacing any existing scheduled stop."""
        self._cancel_scheduled_stop()
        cancel = threading.Event()
        self._sched_cancel = cancel
        self._sched_pending = (create_video, since)

        def _waiter():
            delay = (stop_at_dt - datetime.now()).total_seconds()
            if not cancel.wait(timeout=max(0, delay)):
                self._post_to_ui(lambda: self._do_scheduled_stop(cancel, create_video, since))

        self._sched_thread = threading.Thread(target=_waiter, name="ScheduledStop", daemon=True)
        self._sched_thread.start()
        self.log_message("INFO", f"Scheduled capture stop at {stop_at_dt.strftime('%Y-%m-%d %H:%M:%S')}")

    def _do_scheduled_stop(self, cancel, create_video, since):
        """Fire the scheduled stop on the Tk thread: stop capture and optionally render."""
        # Race guard: bail if this timer was cancelled or superseded right at the deadline (the
        # cancel Event may be set, or a new schedule may have replaced self._sched_cancel, after the
        # waiter already queued this call).
        if cancel.is_set() or self._sched_cancel is not cancel:
            return
        self._sched_cancel = None
        self._sched_thread = None
        # This timer is consuming its own pending stop - the engine-STOPPED
        # callback that follows stop_capture() must not render a second time.
        self._sched_pending = None
        if self.is_capturing:
            self.stop_capture()
        if create_video:
            # Renders the session: every date folder from its start onward, filtered
            # by `since`, so a session that crossed the folder rollover is stitched
            # into one video rather than losing its earlier half.
            ok, message, _code, _resolved = self._start_remote_video(None, since)
            self.log_message("INFO" if ok else "ERROR", f"[Scheduled] {message}")

    def _cancel_scheduled_stop(self):
        """Cancel a pending scheduled stop, if any (manual stop or a new schedule)."""
        if self._sched_cancel is not None:
            _LOG.debug("cancelling pending scheduled stop (pending=%s)", self._sched_pending)
            self._sched_cancel.set()
        self._sched_cancel = None
        self._sched_thread = None
        self._sched_pending = None

    def _event_dir(self):
        """Current session's snapshot folder, for the event log (called off the Tk thread).

        Delegates to the capture engine so the folder_rollover_hour rule lives in one
        place. Raises OSError when there is no engine, which EventLog turns into a
        clean failure rather than an AttributeError out of an HTTP worker thread.
        """
        engine = self.capture_engine
        if engine is None:
            raise OSError("no active capture session")
        return engine.ensure_date_dir()

    def _remote_record_event(self, title, detail, category, when, data):
        """Record a session event for the remote API. Returns (ok, error, stored).

        Deliberately *not* wrapped in _run_on_ui: the event log touches no Tk state,
        so the HTTP worker writes straight to disk. Hopping onto the Tk thread would
        put a file write behind the UI event queue for no benefit, and a burst of
        events during a busy sequence would compete with the preview redraw.
        """
        return self.event_log.record(title, detail, category, when, data)

    def _remote_status(self):
        """Thread-safe status snapshot for the remote API."""
        return self._run_on_ui(self._build_status)

    def _build_status(self):
        """Build the /status payload (runs on the Tk thread)."""
        if self.is_capturing and self.capture_engine:
            stats = self.capture_engine.get_stats()
        else:
            stats = {
                "state": "Stopped", "frame_count": 0, "failed_frame_count": 0,
                "uptime_seconds": 0, "last_error": None,
            }
        return {
            "capturing": self.is_capturing,
            "state": stats.get("state"),
            "frame_count": stats.get("frame_count", 0),
            "failed_frame_count": stats.get("failed_frame_count", 0),
            "uptime_seconds": stats.get("uptime_seconds", 0),
            "last_error": stats.get("last_error"),
            "scheduler_enabled": self.config_manager.astro_schedule.scheduler_enabled,
            # The current/most-recent session's start (survives a stop; None after an app
            # restart). Lets a remote client render exactly this session without tracking the
            # start itself - the app is the single source of truth.
            "session_start_time": (
                self.session_start_time.strftime("%Y%m%d-%H%M%S")
                if self.session_start_time else None
            ),
        }

    def _remote_create_video(self, date, since=None):
        """Thread-safe video-creation trigger.

        Returns (ok, message, http_code, resolved_date) - resolved_date is the
        date actually targeted (e.g. the newest session when none was given), or
        None when no date could be resolved. `since` (YYYYMMDD-HHMMSS) restricts
        the render to frames captured at/after it, so one session can be rendered
        even when several sessions share a date folder.
        """
        return self._run_on_ui(lambda: self._start_remote_video(date, since))

    def _start_remote_video(self, date, since=None):
        """Resolve the target date and kick off video creation (Tk thread)."""
        since_dt = None
        if since:
            try:
                since_dt = datetime.strptime(since, "%Y%m%d-%H%M%S")
            except ValueError:
                return False, "invalid since (expected YYYYMMDD-HHMMSS)", 400, None

        output_folder = Path(self.config_manager.capture.output_folder)
        folders_arg = None
        if date:
            if not re.fullmatch(r"\d{8}", date):
                return False, "invalid date (expected YYYYMMDD)", 400, None
            target = date
        else:
            # Reuse the panel's controller: listing folders needs no ffmpeg, and a fresh
            # VideoExportController() would run `ffmpeg -version` (subprocess) on this Tk thread.
            folders = self.video_export_panel.controller.get_available_date_folders(output_folder)
            if not folders:
                return False, "no capture folders found", 404, None
            if since_dt is None:
                target = folders[0].name
            else:
                # Session-aware: the session is defined by its start time, not by a
                # single folder. Cover every existing date folder from the session's
                # start onward so a session that crossed the folder rollover is
                # stitched into one video. Later folders are harmless - the `since`
                # timestamp filter is the real selector.
                rollover = self.config_manager.schedule.folder_rollover_hour
                start_name = effective_date(since_dt, rollover).strftime("%Y%m%d")
                candidates = sorted((f for f in folders if f.name >= start_name),
                                    key=lambda f: f.name)
                if not candidates:
                    return False, f"no capture folders found for session starting {since}", 404, None
                target = candidates[0].name
                folders_arg = candidates

        # Candidate folders came from a directory listing, so only the caller-supplied
        # and newest-folder targets still need an existence check.
        if folders_arg is None and not (output_folder / target).exists():
            return False, f"no snapshots for {target}", 404, target

        # _auto_create_video_for_date does the synchronous prep (scan/preset/ffmpeg)
        # then runs the encode in a thread; surface that synchronous outcome so a
        # bad 'since', empty folder, etc. become real 404/500s instead of a 202.
        ok, message, code = self._auto_create_video_for_date(target, since=since_dt, folders=folders_arg)
        return ok, message, code, target

    def set_config_inputs_state(self, state):
        """Enable or disable configuration inputs.

        On re-enable (tk.NORMAL) the caller should follow with _apply_start_mode_ui()
        so the Start Time field stays greyed when the mode is still 'Now'.
        """
        inputs = [
            self.ip_entry, self.find_camera_btn, self.username_entry, self.password_entry,
            self.stream_path_entry, self.start_time_entry, self.end_time_entry,
            self.start_at_radio, self.start_now_radio,
            self.interval_entry, self.output_entry, self.jpeg_quality_entry,
            self.proactive_reconnect_entry,
            # Locked during capture: the engine snapshots config at session start,
            # so a mid-session rollover change would silently not apply anyway.
            self.rollover_hour_spinbox
        ]
        for widget in inputs:
            widget.configure(state=state)

    def on_status_update(self, state: CaptureState, stats: dict):
        """Callback for status updates from capture engine"""
        # Schedule UI update on main thread
        self.root.after(0, lambda: self.update_status_from_engine(state, stats))

    def on_frame_captured(self, frame):
        """Callback for frame capture"""
        # Update statistics. Engine thread: plain attribute writes, the same
        # way total_captures has always been kept.
        self.total_captures += 1
        if self._first_frame_time is None:
            self._first_frame_time = datetime.now()

        # Update last capture time and statistics on main thread
        def update_ui():
            self.last_capture_label.configure(text=datetime.now().strftime("%H:%M:%S"))
            self.update_statistics()

            # Update preview if enabled
            if self.preview_enabled.get() and frame is not None:
                self.update_preview(frame)

        self.root.after(0, update_ui)

    def on_log_message(self, level: str, message: str):
        """Callback for log messages from capture engine"""
        # Schedule log update on main thread
        self.root.after(0, lambda: self.log_message(level, message))

    def update_status_from_engine(self, state: CaptureState, stats: dict):
        """Update status display from engine stats"""
        # Update state - one color map drives both the Status panel's state label
        # and the Controls panel's dot.
        state_text = state.value
        state_colors = {
            "Stopped": "gray",
            "Starting...": "orange",
            "Running": "green",
            "Reconnecting": "orange",
            "Stopping...": "gray",
            "Error": "red"
        }
        state_color = state_colors.get(state_text, "gray")
        self.state_label.configure(text=state_text, foreground=state_color)

        # Update indicator
        self.status_indicator.itemconfig(self.indicator_circle, fill=state_color)
        self.indicator_label.configure(text=state_text)

        # Update connection status
        if state == CaptureState.RUNNING:
            self.connection_label.configure(text="Connected", foreground="green")
            self._learn_camera_mac(self.config_manager.camera.ip_address)
        elif state == CaptureState.RECONNECTING:
            self.connection_label.configure(text="Reconnecting...", foreground="orange")
        elif state == CaptureState.ERROR:
            self.connection_label.configure(text="Error", foreground="red")
        elif state == CaptureState.STARTING:
            self.connection_label.configure(text="Connecting...", foreground="orange")
        else:
            self.connection_label.configure(text="Disconnected", foreground="red")

        # Handle automatic stop when capture ends naturally (reached end time or error)
        if (state == CaptureState.STOPPED or state == CaptureState.ERROR) and self.is_capturing:
            # Clean up GUI state. A natural/automatic stop (end_dt, error) also cancels
            # any pending /capture/schedule auto-stop, so a stale timer can't later
            # stop a manually-restarted session or render with the old 'since' - but
            # the render the schedule promised is honoured below, not lost with it.
            pending = self._sched_pending  # before _cancel_scheduled_stop() clears it
            self._cancel_scheduled_stop()
            self.is_capturing = False
            # Capture ended on its own (end time, error) - close the event log here
            # too, or events would keep being accepted with no frames arriving.
            self.event_log.end_session()
            self.start_stop_btn.configure(text="Start Capture")
            self.start_stop_tooltip.update_text(CAPTURE_TOOLTIPS["start_capture"])
            # Re-enable config inputs
            self.set_config_inputs_state(tk.NORMAL)
            self._apply_start_mode_ui()
            # A session ending on its own (end time, error) never passes through
            # stop_capture, so record it here; the `and self.is_capturing` gate
            # above is what stops this firing again after a stop_capture run.
            self._record_own_session()
            # A scheduled stop with create_video was pending: render what was
            # captured now rather than never (the 2026-07-27 outage lost a whole
            # night's video this way). After teardown, so events.jsonl is closed.
            if pending:
                create_video, since = pending
                if create_video:
                    self.log_message("INFO", "[Scheduled] Capture ended before the scheduled stop - rendering the session now")
                    ok, message, _code, _resolved = self._start_remote_video(None, since)
                    self.log_message("INFO" if ok else "ERROR", f"[Scheduled] {message}")

        # Update stats
        self.frames_label.configure(text=str(stats.get('frame_count', 0)))

        uptime_seconds = stats.get('uptime_seconds', 0)
        hours = int(uptime_seconds // 3600)
        minutes = int((uptime_seconds % 3600) // 60)
        seconds = int(uptime_seconds % 60)
        self.uptime_label.configure(text=f"{hours}:{minutes:02d}:{seconds:02d}")

    def update_status(self):
        """Periodic status update"""
        if self.is_capturing and self.capture_engine:
            stats = self.capture_engine.get_stats()
            state = self.capture_engine.state
            self.update_status_from_engine(state, stats)
            self.update_statistics()

        # Schedule next update
        if self.is_capturing:
            self.root.after(1000, self.update_status)

    def toggle_preview(self):
        """Toggle preview on/off"""
        if not self.preview_enabled.get():
            # Clear preview
            self.preview_canvas.delete("preview_image")
            if self.preview_placeholder:
                self.preview_canvas.itemconfig(self.preview_placeholder, state="normal")

    def on_canvas_resize(self, event=None):
        """Handle canvas resize - update preview to fit"""
        # Re-render current preview if available
        if self.current_preview_image is not None:
            self.update_preview(self.current_preview_image)

        # Update placeholder position to center
        if self.preview_placeholder:
            canvas_w = self.preview_canvas.winfo_width()
            canvas_h = self.preview_canvas.winfo_height()
            self.preview_canvas.coords(self.preview_placeholder, canvas_w // 2, canvas_h // 2)

    def update_preview(self, frame):
        """Update the preview canvas with new frame - auto-scales to fill canvas"""
        try:
            # Store original frame
            self.current_preview_image = frame

            # Convert BGR to RGB
            frame_rgb = frame[:, :, ::-1].copy()

            # Get canvas size
            canvas_w = self.preview_canvas.winfo_width()
            canvas_h = self.preview_canvas.winfo_height()

            # Skip if canvas not yet sized
            if canvas_w <= 1 or canvas_h <= 1:
                return

            # Calculate scaling to fit canvas while maintaining aspect ratio
            h, w = frame_rgb.shape[:2]
            scale = min(canvas_w / w, canvas_h / h)
            new_w, new_h = int(w * scale), int(h * scale)

            # Resize frame
            pil_image = Image.fromarray(frame_rgb)
            pil_image = pil_image.resize((new_w, new_h), Image.LANCZOS)

            # Convert to PhotoImage
            self.preview_photo = ImageTk.PhotoImage(pil_image)

            # Update canvas - delete old image first
            self.preview_canvas.delete("preview_image")

            # Center the image
            x = canvas_w // 2
            y = canvas_h // 2

            self.preview_canvas.create_image(x, y, image=self.preview_photo, tags="preview_image")

            # Hide placeholder
            if self.preview_placeholder:
                self.preview_canvas.itemconfig(self.preview_placeholder, state="hidden")

        except Exception as e:
            self.log_message("WARNING", f"Preview update failed: {e}")

    def update_statistics(self):
        """Update statistics display"""
        # Get failed count from capture engine if available
        failed_count = 0
        if self.capture_engine:
            stats = self.capture_engine.get_stats()
            failed_count = stats.get('failed_frame_count', 0)
        else:
            failed_count = self.failed_captures

        # Total attempts = successful + failed
        total_attempts = self.total_captures + failed_count

        # Total captures (successful only)
        self.total_captures_label.configure(text=str(self.total_captures))

        # Success rate based on total attempts
        if total_attempts > 0:
            success_rate = (self.total_captures / total_attempts) * 100
            self.success_rate_label.configure(text=f"{success_rate:.1f}%")
        else:
            self.success_rate_label.configure(text="100%")

        # Session duration
        if self.session_start_time:
            duration = (datetime.now() - self.session_start_time).total_seconds()
            hours = int(duration // 3600)
            minutes = int((duration % 3600) // 60)
            seconds = int(duration % 60)
            self.session_duration_label.configure(text=f"{hours}:{minutes:02d}:{seconds:02d}")

        # Average interval
        if self.total_captures > 1 and self.session_start_time:
            duration = (datetime.now() - self.session_start_time).total_seconds()
            avg_interval = duration / (self.total_captures - 1)
            self.avg_interval_label.configure(text=f"{avg_interval:.1f}s")

    def _scheduler_create_video(self, date_str: str, session_start=None):
        """Nightly auto-video for the astro scheduler (runs on the main thread,
        invoked via after()).

        With a known session start this renders exactly the session - the same
        session-aware path as the scheduled stop and POST /video/create - so a
        session that crossed the folder rollover is stitched whole, and frames
        captured before the session (e.g. a framing check) stay out of it.
        Without a start (shouldn't happen in practice) it falls back to the
        whole-folder render for the scheduler's date.
        """
        if session_start is not None:
            since = session_start.strftime("%Y%m%d-%H%M%S")
            ok, message, _code, _resolved = self._start_remote_video(None, since)
            self.log_message("INFO" if ok else "ERROR", f"[Auto Video] {message}")
        else:
            self._auto_create_video_for_date(date_str)

    def _auto_create_video_for_date(self, date_str: str, since=None, folders=None):
        """
        Automatically create a timelapse video for a specific date's captures.

        Args:
            date_str: Date string in YYYYMMDD format; names the output video and
                keys the capture history entry.
            since: Optional datetime; if set, only frames captured at/after it are
                included, so a session that shares a date folder with earlier
                frames (e.g. a test run) renders only its own footage.
            folders: Optional ascending list of date folders to scan as one merged
                collection - the session-aware path, for a session that may have
                crossed the folder rollover. None keeps the single-folder behaviour
                (scan output_folder/date_str).

        Returns:
            (ok: bool, message: str, http_code: int) for the synchronous outcome.
            ok=True (202) means the encode was kicked off in the background;
            synchronous failures (missing folder/preset/ffmpeg, no frames, prepare
            error) are reported so the remote API can surface them. The scheduler
            ignores the return value.
        """
        self.log_message("INFO", f"[Auto Video] Starting video creation for {date_str}")

        try:
            # Get the snapshots folder for this date
            output_folder = Path(self.config_manager.capture.output_folder)
            date_folder = output_folder / date_str

            # Candidate lists come from a directory listing, so only the
            # single-folder path needs the existence check.
            if folders is None and not date_folder.exists():
                self.log_message("ERROR", f"[Auto Video] Folder not found: {date_folder}")
                return False, f"no snapshots folder for {date_str}", 404

            # Get video settings from Video Export tab
            preset_name = self.video_export_panel.preset_var.get()
            if not preset_name:
                preset_name = "Standard 24fps"  # Default fallback

            # Get output folder from Video Export tab's output file path
            video_output_path = self.video_export_panel.output_file_entry.get()
            if video_output_path:
                video_output_folder = str(Path(video_output_path).parent)
            else:
                video_output_folder = "videos"  # Default fallback

            # Initialize preset manager and get preset
            preset_manager = PresetManager()
            settings = preset_manager.get_preset(preset_name)
            if not settings:
                self.log_message("ERROR", f"[Auto Video] Preset not found: {preset_name}")
                return False, f"video preset not found: {preset_name}", 500

            # Don't open video automatically when creating via scheduler
            settings.open_when_done = False

            # Fresh controller (isolated export state) but reuse the already-probed
            # ffmpeg wrapper so we don't run `ffmpeg -version` again on the Tk thread.
            controller = VideoExportController(self.video_export_panel.controller.ffmpeg_wrapper)

            # Check FFmpeg
            ffmpeg_ok, ffmpeg_msg = controller.check_ffmpeg()
            if not ffmpeg_ok:
                self.log_message("ERROR", f"[Auto Video] {ffmpeg_msg}")
                return False, ffmpeg_msg, 500

            # Scan for images - across every candidate folder on the session-aware
            # path, so a rollover-crossing session renders as one video.
            if folders is None:
                success, collection, msg = controller.scan_folder(date_folder, since=since)
            else:
                if len(folders) > 1:
                    self.log_message("INFO", "[Auto Video] Session may span "
                                     f"{len(folders)} folders: {', '.join(f.name for f in folders)}")
                success, collection, msg = controller.scan_folders(folders, since=since)
            if not success:
                self.log_message("ERROR", f"[Auto Video] {msg}")
                return False, msg, 404

            self.log_message("INFO", f"[Auto Video] Found {collection.total_count} images")

            # Prepare output path
            output_path = Path(video_output_folder)
            if not output_path.is_absolute():
                output_path = Path.cwd() / output_path
            output_path.mkdir(parents=True, exist_ok=True)

            output_file = output_path / video_filename(date_str, settings.format)

            # Prepare and run export
            # Pass `since` so the overlay covers this session's events only, matching
            # the frame filter applied by scan_folder above. Event overlays come from
            # config/app_config.json, not the preset - this is the unattended path
            # (scheduler and POST /video/create), so it must honour the same saved
            # setting the Video Export tab shows.
            success, job, msg = controller.prepare_export(
                settings, collection, output_file, since=since,
                log_callback=lambda m: self.log_message("INFO", f"[Auto Video] {m}"),
                event_overlay=self.config_manager.ui.event_overlay,
                event_overlay_seconds=self.config_manager.ui.event_overlay_seconds,
                event_csv=self.config_manager.ui.event_csv,
                frame_counter=self.config_manager.ui.frame_counter_overlay,
                temp_dir=self.config_manager.ui.temp_export_dir)
            if not success:
                self.log_message("ERROR", f"[Auto Video] {msg}")
                return False, msg, 500

            # Progress callback for logging
            def progress_callback(status: str, progress: float, info):
                if progress > 0:
                    self.log_message("INFO", f"[Auto Video] {status}: {progress:.0f}%")

            # Check if we should delete snapshots after video creation. Set on the Video
            # Export tab - it applies to every render, not just scheduled ones.
            delete_snapshots = self.config_manager.ui.delete_snapshots_after_video

            # Run export (this runs in current thread, called via after() so it's safe)
            def run_export():
                result = controller.export_video(
                    job,
                    progress_callback=progress_callback,
                    log_callback=lambda msg: self.log_message("INFO", f"[Auto Video] {msg}")
                )

                if result.success:
                    self.log_message("INFO", f"[Auto Video] Video created: {result.output_file}")

                    # Hand the video to the configured delivery method (Discord
                    # webhook or MQTT broker) - both are no-ops when unconfigured.
                    try:
                        if self._deliver_video(result.output_file, date_str):
                            self.log_message("INFO", "[Auto Video] Video delivery completed")

                            # Optionally delete the generated video after a successful delivery
                            try:
                                if self.config_manager.astro_schedule.delete_video_after_discord_upload:
                                    result.output_file.unlink()
                                    self.log_message("INFO", f"[Auto Video] Deleted video after delivery: {result.output_file}")
                            except Exception as e:
                                self.log_message("WARNING", f"[Auto Video] Failed to delete video file: {e}")
                    except Exception as e:
                        self.log_message("ERROR", f"[Auto Video] Video delivery failed: {e}")

                    # Update capture history to mark video as created
                    try:
                        capture_history = get_capture_history()
                        capture_history.update_video_created(date_str, True)
                    except Exception as e:
                        self.log_message("WARNING", f"[Auto Video] Could not update capture history: {e}")

                    # Delete the rendered frames if enabled - exactly what went into
                    # the video, so a `since`-filtered render can't remove frames it
                    # never used. Unattended path - never prompts; the Video Export
                    # tab confirms instead, since a human is there.
                    if delete_snapshots:
                        VideoExportController.delete_rendered_snapshots(
                            collection.images,
                            lambda m: self.log_message("INFO", f"[Auto Video] {m}"))
                else:
                    self.log_message("ERROR", f"[Auto Video] Export failed: {result.message}")

            # Run in a thread to avoid blocking UI
            threading.Thread(target=run_export, daemon=True).start()
            return True, f"video creation started for {date_str}", 202

        except Exception as e:
            self.log_message("ERROR", f"[Auto Video] Failed: {e}")
            return False, f"video creation failed: {e}", 500

    def on_closing(self):
        """Handle window close event"""
        _LOG.debug("window close requested (is_capturing=%s)", self.is_capturing)
        # Confirm first when capturing; only tear down once the user commits to
        # quitting, so Cancel leaves the window, tray icon, and scheduler intact.
        if self.is_capturing:
            if not messagebox.askokcancel("Quit", "Capture is running. Stop and quit?"):
                return
            self.stop_capture()

        # Clean up scheduler and remote API, then auto-save all settings.
        if hasattr(self, 'scheduling_panel'):
            self.scheduling_panel.cleanup()
        self._cancel_scheduled_stop()  # drop any pending auto-stop so its timer can't fire mid-shutdown
        if getattr(self, 'remote_server', None):
            self.remote_server.stop()
        # The Integrations tab self-saves on <FocusOut>/<Return>, which never fires
        # if the window is closed while an entry still has focus - so a broker host
        # or webhook URL typed as the last action would be lost. Flush it first;
        # save_config() below only writes what the shared config already holds.
        if hasattr(self, 'integrations_panel'):
            try:
                self.integrations_panel._save_to_config()
            except Exception as e:
                self.log_message("WARNING", f"Could not save Integrations settings: {e}")
        self.save_config()
        self.cleanup_tray()
        _LOG.debug("shutdown complete - destroying window")
        self.root.destroy()


def main():
    """Main entry point"""
    root = tk.Tk()
    app = RTSPTimelapseGUI(root)
    root.protocol("WM_DELETE_WINDOW", app.on_closing)
    root.mainloop()


if __name__ == "__main__":
    main()

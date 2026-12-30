"""
Kicks ipcam when it misbehaves and brings it back online

ipcam can stop serving RTSP, freeze, or lose the camera after a brief USB
disconnect. In the last case it never closes the old /dev/video20, so the kernel
gives the returning camera the next free number (video21). ipcam never notices,
and the "camera disconnected" error stays until a manual reboot. We restart ipcam, which
frees video20, then rebind the camera so it comes back as video20 and the new
ipcam picks it up.

Everything is driven by ipcam's heartbeat on device/inter/report/ipcam. The port
322 probe and RTSP restore only run when the user has RTSP enabled. After a
restart we clear the camera HMS codes the old ipcam left behind.

ipcam also leaks rkvenc encoder buffers. After about a week the 32MB CMA pool is
empty and every frame logs "mpp_buffer_create failed": live view and recording
die and the printer shows "Unformatted MicroSD card" on a healthy card, while
the heartbeat and port 322 look fine. We watch the syslog for those failures
and restart ipcam, which frees the buffers.

A restart during a print makes ipcam start a new timelapse, and the frames from
before it are lost. So before restarting mid-print we move the continuous
recording segments that cover the print so far out of ipcam's rotation, into
/mnt/sdcard/x1plus/preserved_recordings/<time>_<print>/, so the start of the
timelapse can be rebuilt from them. The segment that was open at the restart is
left without a moov atom; untrunc can repair it.

Works in cloud, LAN, and Shield modes

Settings:
  camera.watchdog.interval - int, port 322 probe interval in seconds (default: 60)
  camera.watchdog.preserve_keep - int, mid-print restarts to keep recordings for
                                  (default: 5, 0 = don't keep any)

[X1PLUS_MODULE_INFO]
module:
  name: camera_watchdog
  default_enabled: true
[END_X1PLUS_MODULE_INFO]
"""

import asyncio
import errno
import json
import logging
import os
import signal
import ssl
import subprocess
import threading
import time

import x1plus.dds

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL      = 60
PROBE_TIMEOUT         = 10
IPCAM_PORT            = 322
IPCAM_INIT            = "/etc/init.d/S99ipcam_service"
IPCAM_PIDFILE         = "/var/run/ipcam.pid"
ACCESS_TOKEN          = "/config/device/access_token"
PRINTER_JSON          = "/config/screen/printer.json"

WATCH_INTERVAL        = 2

# ipcams heartbeat comes every 2s. Anything older isnt trusted.
REPORT_MAX_AGE        = 10
HEARTBEAT_TIMEOUT     = 30

RESTART_READY_TIMEOUT = 60
STOP_KILL_TIMEOUT     = 5
RESTART_GIVE_UP_TIME  = 600

RTSP_INIT_ATTEMPTS    = 3
RTSP_INIT_TIMEOUT     = 10
# ipcam needs a moment after the camera comes back before an rtsp toggle will work, if not it throws an
# hms code (at least for me it does.)
RTSP_RESTORE_DELAY    = 3

CAMERA_GONE_TIMEOUT   = 10
CAMERA_RETURN_TIMEOUT = 20
USB_DRIVER            = "/sys/bus/usb/drivers/usb"

# The camera hms codes ipcam causes, ipcam should clear them itself
# when the camera comes back but if we kill it nothing does,
# so we clear them when we restart it.
# 0x00030006 is "Unformatted MicroSD card", raised when recording fails because
# ipcam ran out of encoder buffers.
HMS_CAMERA_ATTR       = 0x05000100
HMS_CAMERA_CODES      = (0x00020001, 0x00020002, 0x00020003, 0x00030006)

# The encoder leak shows up here; /tmp/syslog.log rotates fast so only the tail matters.
SYSLOG                = "/tmp/syslog.log"
SYSLOG_TAIL_BYTES     = 256 * 1024

RECORD_DIR            = "/mnt/sdcard/ipcam"
PRESERVE_DIR          = "/mnt/sdcard/x1plus/preserved_recordings"
DEFAULT_PRESERVE_KEEP = 5
FALLBACK_LOOKBACK     = 4 * 3600
PUSHALL_TIMEOUT       = 10
PRINTING_STATES       = ("PREPARE", "RUNNING", "PAUSE", "SLICING")


# True if rtsp is turned on in the LAN access settings
def _rtsp_wanted():
    try:
        with open(PRINTER_JSON) as f:
            return json.load(f).get("rtspServer") is True
    except (OSError, ValueError):
        return False


def _ipcam_pid():
    # the pidfile can be stale and point at some other process that got the same number,
    # so make sure its actually ipcam before we kill anything
    try:
        with open(IPCAM_PIDFILE) as f:
            pid = int(f.read())
        with open(f"/proc/{pid}/comm") as f:
            return pid if f.read().strip() == "ipcam" else None
    except (OSError, ValueError):
        return None


# True if ipcam is still holding a deleted /dev/video node, means its lost the camera.
def _ipcam_holds_deleted_video():
    pid = _ipcam_pid()
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return False
    for fd in fds:
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if target.startswith("/dev/video") and target.endswith("(deleted)"):
            return True
    return False


# Number of mpp_buffer_create failures this ipcam has logged in the recent syslog.
# Counted per pid so a fresh ipcam starts at zero.
def _encoder_failures(pid):
    if not pid:
        return 0
    try:
        with open(SYSLOG, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - SYSLOG_TAIL_BYTES))
            tail = f.read().decode(errors="replace")
    except OSError:
        return 0
    return tail.count(f"ipcam[{pid}]: mpp_buffer: mpp_buffer_create failed")


def _preserve_segments(start, end, label, keep):
    """
    Move the recording segments covering [start, end] out of ipcam's rotation.
    A rename on the same card, so it's instant and costs no space. Keeps the newest `keep` events.

    Segments are picked by modification time (when ipcam last wrote them), not by
    the time in their names: the names are in ipcam's local time and x1plusd may
    not have the same TZ. Any segment last written after the print started
    overlaps the print, including the one that was already open when it began.
    """
    picked = []
    try:
        for n in os.listdir(RECORD_DIR):
            if not (n.startswith("ipcam-record.") and n.endswith(".mp4")):
                continue
            st = os.stat(os.path.join(RECORD_DIR, n))
            if st.st_size > 0 and start <= st.st_mtime <= end:
                picked.append((st.st_mtime, n))
    except OSError as e:
        logger.warning(f"cannot list {RECORD_DIR}: {e}")
        return
    picked = [n for _, n in sorted(picked)]
    if not picked:
        logger.info("no recording segments for this print, nothing to preserve")
        return

    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in label)[:60] or "print"
    dest = os.path.join(PRESERVE_DIR, time.strftime("%Y-%m-%d_%H-%M-%SZ", time.gmtime(end)) + "_" + safe)
    os.makedirs(os.path.join(dest, "thumbnail"), exist_ok=True)
    moved = 0
    for n in picked:
        try:
            os.rename(os.path.join(RECORD_DIR, n), os.path.join(dest, n))
            moved += 1
        except OSError as e:
            if e.errno == errno.EXDEV:
                # sd_offload has bind-mounted the recordings onto USB, a rename can't reach the SD card
                logger.warning(f"{RECORD_DIR} is on another filesystem (sd_offload?), not preserving recordings")
                break
            logger.warning(f"could not preserve {n}: {e}")
            continue
        thumb = os.path.join(RECORD_DIR, "thumbnail", n[:-4] + ".jpg")
        try:
            os.rename(thumb, os.path.join(dest, "thumbnail", os.path.basename(thumb)))
        except OSError:
            pass
    if not moved:
        subprocess.run(["rm", "-rf", dest], capture_output=True)
        return
    with open(os.path.join(dest, "README.txt"), "w") as f:
        f.write(f"ipcam was restarted mid-print by camera_watchdog.\n"
                f"Print: {label}\n"
                f"Print started: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(start))}\n"
                f"ipcam restarted: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(end))}\n"
                f"start_epoch={int(start)}\n"
                f"restart_epoch={int(end)}\n"
                f"These {moved} continuous-recording segments cover the print up to the restart.\n"
                f"The printer's own timelapse for this print only starts at the restart.\n"
                f"The last segment was open at the restart and has no moov atom; repair it with untrunc.\n")

    try:
        events = sorted(d for d in os.listdir(PRESERVE_DIR) if os.path.isdir(os.path.join(PRESERVE_DIR, d)))
        for old in events[:-keep]:
            subprocess.run(["rm", "-rf", os.path.join(PRESERVE_DIR, old)], capture_output=True)
            logger.info(f"removed old preserved recordings {old}")
    except OSError:
        pass
    logger.info(f"preserved {moved} recording segments in {dest}")


# The camera's USB device: 1-1.5 behind the Expanders hub, should be 1-1 on a bare printer.
def _usb_camera():
    base = "/sys/class/video4linux"
    try:
        nodes = sorted(os.listdir(base))
    except OSError:
        return None
    for node in nodes:
        # .../1-1/1-1.5/1-1.5:1.0 -> 1-1.5
        interface = os.path.realpath(f"{base}/{node}/device")
        if "/usb" not in interface or ":" not in os.path.basename(interface):
            continue
        return os.path.basename(os.path.dirname(interface))
    return None


def _rebind_usb_device(device):
    if os.path.exists(f"{USB_DRIVER}/{device}"):
        with open(f"{USB_DRIVER}/unbind", "w") as f:
            f.write(device)
        time.sleep(1)
    with open(f"{USB_DRIVER}/bind", "w") as f:
        f.write(device)


class CameraWatchdog:
    def __init__(self, daemon):
        self.daemon = daemon
        # (time received, ipcam report), set from the heartbeat thread.
        self.report = (time.monotonic(), {})

        self.last_restart = None  # Only restarts for a hang count toward giving up.
        self.gave_up = False
        self.gave_up_why = None
        self.ipcam = (None, time.monotonic())  # (pid, first seen)

        self.camera_was_present = None
        self.camera_device = None
        self.camera_off_usb = False
        self.camera_handled = False
        self.restore_failed = False
        self.rtsp_off_since = None
        self.camera_gone_since = None

        self.lock = asyncio.Lock()

        self._liveview_pub = x1plus.dds.publisher("device/request/liveview")
        self._hms_pub = x1plus.dds.publisher("device/inter/report/hms")
        heartbeats = x1plus.dds.subscribe("device/inter/report/ipcam")
        threading.Thread(target=self._read_heartbeats, args=(heartbeats,), daemon=True).start()

    def _read_heartbeats(self, q):
        while True:
            msg = q.get()
            try:
                self.report = (time.monotonic(), json.loads(msg)["ipcam"]["ipcam"])
            except Exception as e:
                logger.warning(f"could not handle DDS message {msg!r}: {e}")

    def _ipcam_report(self):
        received, ipcam = self.report
        return ipcam if time.monotonic() - received <= REPORT_MAX_AGE else None

    def _camera_present(self):
        ipcam = self._ipcam_report() or {}
        return {"1": True, "0": False}.get(ipcam.get("ipcam_dev"))

    def _rtsp_on(self):
        url = (self._ipcam_report() or {}).get("rtsp_url")
        return None if url is None else url != "disable"

    async def _wait_for(self, pred, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            await asyncio.sleep(0.5)
        return pred()

    async def _restart_ipcam(self):
        """
        Stop ipcam and wait for service_check to start a new one.
        if ipcam is still around after STOP_KILL_TIMEOUT
        we kill it. Then we wait for a heartbeat from the new ipcam.
        """
        logger.warning("restarting ipcam")
        status = await self._print_status() if self._preserve_keep() > 0 else None
        # only stop it if its actually running, the init script just signals whatever
        # pid is in the pidfile without checking
        pid = _ipcam_pid()
        if pid:
            result = await asyncio.to_thread(subprocess.run, [IPCAM_INIT, "stop"], capture_output=True, text=True)
            if result.returncode != 0:
                logger.error(f"ipcam stop returned {result.returncode}: {result.stderr.strip()}")
                return

            # stop only sends SIGTERM which a hung ipcam can ignore, and service_check
            # wont start a new one till the old one is gone.
            if not await self._wait_for(lambda: _ipcam_pid() != pid, STOP_KILL_TIMEOUT):
                logger.warning(f"ipcam (pid {pid}) ignored SIGTERM, killing it")
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        if status is not None:
            await self._preserve_print_so_far(status)

        # old ipcam is dead so nothing is going to clear the hms codes it raised, anything
        # the new one raises after this is legit
        for code in HMS_CAMERA_CODES:
            self._hms_pub(json.dumps({"attr": HMS_CAMERA_ATTR, "code": code, "ctrl": 0}))
        logger.info("cleared the camera HMS codes the old ipcam left behind")

        # A heartbeat after this can only be from the new ipcam.
        stopped = time.monotonic()
        if await self._wait_for(lambda: self.report[0] > stopped, RESTART_READY_TIMEOUT):
            logger.info(f"ipcam is back after {time.monotonic() - stopped:.1f}s")
        else:
            logger.error(f"ipcam did not come back within {RESTART_READY_TIMEOUT}s")

    def _preserve_keep(self):
        try:
            return int(self.daemon.settings.get("camera.watchdog.preserve_keep", DEFAULT_PRESERVE_KEEP))
        except (TypeError, ValueError):
            return DEFAULT_PRESERVE_KEEP

    async def _print_status(self):
        """Fresh print status from local MQTT, or None"""
        if not getattr(self.daemon.mqtt, "mqttc", None):
            return None
        # ask for a full report rather than trusting whatever came last
        with self.daemon.mqtt.report_messages() as q:
            await self.daemon.mqtt.publish_request({"pushing": {"sequence_id": "0", "command": "pushall"}})
            deadline = time.monotonic() + PUSHALL_TIMEOUT
            while time.monotonic() < deadline:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=deadline - time.monotonic())
                except asyncio.TimeoutError:
                    break
                status = msg.get("print", {})
                if status.get("gcode_state"):
                    return status
        logger.info("no print status from MQTT, not preserving recordings")
        return None

    @staticmethod
    def _print_start(status, now):
        """When the running print started, as an epoch, or None"""
        try:
            start = float(status.get("gcode_start_time") or 0)
            if 0 < start < now:
                return start
        except (TypeError, ValueError):
            pass
        # X1 reports don't carry gcode_start_time. The gcode file is unpacked
        # a few seconds before the print starts, so its mtime is close enough.
        try:
            start = os.path.getmtime(status.get("gcode_file") or "")
            if 0 < start < now:
                return start
        except (OSError, TypeError):
            pass
        return None

    async def _preserve_print_so_far(self, status):
        if status.get("gcode_state") not in PRINTING_STATES:
            return
        now = time.time()
        start = self._print_start(status, now)
        if start is None:
            logger.info(f"no print start time, keeping the last {FALLBACK_LOOKBACK // 3600}h of recordings")
            start = now - FALLBACK_LOOKBACK
        label = status.get("subtask_name") or "print"
        try:
            await asyncio.to_thread(_preserve_segments, start, now, label, self._preserve_keep())
        except Exception as e:
            logger.exception(f"could not preserve recordings: {e}")

    async def _restart_hung_ipcam(self, why):
        """
        Restart ipcam if its hung, unless restarting it isnt helping

        If it needs another restart within RESTART_GIVE_UP_TIME we stop trying and leave it
        alone until the probe sees its healthy again.
        """
        if self.gave_up:
            return
        if self.last_restart is not None and time.monotonic() - self.last_restart < RESTART_GIVE_UP_TIME:
            logger.error(f"ipcam {why} again within {RESTART_GIVE_UP_TIME}s of a restart, "
                         "leaving it alone until it recovers")
            self.gave_up = True
            self.gave_up_why = why
            return
        logger.warning(f"ipcam {why}")
        self.last_restart = time.monotonic()
        await self._restart_ipcam()

    async def _recover_camera(self):
        # Takes the lock itself.
        device = self.camera_device
        async with self.lock:
            if self._camera_present():
                return True
            if _ipcam_holds_deleted_video():
                logger.warning("ipcam is holding the camera's old video device")
                await self._restart_ipcam()
            logger.warning(f"re-binding USB device {device}")
            try:
                await asyncio.to_thread(_rebind_usb_device, device)
            except Exception as e:
                logger.error(f"could not re-bind USB device {device}: {e}")
                return False
            return await self._wait_for(self._camera_present, CAMERA_RETURN_TIMEOUT)

    async def _restore_rtsp(self):
        try:
            with open(ACCESS_TOKEN) as f:
                passwd = f.read().strip()
        except OSError as e:
            logger.error(f"could not read {ACCESS_TOKEN}: {e}")
            return False
        for attempt in range(1, RTSP_INIT_ATTEMPTS + 1):
            await self._send_liveview_init(passwd)
            if await self._wait_for(lambda: self._rtsp_on() or not _rtsp_wanted(), RTSP_INIT_TIMEOUT):
                if self._rtsp_on():
                    logger.info(f"RTSP server is on again (attempt {attempt})")
                return True
        logger.error("RTSP server did not come back on -- toggle it in LAN access settings")
        return False

    async def _send_liveview_init(self, passwd):
        # The same start/stop that bbl_screen sends. The retries in _restore_rtsp
        # cover a freshly started ipcam missing the first one.
        def send(seq, op):
            self._liveview_pub(json.dumps({"command": "liveview", "op_protocols": [op],
                                           "peer_host": "x1plusd", "sequence_id": seq, "version": 1}))

        send("1", {"command": "deinit", "type": "rtsp"})
        await asyncio.sleep(1)
        if _rtsp_wanted():  # The user may have just turned it off.
            send("2", {"command": "init", "type": "rtsp", "media_port": IPCAM_PORT, "server_use_tls": 1,
                       "streams_cfg": "default", "username": "bblp", "passwd": passwd})

    async def _watch_heartbeat(self):
        pid = _ipcam_pid()
        if pid != self.ipcam[0]:
            self.ipcam = (pid, time.monotonic())
        silent = time.monotonic() - max(self.report[0], self.ipcam[1])
        # Not tied to the RTSP setting: a frozen ipcam can break cloud live view and recording too afaik.
        if pid and silent > HEARTBEAT_TIMEOUT:
            async with self.lock:
                await self._restart_hung_ipcam(f"has sent no heartbeat for {silent:.0f}s")

    async def _watch_rtsp(self):
        off = _rtsp_wanted() and self._camera_present() and self._rtsp_on() is False
        if not off:
            self.restore_failed = False
            self.rtsp_off_since = None
            return
        now = time.monotonic()
        if self.rtsp_off_since is None:
            self.rtsp_off_since = now
        if self.restore_failed or now - self.rtsp_off_since < RTSP_RESTORE_DELAY:
            return
        self.rtsp_off_since = None
        logger.info("RTSP server is enabled but off, turning it on")
        async with self.lock:
            self.restore_failed = not await self._restore_rtsp()

    async def _watch_camera(self):
        """
        Get the camera back if ipcam lost it

        If ipcam says the camera is gone for CAMERA_GONE_TIMEOUT but its still on usb, ipcam
        lost track of it so we try to recover it once. If its off usb there's nothing to
        rebind so we just log it once and wait for it to come back
        """
        present = self._camera_present()
        # remember where it is, cant look it up once its off the bus
        self.camera_device = _usb_camera() or self.camera_device
        if present:
            self.camera_handled = False
        if present is not None and present != self.camera_was_present:
            logger.log(logging.INFO if present else logging.WARNING,
                       "camera connected" if present else "camera disconnected")
            self.camera_was_present = present

        # moving on or off the bus restarts the timeout.
        gone = present is False
        off_usb = gone and not os.path.exists(f"/sys/bus/usb/devices/{self.camera_device}")
        if off_usb != self.camera_off_usb:
            self.camera_off_usb = off_usb
            self.camera_handled = False
            self.camera_gone_since = None
        if not gone:
            self.camera_gone_since = None
            return
        now = time.monotonic()
        if self.camera_gone_since is None:
            self.camera_gone_since = now
        if self.camera_handled or now - self.camera_gone_since < CAMERA_GONE_TIMEOUT:
            return
        self.camera_gone_since = None
        self.camera_handled = True
        if off_usb:
            logger.error("camera is off USB -- check the cable, or power-cycle the printer")
            return
        logger.warning(f"camera has been gone for {CAMERA_GONE_TIMEOUT}s")
        if await self._recover_camera():
            logger.info("camera is back")
        else:
            logger.error("camera did not come back -- check the cable, or power-cycle the printer")

    async def _watch(self):
        while True:
            await asyncio.sleep(WATCH_INTERVAL)
            if self.lock.locked():
                # something is restarting, so start the timers over after
                self.rtsp_off_since = self.camera_gone_since = None
                continue
            for watch in (self._watch_heartbeat, self._watch_camera, self._watch_rtsp):
                try:
                    await watch()
                except Exception as e:
                    logger.exception(f"{watch.__name__} failed: {e}")

    async def _probe(self):
        """
        Checks ipcam is still serving by doing a TLS handshake on port 322

        We close it straight away without sending any rtsp so it doesnt show up as a client
        to ipcam or bbl_screen. A hung ipcam either refuses the connection or times out.
        """
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", IPCAM_PORT, ssl=ssl_ctx), timeout=PROBE_TIMEOUT)
            writer.close()
            await writer.wait_closed()
            return True
        except (asyncio.TimeoutError, OSError, ssl.SSLError) as e:
            logger.warning(f"camera probe failed: {e!r}")
            return False

    async def _check_encoder(self):
        failures = _encoder_failures(_ipcam_pid())
        if failures:
            await self._restart_hung_ipcam(f"is failing encoder allocations ({failures} in the recent log)")
        elif self.gave_up and (self.gave_up_why or "").startswith("is failing encoder"):
            logger.info("ipcam encoder is healthy again, re-arming")
            self.gave_up = False
            self.gave_up_why = None

    async def _check(self):
        # Not tied to the RTSP setting: the leak kills cloud live view and recording.
        await self._check_encoder()
        # Port 322 only listens while RTSP is on.
        should_listen = lambda: _rtsp_wanted() and self._rtsp_on()
        if not should_listen():
            return
        healthy = await self._probe()
        if not healthy:
            # It might just be restarting, so check again.
            await asyncio.sleep(REPORT_MAX_AGE)
            if not should_listen():
                return
            healthy = await self._probe()

        if not healthy:
            await self._restart_hung_ipcam("is not answering on port 322")
        elif self.gave_up:
            logger.info("ipcam is healthy again, re-arming")
            self.gave_up = False
            self.gave_up_why = None

    async def task(self):
        asyncio.create_task(self._watch())
        logger.info("camera watchdog started")
        while True:
            await asyncio.sleep(self.daemon.settings.get("camera.watchdog.interval", DEFAULT_INTERVAL))
            try:
                async with self.lock:
                    await self._check()
            except Exception as e:
                logger.exception(f"camera check failed: {e}")


_daemon = None

def load(daemon):
    global _daemon
    _daemon = daemon
    daemon.camera_watchdog = CameraWatchdog(daemon=daemon)

def start():
    asyncio.create_task(_daemon.camera_watchdog.task())

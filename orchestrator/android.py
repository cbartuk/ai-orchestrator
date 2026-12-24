"""Typed actions on one Android emulator, executed by the controller on the host.

The adb server controls every connected device and offers a shell, so it is never exposed to a model or to the
command sandbox. A model may only choose one of the actions below and fill in typed values; the controller
builds the fixed adb call for the configured emulator. Input and screenshots work only while the project's app
(or the system permission dialog it opened) is in front, so nothing else on the emulator is read or operated.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable

from .policy import Command, Config

UNAVAILABLE = 127
_FRONT = ("com.android.permissioncontroller", "com.google.android.permissioncontroller")
_KEYS = {"BACK": "4", "ENTER": "66", "TAB": "61", "DEL": "67"}
_PERMISSIONS = ("ACCESS_FINE_LOCATION", "ACCESS_COARSE_LOCATION", "POST_NOTIFICATIONS")
_ACTIONS: dict[str, tuple[dict[str, str], str]] = {
    "device-status": ({}, "Emulator, installed app, foreground app and dev server connection"),
    "device-install": ({"apk": "path"}, "Install or update the project's APK (app data is kept)"),
    "device-launch": ({}, "Bring the app to the front; starts it if necessary"),
    "device-reload": ({}, "Reload the JavaScript bundle from the running Metro server"),
    "device-permit": ({"permission": "choice:" + "|".join(_PERMISSIONS)}, "Grant one runtime permission to the app"),
    "device-screenshot": ({"name": "name"}, "Save a screenshot; the answer names the file, open it with Read"),
    "device-ui": ({}, "Visible texts and controls with their centre coordinates"),
    "device-tap": ({"x": "int", "y": "int"}, "Tap at pixel coordinates"),
    "device-swipe": ({"x1": "int", "y1": "int", "x2": "int", "y2": "int", "ms": "int"}, "Swipe or drag"),
    "device-text": ({"text": "name"}, "Type into the focused field"),
    "device-key": ({"key": "choice:" + "|".join(_KEYS)}, "Press a key"),
    "device-wait": ({"seconds": "int"}, "Wait, at most 60 seconds"),
    "device-location": ({"lat": "decimal", "lon": "decimal"}, "Set the simulated GPS position"),
    "device-route": ({"track": "track", "speed": "decimal"},
                     "Walk along lat,lon;lat,lon;... with one GPS fix per second; speed in m/s, at most 15 minutes"),
    "device-logcat": ({"lines": "int"}, "Last log lines of the app and its recent crashes"),
}


def profiles(config: Config) -> dict[str, Command]:
    if not config.android_serial:
        return {}
    return {name: Command(name, [name, *(f"{p}={{{p}}}" for p in params)], 1200, params=params, description=text,
                          device="action") for name, (params, text) in _ACTIONS.items()}


class DeviceError(Exception):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


class Device:
    def __init__(self, config: Config, worktree: Path, evidence: Path, label: str,
                 should_stop: Callable[[], bool] = lambda: False):
        self.config, self.worktree, self.evidence, self.label = config, worktree, evidence, label
        self.should_stop = should_stop
        self.package = config.android_package
        self.files: list[Path] = []
        self.sdk = Path(config.android_sdk).expanduser() if config.android_sdk else None
        self.adb_bin = str(self.sdk / "platform-tools" / "adb") if self.sdk else "adb"

    def run(self, command: Command) -> tuple[int, str]:
        values = dict(part.split("=", 1) for part in command.argv[1:])
        try:
            if self._adb("get-state", check=False).strip() != "device":
                raise DeviceError(f"{self.config.android_serial} is not running", UNAVAILABLE)
            return 0, getattr(self, "_" + command.argv[0].replace("-", "_"))(**values)
        except DeviceError as exc:
            return exc.code, str(exc)
        except subprocess.TimeoutExpired as exc:
            return 124, f"adb did not answer within {exc.timeout:.0f} s"
        except OSError as exc:
            return UNAVAILABLE, f"adb cannot be started: {exc}"

    # --- adb --------------------------------------------------------------------------------

    def _raw(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR")}
        return subprocess.run([self.adb_bin, "-s", self.config.android_serial, *args], capture_output=True,
                              timeout=timeout, env=env, stdin=subprocess.DEVNULL)

    def _adb(self, *args: str, timeout: float = 60, check: bool = True) -> str:
        done = self._raw(*args, timeout=timeout)
        text = (done.stdout + done.stderr).decode("utf-8", "replace")
        if check and done.returncode:
            raise DeviceError(f"adb {args[0]} failed: {text.strip()[-1500:]}")
        return text

    def _shell(self, *args: str, **kw) -> str:
        return self._adb("shell", *args, **kw)

    def _pause(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if self.should_stop():
                raise DeviceError("stop requested")
            time.sleep(min(0.5, left))

    def _pid(self) -> str:
        return self._shell("pidof", self.package, check=False).strip().split(" ")[0]

    def _in_front(self) -> str:
        text = self._shell("dumpsys", "window")
        found = re.search(r"mFocusedApp=.*? ([\w.]+)/", text) or re.search(r"mCurrentFocus=.*? ([\w.]+)/", text)
        return found[1] if found else ""

    def _require_front(self) -> None:
        front = self._in_front()
        if front not in (self.package, *_FRONT):
            raise DeviceError(f"{front or 'another window'} is in front, not {self.package}; use device-launch first")

    # --- actions ------------------------------------------------------------------------------

    def _device_status(self) -> str:
        info = self._shell("dumpsys", "package", self.package)
        version = re.search(r"versionName=(\S+)", info)
        updated = re.search(r"lastUpdateTime=(.+)", info)
        return "\n".join([
            f"emulator: {self.config.android_serial}, {self._shell('wm', 'size').strip()}",
            f"app: {self.package} " + (f"{version[1]}, updated {updated[1].strip()}" if version and updated
                                       else "is not installed"),
            f"process: {self._pid() or 'not running'}", f"in front: {self._in_front()}",
            f"port forwards: {self._adb('reverse', '--list').strip() or 'none'}"])

    def _check_apk(self, path: Path) -> None:
        tools = sorted((self.sdk / "build-tools").glob("*/aapt2")) if self.sdk else []
        if not tools:
            raise DeviceError("aapt2 not found: the APK's package name cannot be checked", UNAVAILABLE)
        done = subprocess.run([str(tools[-1]), "dump", "packagename", str(path)], capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL)
        if done.returncode or done.stdout.strip() != self.package:
            raise DeviceError(f"refused: the APK is {done.stdout.strip() or 'unreadable'}, not {self.package}")

    def _device_install(self, apk: str) -> str:
        path = (self.worktree / apk).resolve()
        if not path.is_file() or not path.is_relative_to(self.worktree.resolve()):
            raise DeviceError(f"no APK at {apk}; build it first")
        self._check_apk(path)
        installed = self._shell("pm", "path", self.package, check=False).strip().removeprefix("package:")
        if installed.startswith("/data/app/") and "\n" not in installed:
            with open(path, "rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            if self._shell("sha256sum", installed, check=False).startswith(digest):
                return f"this APK is already installed (sha256 {digest[:16]})"
        # Leave the 3D views before the system kills the app: that has crashed the emulator before.
        self._shell("input", "keyevent", "3")
        self._pause(2)
        out = self._adb("install", "-r", str(path), timeout=600)
        if "Success" not in out:
            raise DeviceError(f"install failed: {out.strip()[-1000:]}")
        return "installed"

    def _device_launch(self) -> str:
        for port in self.config.android_reverse_ports:
            self._adb("reverse", f"tcp:{port}", f"tcp:{port}")
        out = self._shell("am", "start", "-W", "-n", f"{self.package}/{self.config.android_activity}", timeout=120)
        if "Error" in out:
            raise DeviceError(out.strip()[-1000:])
        return out.strip()

    def _device_reload(self) -> str:
        self._require_front()
        self._shell("input", "keyevent", "46", "46")  # R R: reload in a React Native development build
        return "reload requested"

    def _device_permit(self, permission: str) -> str:
        self._shell("pm", "grant", self.package, f"android.permission.{permission}")
        return f"{permission} granted"

    def _device_screenshot(self, name: str) -> str:
        self._require_front()
        done = self._raw("exec-out", "screencap", "-p")
        if done.returncode or not done.stdout.startswith(b"\x89PNG"):
            raise DeviceError("no screenshot received")
        self.evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
        used = [int(p.name[:4]) for p in self.evidence.glob("[0-9][0-9][0-9][0-9]-*.png")]
        safe = re.sub(r"[^A-Za-z0-9_-]+", "-", f"{self.label}-{name}").strip("-")[:80]
        path = self.evidence / f"{max(used, default=0) + 1:04d}-{safe}.png"
        path.write_bytes(done.stdout)
        path.chmod(0o600)
        self.files.append(path)
        return f"screenshot: {path}"

    def _device_ui(self) -> str:
        self._require_front()
        self._shell("uiautomator", "dump", "/data/local/tmp/orchestrator-ui.xml")
        raw = self._shell("cat", "/data/local/tmp/orchestrator-ui.xml")
        try:
            nodes = list(ET.fromstring(raw[raw.index("<"):]).iter("node"))
        except (ValueError, ET.ParseError) as exc:
            raise DeviceError(f"the UI could not be read: {exc}") from exc
        lines = []
        for node in nodes:
            text = " / ".join(dict.fromkeys(t for t in (node.get("text"), node.get("content-desc")) if t))
            box = [int(n) for n in re.findall(r"\d+", node.get("bounds", ""))]
            if len(box) == 4 and (text or node.get("clickable") == "true"):
                lines.append(f"({(box[0] + box[2]) // 2},{(box[1] + box[3]) // 2}) "
                             f"{'[control] ' if node.get('clickable') == 'true' else ''}{text[:200]}")
        return "\n".join(lines[:150]) or "no visible texts or controls"

    def _device_tap(self, x: str, y: str) -> str:
        self._require_front()
        self._shell("input", "tap", x, y)
        return f"tapped {x},{y}"

    def _device_swipe(self, x1: str, y1: str, x2: str, y2: str, ms: str) -> str:
        self._require_front()
        self._shell("input", "swipe", x1, y1, x2, y2, str(min(int(ms), 10_000)))
        return "swiped"

    def _device_text(self, text: str) -> str:
        self._require_front()
        self._shell("input", "text", text.replace(" ", "%s"))
        return "typed"

    def _device_key(self, key: str) -> str:
        self._require_front()
        self._shell("input", "keyevent", _KEYS[key])
        return f"pressed {key}"

    def _device_wait(self, seconds: str) -> str:
        self._pause(min(int(seconds), 60))
        return "waited"

    def _fix(self, lat: float, lon: float) -> None:
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise DeviceError(f"no position on earth: {lat},{lon}")
        out = self._adb("emu", "geo", "fix", f"{lon:.7f}", f"{lat:.7f}")
        if "OK" not in out:
            raise DeviceError(f"the emulator refused the position: {out.strip()[:300]}")

    def _device_location(self, lat: str, lon: str) -> str:
        self._fix(float(lat), float(lon))
        return f"position {lat},{lon}"

    def _device_route(self, track: str, speed: str) -> str:
        pace = float(speed)
        if not 0.1 <= pace <= 15:
            raise DeviceError("speed must be between 0.1 and 15 m/s")
        points = fixes([tuple(map(float, p.split(","))) for p in track.split(";")], pace)
        if len(points) > 900:
            raise DeviceError(f"the route takes {len(points)} s; at most 900 s")
        for lat, lon in points:
            begin = time.monotonic()
            self._fix(lat, lon)
            self._pause(max(0.0, 1 - (time.monotonic() - begin)))
        return f"{len(points)} GPS fixes sent"

    def _device_logcat(self, lines: str) -> str:
        count, pid = str(min(max(int(lines), 1), 2000)), self._pid()
        log = self._adb("logcat", "-d", "-v", "time", "-t", count, f"--pid={pid}") if pid else "the app is not running"
        crashes = self._crashes("")
        return log[-12_000:] + (f"\n--- crashes ---\n{crashes[-6000:]}" if crashes else "")

    def _crashes(self, since: str) -> str:
        args = ["-T", since] if since else ["-t", "400"]
        text = self._adb("logcat", "-d", "-b", "crash", "-v", "time", *args, check=False)
        return text if self.package in text else ""

    # --- built-in verification ---------------------------------------------------------------------

    def _android_smoke(self, apk: str = "", wait: str = "20") -> str:
        """Install the built APK, start it and show that it stays alive. Prints TotalTime for a metric gate."""
        if apk and not (self.worktree / apk).exists():
            out = [f"no APK at {apk}: this run used the native shell that was already installed, not one built from this "
                   "commit"]
        else:
            out = [self._device_install(apk)] if apk else []
        since = self._shell("date", "+%m-%d_%H:%M:%S.000").strip().replace("_", " ")
        out.append(self._device_launch())
        self._pause(min(int(wait), 120))
        shot = self._device_screenshot("smoke") if self._in_front() == self.package else ""
        crashes, pid = self._crashes(since), self._pid()
        errors = self._adb("logcat", "-d", "-v", "time", "-T", since, "ReactNativeJS:E", "ReactNative:E",
                           "AndroidRuntime:E", "*:S", check=False)
        fatal = re.search(r"Unable to load script|JavascriptException|FATAL EXCEPTION", errors)
        out += [shot, f"errors in the log:\n{errors.strip()[-3000:]}"]
        if crashes or fatal or not pid or not shot:
            raise DeviceError("\n".join([
                "The app did not survive the smoke test: " + ("crash" if crashes else "fatal error" if fatal else
                                                              "not running" if not pid else "not in front"),
                *out, crashes[-4000:]]))
        return "\n".join(out)


def fixes(track: list[tuple[float, ...]], speed: float) -> list[tuple[float, float]]:
    """One position per second along the track."""
    out = [track[0]]
    for (lat1, lon1), (lat2, lon2) in zip(track, track[1:]):
        north = (lat2 - lat1) * 111_195
        east = (lon2 - lon1) * 111_195 * math.cos(math.radians((lat1 + lat2) / 2))
        steps = max(1, math.ceil(math.hypot(north, east) / speed))
        out += [(lat1 + (lat2 - lat1) * n / steps, lon1 + (lon2 - lon1) * n / steps) for n in range(1, steps + 1)]
    return out

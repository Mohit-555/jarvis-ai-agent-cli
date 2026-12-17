#!/usr/bin/env python3
"""
tools/system/wayland_capture.py — GNOME Wayland Window Lookup & Portal Capture Helper

Designed to be runnable either via `/usr/bin/python3` (which has PyGObject/Atspi & python3-dbus)
from inside a virtualenv, or imported directly when system site-packages are present.
"""

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional, Tuple


TOKENS_FILE = Path.home() / ".jarvis" / "screencast_tokens.json"

WINDOW_ALIASES: Dict[str, List[str]] = {
    "vscode": ["visual studio code", "code"],
    "vs code": ["visual studio code", "code"],
    "code": ["visual studio code", "code"],
    "brave": ["brave browser", "brave"],
    "browser": ["brave browser", "google chrome", "chromium", "firefox"],
    "chrome": ["google chrome", "chrome"],
    "terminal": ["gnome-terminal", "gnome-terminal-server", "terminal", "kitty", "alacritty"],
    "jarvis": ["jarvis", "gnome-terminal-server"],
}


def expand_window_terms(query: str) -> List[str]:
    q = (query or "").strip().lower()
    if not q:
        return []
    terms = [q]
    for alias, targets in WINDOW_ALIASES.items():
        if alias in q or q in alias:
            for t in targets:
                if t not in terms:
                    terms.append(t)
    return terms


def find_window_atspi(query: str) -> Optional[dict]:
    """Locate a window matching `query` via AT-SPI and return app, title, and screen bbox."""
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    terms = expand_window_terms(query)
    if not terms:
        return None

    desktop = Atspi.get_desktop(0)
    best = None
    for i in range(desktop.get_child_count()):
        try:
            app = desktop.get_child_at_index(i)
            app_name = (app.get_name() or "").strip()
        except Exception:
            continue

        for j in range(app.get_child_count()):
            try:
                win = app.get_child_at_index(j)
                win_title = (win.get_name() or "").strip()
                if not win_title and not app_name:
                    continue
                haystack_app = app_name.lower()
                haystack_title = win_title.lower()
                matched = any(t in haystack_title or t in haystack_app for t in terms)
                if not matched:
                    continue

                bbox = None
                try:
                    comp = win.get_component_iface()
                    if comp:
                        rect = comp.get_extents(Atspi.CoordType.SCREEN)
                        if rect.width > 10 and rect.height > 10:
                            bbox = [int(rect.x), int(rect.y), int(rect.width), int(rect.height)]
                except Exception:
                    bbox = None

                cand = {
                    "app": app_name,
                    "title": win_title,
                    "bbox": bbox,
                }
                # Prefer candidates with a valid bounding box
                if bbox is not None:
                    return cand
                if best is None:
                    best = cand
            except Exception:
                continue
    return best


def _load_tokens() -> dict:
    try:
        if TOKENS_FILE.exists():
            return json.loads(TOKENS_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _save_token(key: str, token: str):
    if not key or not token:
        return
    try:
        TOKENS_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = _load_tokens()
        data[key] = token
        TOKENS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


def portal_screenshot(out_path: str, interactive: bool = False, timeout_sec: int = 15) -> bool:
    """Capture screen via org.freedesktop.portal.Screenshot."""
    import dbus
    import dbus.mainloop.glib
    from gi.repository import GLib

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    portal = bus.get_object("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop")
    iface = dbus.Interface(portal, "org.freedesktop.portal.Screenshot")

    loop = GLib.MainLoop()
    result_box = {"code": None, "uri": ""}
    token = f"jarvis_shot_{int(time.time() * 1000)}_{os.getpid()}"
    sender = bus.get_unique_name().replace(".", "_").lstrip(":")
    req_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"

    def on_response(code, results):
        result_box["code"] = int(code)
        result_box["uri"] = str(results.get("uri", ""))
        loop.quit()

    bus.add_signal_receiver(
        on_response,
        signal_name="Response",
        dbus_interface="org.freedesktop.portal.Request",
        path=req_path,
    )
    GLib.timeout_add(timeout_sec * 1000, loop.quit)
    iface.Screenshot("", {"handle_token": token, "interactive": dbus.Boolean(interactive)})
    loop.run()

    if result_box["code"] != 0 or not result_box["uri"]:
        return False

    parsed = urllib.parse.urlparse(result_box["uri"])
    src_path = urllib.parse.unquote(parsed.path)
    if not src_path or not os.path.exists(src_path):
        return False

    shutil.copyfile(src_path, out_path)
    try:
        if os.path.abspath(src_path) != os.path.abspath(out_path) and "/tmp" in src_path:
            os.remove(src_path)
    except Exception:
        pass
    return os.path.exists(out_path) and os.path.getsize(out_path) > 1024


def screencast_capture_window(out_path: str, token_key: str = "default", timeout_sec: int = 25) -> Tuple[bool, str]:
    """
    Capture a single window PNG via org.freedesktop.portal.ScreenCast + PipeWire + GStreamer.
    Saves a persistent restore_token (`persist_mode=2`) so subsequent captures run silently.
    """
    if not shutil.which("gst-launch-1.0"):
        return False, "gst-launch-1.0 not installed"

    import dbus
    import dbus.mainloop.glib
    from gi.repository import GLib

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    portal = bus.get_object("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop")
    iface = dbus.Interface(portal, "org.freedesktop.portal.ScreenCast")
    sender = bus.get_unique_name().replace(".", "_").lstrip(":")

    def _call_and_wait(fn, req_token: str, wait_sec: int = 15):
        loop = GLib.MainLoop()
        box = {"code": None, "res": {}}
        req_path = f"/org/freedesktop/portal/desktop/request/{sender}/{req_token}"

        def on_resp(code, res):
            box["code"] = int(code)
            box["res"] = dict(res)
            loop.quit()

        sig = bus.add_signal_receiver(
            on_resp,
            signal_name="Response",
            dbus_interface="org.freedesktop.portal.Request",
            path=req_path,
        )
        GLib.timeout_add(wait_sec * 1000, loop.quit)
        try:
            fn()
            loop.run()
        finally:
            try:
                sig.remove()
            except Exception:
                pass
        return box["code"], box["res"]

    ts = int(time.time() * 1000)
    sess_token = f"jarvis_sc_{ts}"
    code, res = _call_and_wait(
        lambda: iface.CreateSession({
            "handle_token": f"req1_{ts}",
            "session_handle_token": sess_token,
        }),
        f"req1_{ts}",
        wait_sec=8,
    )
    if code != 0 or "session_handle" not in res:
        return False, f"ScreenCast CreateSession failed (code={code})"
    session_handle = str(res["session_handle"])

    try:
        tokens = _load_tokens()
        saved_token = tokens.get(token_key)
        select_opts = {
            "handle_token": f"req2_{ts}",
            "types": dbus.UInt32(2),          # 2 = WINDOW only
            "multiple": dbus.Boolean(False),
            "persist_mode": dbus.UInt32(2),   # persistent restore_token
        }
        if saved_token:
            select_opts["restore_token"] = saved_token

        code, _ = _call_and_wait(
            lambda: iface.SelectSources(dbus.ObjectPath(session_handle), select_opts),
            f"req2_{ts}",
            wait_sec=8,
        )
        if code != 0:
            return False, f"ScreenCast SelectSources failed (code={code})"

        code, start_res = _call_and_wait(
            lambda: iface.Start(dbus.ObjectPath(session_handle), "", {"handle_token": f"req3_{ts}"}),
            f"req3_{ts}",
            wait_sec=timeout_sec,
        )
        if code != 0 or not start_res.get("streams"):
            return False, f"ScreenCast Start cancelled or failed (code={code})"

        new_token = start_res.get("restore_token")
        if new_token:
            _save_token(token_key, str(new_token))

        streams = start_res["streams"]
        node_id = int(streams[0][0])

        pw_fd_obj = iface.OpenPipeWireRemote(dbus.ObjectPath(session_handle), {})
        pw_fd = pw_fd_obj.take()
        try:
            gst_cmd = [
                "gst-launch-1.0", "-q",
                "pipewiresrc", f"fd={pw_fd}", f"path={node_id}", "num-buffers=1",
                "!", "videoconvert",
                "!", "pngenc",
                "!", "filesink", f"location={out_path}",
            ]
            proc = subprocess.run(
                gst_cmd,
                pass_fds=(pw_fd,),
                capture_output=True,
                text=True,
                timeout=12,
            )
            if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 1024:
                return True, out_path
            return False, f"GStreamer capture failed: {proc.stderr.strip()}"
        finally:
            try:
                os.close(pw_fd)
            except Exception:
                pass
    finally:
        try:
            sess_obj = bus.get_object("org.freedesktop.portal.Desktop", session_handle)
            dbus.Interface(sess_obj, "org.freedesktop.portal.Session").Close()
        except Exception:
            pass


def main():
    args = sys.argv[1:]
    if len(args) >= 2 and args[0] == "--find-window":
        info = find_window_atspi(" ".join(args[1:]))
        print(json.dumps(info or {}))
        sys.exit(0 if info else 1)

    if len(args) >= 2 and args[0] == "--portal-screenshot":
        ok = portal_screenshot(args[1], interactive=False)
        print(args[1] if ok else "")
        sys.exit(0 if ok else 1)

    if len(args) >= 2 and args[0] == "--screencast":
        out_path = args[1]
        key = args[3] if len(args) >= 4 and args[2] == "--key" else "default"
        ok, msg = screencast_capture_window(out_path, token_key=key)
        print(msg)
        sys.exit(0 if ok else 1)

    print("Usage: wayland_capture.py [--find-window QUERY | --portal-screenshot PATH | --screencast PATH --key KEY]")
    sys.exit(2)


if __name__ == "__main__":
    main()

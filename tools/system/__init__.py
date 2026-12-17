import os
import re
import subprocess
import shutil
from typing import Optional
try:
    import psutil
except ImportError:
    psutil = None

try:
    import pyautogui
    import pyperclip
    _HAS_GUI_TOOLS = True
except Exception:
    _HAS_GUI_TOOLS = False


from .media import MediaTool

class SystemTool:
    def run_command(self, cmd):
        try:
            result = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=30)
            output = result.stdout or result.stderr
            return output.strip() or f"Command completed (exit code: {result.returncode})"
        except subprocess.TimeoutExpired:
            return "Command timed out"
        except Exception as e:
            return f"Error: {e}"

    def get_system_info(self):
        if not psutil:
            return {"cpu_percent": 0.0, "memory": {}, "disk": {}, "processes": 0}
        info = {
            "cpu_percent": psutil.cpu_percent(interval=0.5),
            "memory": psutil.virtual_memory()._asdict(),
            "disk": psutil.disk_usage("/")._asdict(),
            "processes": len(psutil.pids()),
        }
        return info

    def open_app(self, app_name):
        # Maps user-friendly names to ordered lists of binary candidates to try
        APP_MAP = {
            # Browsers
            "browser":        ["brave-browser", "brave", "google-chrome", "chromium-browser", "chromium", "firefox", "xdg-open"],
            "brave":          ["brave-browser", "brave"],
            "brave browser":  ["brave-browser", "brave"],
            "chrome":         ["google-chrome", "google-chrome-stable", "chromium-browser", "chromium", "brave-browser"],
            "google chrome":  ["google-chrome", "google-chrome-stable", "chromium-browser", "chromium", "brave-browser"],
            "chromium":       ["chromium-browser", "chromium"],
            "firefox":        ["firefox"],
            "edge":           ["microsoft-edge", "microsoft-edge-stable"],
            # System apps
            "calculator":     ["gnome-calculator", "kcalc", "xcalc"],
            "calc":           ["gnome-calculator", "kcalc", "xcalc"],
            "clock":          ["gnome-clocks", "kclock"],
            "calendar":       ["gnome-calendar", "korganizer"],
            "terminal":       ["gnome-terminal", "konsole", "xterm", "xfce4-terminal"],
            "console":        ["gnome-terminal", "konsole", "xterm"],
            "settings":       ["gnome-control-center", "systemsettings5"],
            "files":          ["nautilus", "dolphin", "thunar", "nemo"],
            "file manager":   ["nautilus", "dolphin", "thunar", "nemo"],
            "nautilus":       ["nautilus"],
            # Text/code editors
            "text editor":    ["gedit", "kate", "mousepad", "xed"],
            "editor":         ["gedit", "kate", "mousepad", "xed"],
            "notepad":        ["gedit", "mousepad", "xed"],
            "code":           ["code", "code-insiders", "vscodium"],
            "vscode":         ["code", "code-insiders", "vscodium"],
            # Media
            "vlc":            ["vlc"],
            "music":          ["rhythmbox", "amarok", "audacious", "vlc"],
            "video":          ["vlc", "totem", "mpv"],
            "photos":         ["eog", "shotwell", "gwenview"],
            # Communication
            "telegram":       ["telegram-desktop", "telegram"],
            "discord":        ["discord"],
            "slack":          ["slack"],
            "zoom":           ["zoom"],
        }

        key = app_name.strip().lower()

        # Auto-detect URLs and open them in the browser
        if key.startswith("http://") or key.startswith("https://") or key.startswith("www."):
            return self.browse_url(app_name)

        candidates = APP_MAP.get(key, [app_name])

        # Try each candidate — use the first one found on PATH
        for binary in candidates:
            exe = binary.split()[0]
            if shutil.which(exe):
                try:
                    subprocess.Popen(binary, shell=True,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
                    return f"Opened {app_name} (using '{binary}')"
                except Exception as e:
                    return f"Found '{binary}' but failed to launch: {e}"

        # Nothing worked — give a helpful message
        tried = ', '.join(candidates)
        return (
            f"Could not open '{app_name}'. "
            f"Tried: {tried}. "
            f"Make sure the app is installed (e.g. 'sudo apt install brave-browser')."
        )

    def _get_session_env(self) -> dict:
        """Ensure GUI, DBus, and session variables are populated for desktop IPC."""
        env = dict(os.environ)
        uid = os.getuid()

        if not env.get("XDG_RUNTIME_DIR"):
            env["XDG_RUNTIME_DIR"] = f"/run/user/{uid}"

        if not env.get("DBUS_SESSION_BUS_ADDRESS"):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{uid}/bus"

        if not env.get("DISPLAY"):
            env["DISPLAY"] = ":0"

        if not env.get("WAYLAND_DISPLAY"):
            env["WAYLAND_DISPLAY"] = "wayland-0"

        if not env.get("XDG_CURRENT_DESKTOP"):
            env["XDG_CURRENT_DESKTOP"] = "GNOME"

        return env

    def _focus_browser_window(self):
        """Bring the active browser window to the foreground."""
        env = self._get_session_env()
        if shutil.which("wmctrl"):
            try:
                for target in ("Brave-browser", "brave", "Google-chrome", "chrome"):
                    res = subprocess.run(["wmctrl", "-xa", target], capture_output=True, timeout=2, env=env)
                    if res.returncode == 0:
                        return
                subprocess.run(["wmctrl", "-a", "Brave"], capture_output=True, timeout=2, env=env)
            except Exception:
                pass

    def browse_url(self, url: str, target_domain: Optional[str] = None) -> str:
        """Open any URL in the existing browser window/tab if possible, or best available browser."""
        url = url.strip()
        if not url.startswith("http://") and not url.startswith("https://"):
            url = "https://" + url

        # Strategy 1: CDP (Remote Debugging port 9222) to reuse existing window and tabs
        try:
            import socket
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.5)
            cdp_open = (sock.connect_ex(('127.0.0.1', 9222)) == 0)
            sock.close()
            if cdp_open:
                from playwright.sync_api import sync_playwright
                with sync_playwright() as p:
                    browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
                    if browser.contexts:
                        ctx = browser.contexts[0]
                        matched_page = None
                        if target_domain:
                            for pg in ctx.pages:
                                if target_domain.lower() in pg.url.lower():
                                    matched_page = pg
                                    break
                        if matched_page:
                            matched_page.bring_to_front()
                            matched_page.goto(url)
                            self._focus_browser_window()
                            return f"Navigated existing {target_domain} tab to: {url}"
                        else:
                            new_page = ctx.new_page()
                            new_page.goto(url)
                            self._focus_browser_window()
                            return f"Opened tab in current browser window: {url}"
        except Exception:
            pass

        # Strategy 2: gio open uses DBus portal, reliably reusing the existing browser window
        env = self._get_session_env()
        if shutil.which("gio"):
            try:
                subprocess.Popen(["gio", "open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
                self._focus_browser_window()
                return f"Opened in current browser session: {url}"
            except Exception:
                pass

        # Strategy 3: Direct browser binary with full session environment
        BROWSERS = ["brave-browser", "brave", "google-chrome", "google-chrome-stable",
                    "chromium-browser", "chromium", "firefox", "xdg-open"]
        for browser in BROWSERS:
            if shutil.which(browser):
                try:
                    subprocess.Popen([browser, url],
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL,
                                     env=env)
                    self._focus_browser_window()
                    return f"Opened in {browser}: {url}"
                except Exception as e:
                    return f"Found '{browser}' but failed to open URL: {e}"
        return "No browser found. Install brave: sudo apt install brave-browser"

    def search_in_browser(self, query: str) -> str:
        """Google-search for `query` and open result in browser."""
        import urllib.parse
        url = "https://www.google.com/search?q=" + urllib.parse.quote(query)
        return self.browse_url(url)

    def _get_youtube_watch_url(self, query: str) -> str:
        """Fetch the top video ID for `query` to get a direct autoplaying watch URL."""
        import urllib.request
        import urllib.parse
        encoded = urllib.parse.quote(query)
        search_url = f"https://www.youtube.com/results?search_query={encoded}"

        # Strategy 1: Direct YouTube search page scrape
        try:
            req = urllib.request.Request(
                search_url,
                headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
            )
            with urllib.request.urlopen(req, timeout=4) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
                ids = re.findall(r'"videoId":"([a-zA-Z0-9_-]{11})"', html)
                if not ids:
                    ids = re.findall(r'/watch\?v=([a-zA-Z0-9_-]{11})', html)
                if ids:
                    return f"https://www.youtube.com/watch?v={ids[0]}&autoplay=1"
        except Exception:
            pass

        # Strategy 2: DuckDuckGo HTML search for youtube.com watch links (bypasses bot walls)
        try:
            ddg_url = f"https://html.duckduckgo.com/html/?q={encoded}+site:youtube.com"
            req2 = urllib.request.Request(
                ddg_url,
                headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
            )
            with urllib.request.urlopen(req2, timeout=4) as resp2:
                html2 = resp2.read().decode("utf-8", errors="ignore")
                ids2 = re.findall(r'(?:youtube\.com/watch\?v=|youtu\.be/)([a-zA-Z0-9_-]{11})', html2)
                if ids2:
                    return f"https://www.youtube.com/watch?v={ids2[0]}&autoplay=1"
        except Exception:
            pass

        # Strategy 3: curl with desktop User-Agent if urllib failed
        if shutil.which("curl"):
            try:
                cmd = ["curl", "-sL", "-A", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36", search_url]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                if res.returncode == 0 and res.stdout:
                    ids3 = re.findall(r'"videoId":"([a-zA-Z0-9_-]{11})"', res.stdout)
                    if not ids3:
                        ids3 = re.findall(r'/watch\?v=([a-zA-Z0-9_-]{11})', res.stdout)
                    if ids3:
                        return f"https://www.youtube.com/watch?v={ids3[0]}&autoplay=1"
            except Exception:
                pass

        return search_url

    def play_youtube(self, query: str) -> str:
        """Search and play a song/video directly on YouTube in the current browser window."""
        # 1. Pause any currently playing media so both songs never play at the same time
        try:
            self.media_control("pause")
        except Exception:
            pass

        clean_q = query.strip()
        for prefix in ("play ", "song ", "gana ", "chalao "):
            if clean_q.lower().startswith(prefix):
                clean_q = clean_q[len(prefix):].strip()
        for suffix in (" chalao", " play", " chala do", " laga do", " song", " gana"):
            if clean_q.lower().endswith(suffix):
                clean_q = clean_q[:-len(suffix)].strip()
        if not clean_q:
            clean_q = query.strip()

        url = self._get_youtube_watch_url(clean_q)
        return self.browse_url(url, target_domain="youtube.com")

    def _system_python(self) -> Optional[str]:
        """Return system python3 that has PyGObject (Atspi) and dbus bindings."""
        for candidate in ("/usr/bin/python3", shutil.which("python3")):
            if candidate and os.path.exists(candidate):
                return candidate
        return None

    def _is_valid_png(self, img_path: str) -> bool:
        """Check file exists, is non-trivial, and isn't a pure-black XWayland blank frame."""
        if not img_path or not os.path.exists(img_path):
            return False
        if os.path.getsize(img_path) < 4096:
            return False
        try:
            from PIL import Image
            with Image.open(img_path) as im:
                extrema = im.convert("RGB").getextrema()
                # Solid black (0, 0) on every channel indicates XWayland-only capture on Wayland
                if all(lo == 0 and hi == 0 for lo, hi in extrema):
                    return False
        except Exception:
            pass
        return True

    def _normalize_window_key(self, window: str) -> str:
        w = (window or "").strip().lower()
        if any(k in w for k in ("vscode", "vs code", "visual studio code")):
            return "vscode"
        if "brave" in w:
            return "brave"
        if "chrome" in w:
            return "chrome"
        if "terminal" in w or "jarvis" in w:
            return "terminal"
        return re.sub(r"[^a-z0-9]+", "_", w).strip("_") or "window"

    def _find_x11_window(self, query: str) -> Optional[dict]:
        """Find matching X11/XWayland window ID and bbox via wmctrl -lG."""
        if not shutil.which("wmctrl"):
            return None
        env = self._get_session_env()
        q = query.strip().lower()
        terms = [q]
        if "vscode" in q or "vs code" in q:
            terms.extend(["visual studio code", "code"])
        try:
            res = subprocess.run(["wmctrl", "-lG"], capture_output=True, text=True, timeout=3, env=env)
            if res.returncode == 0:
                for line in res.stdout.strip().split("\n"):
                    parts = line.split(None, 7)
                    if len(parts) >= 8:
                        wid, _desk, x, y, w, h, _host, title = parts
                        t_low = title.lower()
                        if any(t in t_low for t in terms):
                            return {"id": wid, "title": title, "bbox": [int(x), int(y), int(w), int(h)]}
        except Exception:
            pass
        return None

    def _capture_fullscreen(self, img_path: str, env: dict) -> bool:
        """Capture full screen using Wayland-safe or X11 tools."""
        # Strategy 1: GNOME Shell DBus (works on GNOME < 41 or unlocked sessions)
        if shutil.which("gdbus"):
            try:
                cmd = [
                    "gdbus", "call", "--session",
                    "--dest", "org.gnome.Shell.Screenshot",
                    "--object-path", "/org/gnome/Shell/Screenshot",
                    "--method", "org.gnome.Shell.Screenshot.Screenshot",
                    "true", "false", img_path
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=8, env=env)
                if res.returncode == 0 and self._is_valid_png(img_path):
                    return True
            except Exception:
                pass

        # Strategy 2: xdg-desktop-portal Screenshot (GNOME 42+ Wayland standard)
        helper = os.path.join(os.path.dirname(__file__), "wayland_capture.py")
        sys_py = self._system_python()
        if sys_py and os.path.exists(helper):
            try:
                res = subprocess.run(
                    [sys_py, helper, "--portal-screenshot", img_path],
                    capture_output=True, text=True, timeout=18, env=env
                )
                if res.returncode == 0 and self._is_valid_png(img_path):
                    return True
            except Exception:
                pass

        # Strategy 3: gnome-screenshot
        if shutil.which("gnome-screenshot"):
            try:
                res = subprocess.run(["gnome-screenshot", "-f", img_path], capture_output=True, text=True, timeout=6, env=env)
                if res.returncode == 0 and self._is_valid_png(img_path):
                    return True
            except Exception:
                pass

        # Strategy 4: scrot (X11; reject blank Wayland frame)
        if shutil.which("scrot"):
            try:
                res = subprocess.run(["scrot", "-z", img_path], capture_output=True, text=True, timeout=5, env=env)
                if res.returncode == 0 and self._is_valid_png(img_path):
                    return True
            except Exception:
                pass

        # Strategy 5: ImageMagick import
        if shutil.which("import"):
            try:
                res = subprocess.run(["import", "-window", "root", img_path], capture_output=True, text=True, timeout=8, env=env)
                if res.returncode == 0 and self._is_valid_png(img_path):
                    return True
            except Exception:
                pass

        # Strategy 6: PyAutoGUI fallback
        if _HAS_GUI_TOOLS:
            try:
                img = pyautogui.screenshot()
                img.save(img_path)
                if self._is_valid_png(img_path):
                    return True
            except Exception:
                pass

        return False

    def screenshot(self, window: Optional[str] = None) -> str:
        """
        Capture a screenshot of the entire screen or a specific target window (e.g. 'VS Code').
        Returns the saved PNG file path on success, or raises RuntimeError on failure.
        """
        import json
        import time

        ts = time.strftime("%Y%m%d_%H%M%S")
        img_path = f"/tmp/jarvis_screenshot_{ts}.png"
        env = self._get_session_env()
        target = (window or "").strip()

        if not target:
            if self._capture_fullscreen(img_path, env):
                return img_path
            raise RuntimeError(
                "Screenshot failed: no working desktop screenshot backend succeeded "
                "(Wayland GNOME Portal permission may be required)."
            )

        # Target-window capture flow
        # 1. X11/XWayland window direct capture (works even if covered)
        x11_win = self._find_x11_window(target)
        if x11_win and shutil.which("import"):
            try:
                res = subprocess.run(["import", "-window", x11_win["id"], img_path], capture_output=True, text=True, timeout=8, env=env)
                if res.returncode == 0 and self._is_valid_png(img_path):
                    return img_path
            except Exception:
                pass

        helper = os.path.join(os.path.dirname(__file__), "wayland_capture.py")
        sys_py = self._system_python()

        # 2. Wayland ScreenCast single-window capture (captures target window cleanly even when covered)
        if sys_py and os.path.exists(helper):
            win_key = self._normalize_window_key(target)
            try:
                res = subprocess.run(
                    [sys_py, helper, "--screencast", img_path, "--key", win_key],
                    capture_output=True, text=True, timeout=30, env=env
                )
                if res.returncode == 0 and self._is_valid_png(img_path):
                    return img_path
            except Exception:
                pass

        # 3. Fallback: Focus window if possible, capture full screen, and crop to target bbox
        bbox = x11_win["bbox"] if x11_win else None
        if x11_win and shutil.which("wmctrl"):
            try:
                subprocess.run(["wmctrl", "-ia", x11_win["id"]], timeout=2, env=env)
                time.sleep(0.35)
            except Exception:
                pass

        if bbox is None and sys_py and os.path.exists(helper):
            try:
                res = subprocess.run(
                    [sys_py, helper, "--find-window", target],
                    capture_output=True, text=True, timeout=6, env=env
                )
                if res.returncode == 0 and res.stdout.strip():
                    info = json.loads(res.stdout.strip())
                    bbox = info.get("bbox")
            except Exception:
                pass

        if self._capture_fullscreen(img_path, env):
            if bbox and len(bbox) == 4:
                try:
                    from PIL import Image
                    x, y, w, h = [int(v) for v in bbox]
                    with Image.open(img_path) as im:
                        iw, ih = im.size
                        left = max(0, x)
                        top = max(0, y)
                        right = min(iw, x + w)
                        bottom = min(ih, y + h)
                        if right - left > 40 and bottom - top > 40:
                            im.crop((left, top, right, bottom)).save(img_path)
                except Exception:
                    pass
            return img_path

        raise RuntimeError(
            f"Could not capture screenshot of window '{target}'. "
            "On GNOME Wayland, approve the ScreenCast or Screenshot portal prompt once when asked."
        )

    def type_text(self, text):
        if not _HAS_GUI_TOOLS:
            return "Type not available (no display)"
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        return f"Pasted: {text[:50]}..."

    def get_clipboard(self):
        if not _HAS_GUI_TOOLS:
            return "Clipboard not available (no display)"
        return pyperclip.paste()

    def list_browser_tabs(self):
        import threading
        result = []
        def _run():
            try:
                from playwright.sync_api import sync_playwright
                import socket
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                if sock.connect_ex(('127.0.0.1', 9222)) != 0:
                    sock.close()
                    result.append("Brave is not running with remote debugging enabled.")
                    return
                sock.close()
                with sync_playwright() as p:
                    browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
                    context = browser.contexts[0]
                    lines = []
                    for i, pg in enumerate(context.pages, 1):
                        title = pg.title() or "(no title)"
                        url = pg.url
                        lines.append(f"  {i}. {title}")
                        if len(url) < 100:
                            lines.append(f"     {url}")
                    result.append("\n".join(lines) if lines else "No tabs found.")
            except ImportError:
                result.append("Playwright not available.")
            except Exception as e:
                result.append(f"Error listing tabs: {e}")
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout=15)
        return result[0] if result else "Timed out listing tabs."

    def list_processes(self, filter_str=None):
        processes = []
        for proc in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"]):
            try:
                name = proc.info["name"] or ""
                if filter_str and filter_str.lower() not in name.lower():
                    continue
                processes.append(proc.info)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return sorted(processes, key=lambda p: p["cpu_percent"] or 0, reverse=True)[:20]

    def get_current_media(self, player=None):
        return MediaTool().get_current_media(player)

    def media_control(self, action="play_pause"):
        return MediaTool().media_control(action)

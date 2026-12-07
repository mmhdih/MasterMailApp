"""Drive Chrome or Edge directly over the DevTools protocol — no chromedriver needed.

Selenium needs a chromedriver that matches the installed browser; Selenium
Manager downloads it from Google's servers and runs a helper exe from the temp
folder. Both fail on many office PCs (blocked downloads, antivirus, missing
Chrome). Every Chromium browser already ships the DevTools protocol, so we start
the browser ourselves with a debugging port on 127.0.0.1 and talk to it over a
local WebSocket. Nothing is downloaded and nothing extra is executed.

The class exposes the small part of Selenium's WebDriver API the crawler uses
(get, current_url, find_elements, quit) and raises Selenium's exception types,
so the crawler works with either engine.
"""
from __future__ import annotations

import itertools
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from selenium.common.exceptions import (InvalidSessionIdException, TimeoutException,
                                        WebDriverException)

BROWSER_AUTO, BROWSER_CHROME, BROWSER_EDGE = "auto", "chrome", "edge"


class BrowserNotFound(WebDriverException):
    pass


class ProfileInUse(WebDriverException):
    pass


def _windows_candidates(kind: str) -> list[str]:
    roots = [os.environ.get(k, "") for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA", "PROGRAMW6432")]
    rel = {
        BROWSER_CHROME: [r"Google\Chrome\Application\chrome.exe", r"Google\Chrome Beta\Application\chrome.exe"],
        BROWSER_EDGE: [r"Microsoft\Edge\Application\msedge.exe"],
    }[kind]
    found = [os.path.join(root, r) for root in roots if root for r in rel]
    try:  # App Paths registry entry written by both installers
        import winreg

        exe = "chrome.exe" if kind == BROWSER_CHROME else "msedge.exe"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as key:
                    found.insert(0, winreg.QueryValue(key, None))
            except OSError:
                pass
    except ImportError:
        pass
    return found


def _posix_candidates(kind: str) -> list[str]:
    if kind == BROWSER_CHROME:
        names = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"]
        mac = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
               "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    else:
        names = ["microsoft-edge", "microsoft-edge-stable", "msedge"]
        mac = ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    return [shutil.which(n) or "" for n in names] + mac


def find_browser(preferred: str = BROWSER_AUTO, custom_path: str = "") -> tuple[str, str]:
    """Return (path, kind). Chrome first, Edge as fallback (Edge ships with Windows 10/11)."""
    if custom_path:
        if os.path.isfile(custom_path):
            kind = BROWSER_EDGE if "edge" in os.path.basename(custom_path).lower() else BROWSER_CHROME
            return custom_path, kind
        raise BrowserNotFound(f"browser not found at custom path: {custom_path}")
    order = {BROWSER_CHROME: [BROWSER_CHROME], BROWSER_EDGE: [BROWSER_EDGE]}.get(preferred, [BROWSER_CHROME, BROWSER_EDGE])
    for kind in order:
        candidates = _windows_candidates(kind) if sys.platform == "win32" else _posix_candidates(kind)
        for path in candidates:
            if path and os.path.isfile(path):
                return path, kind
    raise BrowserNotFound("no chrome or edge binary found")


def _allow_foreground() -> None:
    """Let the browser we are about to start take the foreground (Windows blocks that by default)."""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
        except Exception:  # noqa: BLE001
            pass


def _win32_raise(pid: int) -> bool:
    """Restore and focus the visible top-level windows that belong to the browser process."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def callback(hwnd, _lparam):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and (user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd)):
                if user32.GetWindowTextLengthW(hwnd) > 0:
                    found.append(hwnd)
            return True

        user32.EnumWindows(callback, 0)
        for hwnd in found:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            fg = user32.GetForegroundWindow()
            fg_thread = user32.GetWindowThreadProcessId(fg, None)
            me = kernel32.GetCurrentThreadId()
            if fg_thread and fg_thread != me:
                user32.AttachThreadInput(me, fg_thread, True)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            if fg_thread and fg_thread != me:
                user32.AttachThreadInput(me, fg_thread, False)
        return bool(found)
    except Exception:  # noqa: BLE001
        return False


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    # The debugging port is on 127.0.0.1; a system or corporate proxy must never see it.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _Element:
    """Snapshot of one DOM element (we only ever read values)."""

    def __init__(self, data: dict):
        self._data = data

    @property
    def text(self) -> str:
        return self._data.get("text") or ""

    def get_attribute(self, name: str) -> str:
        if name == "value":
            return self._data.get("value") or ""
        if name == "textContent":
            return self._data.get("textContent") or ""
        return (self._data.get("attrs") or {}).get(name) or ""


_READ_JS = """
(sel) => {
  let nodes;
  try { nodes = document.querySelectorAll(sel); } catch (e) { return []; }
  return Array.from(nodes).map((e) => {
    const attrs = {};
    for (const a of e.attributes || []) attrs[a.name] = a.value;
    return { value: (e.value !== undefined && e.value !== null) ? String(e.value) : (e.getAttribute('value') || ''),
             text: e.innerText || '', textContent: e.textContent || '', attrs };
  });
}
"""


class CdpDriver:
    """A real browser window controlled over the DevTools protocol."""

    def __init__(self, *, binary: str = "", browser: str = BROWSER_AUTO, profile_dir: str = "",
                 headless: bool = False, page_timeout: int = 30, start_timeout: int = 30,
                 extra_args: list[str] | None = None):
        import websocket  # websocket-client

        self._websocket = websocket
        self.binary, self.kind = find_browser(browser, binary)
        self.page_timeout = page_timeout
        self._ids = itertools.count(1)
        self._proc: subprocess.Popen | None = None
        self._ws = None
        profile = Path(profile_dir) if profile_dir else Path.home() / ".mastermail-browser"
        if self.kind == BROWSER_EDGE:
            profile = profile.with_name(profile.name + "-edge")  # Chrome and Edge must not share a profile
        profile.mkdir(parents=True, exist_ok=True)
        self.profile = profile

        self.headless = headless
        self._args = [self.binary, f"--user-data-dir={profile}", "--remote-debugging-port=0",
                "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
                "--disable-default-apps", "--window-size=1280,900", "--lang=fa", *(extra_args or [])]
        if headless:
            self._args.append("--headless=new")
        if sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() == 0:
            self._args.append("--no-sandbox")  # Chromium refuses to run as root otherwise (Linux CI)
        self._args.append("about:blank")

        # A browser we closed a moment ago may still be releasing the profile: retry briefly.
        deadline = time.monotonic() + 8
        while True:
            try:
                port = self._launch(start_timeout)
                break
            except ProfileInUse:
                if time.monotonic() > deadline:
                    raise
                time.sleep(1.0)
        self._base = f"http://127.0.0.1:{port}"
        ws_url = self._page_target()
        try:
            self._ws = websocket.create_connection(ws_url, timeout=start_timeout, suppress_origin=True,
                                                   http_no_proxy=["127.0.0.1", "localhost"], enable_multithread=True)
        except Exception as exc:  # noqa: BLE001
            self.quit()
            raise WebDriverException(f"cannot connect to the browser's DevTools: {exc}") from exc
        self._call("Page.enable")

    # -- startup ----------------------------------------------------------
    def _launch(self, start_timeout: float) -> int:
        port_file = self.profile / "DevToolsActivePort"
        try:
            port_file.unlink()
        except OSError:
            pass
        _allow_foreground()
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if sys.platform == "win32" else 0
        try:
            self._proc = subprocess.Popen(self._args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          stdin=subprocess.DEVNULL, creationflags=flags)
        except OSError as exc:
            raise BrowserNotFound(f"cannot start browser {self.binary}: {exc}") from exc
        return self._wait_port(port_file, start_timeout)

    def _profile_locked(self) -> bool:
        for name in ("SingletonLock", "lockfile"):
            lock = self.profile / name
            if lock.exists() or lock.is_symlink():
                return True
        return False

    def _wait_port(self, port_file: Path, timeout: float) -> int:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                first = port_file.read_text(encoding="utf-8").splitlines()[0].strip()
                if first.isdigit() and int(first) > 0:
                    return int(first)
            except (OSError, IndexError):
                pass
            if self._proc and self._proc.poll() is not None:
                code = self._proc.returncode
                self._proc = None
                if self._profile_locked():
                    # The launcher handed over to a browser already running on this profile.
                    raise ProfileInUse("user data directory is already in use")
                raise WebDriverException(f"browser exited right after start (exit code {code})")
            time.sleep(0.15)
        self.quit()
        raise WebDriverException("browser did not open its DevTools port in time")

    def _http_json(self, path: str, method: str = "GET"):
        req = urllib.request.Request(self._base + path, method=method)
        with _no_proxy_opener().open(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _page_target(self) -> str:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                pages = [t for t in self._http_json("/json/list") if t.get("type") == "page"]
                if pages:
                    return pages[0]["webSocketDebuggerUrl"]
                return self._http_json("/json/new?about:blank", method="PUT")["webSocketDebuggerUrl"]
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        self.quit()
        raise WebDriverException("browser has no page to control")

    # -- protocol ---------------------------------------------------------
    def _call(self, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        if self._ws is None:
            raise InvalidSessionIdException("browser is closed")
        msg_id = next(self._ids)
        try:
            self._ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutException(f"{method} timed out")
                self._ws.settimeout(remaining)
                raw = self._ws.recv()
                data = json.loads(raw)
                if data.get("id") != msg_id:
                    continue  # an event or an older reply
                if "error" in data:
                    raise WebDriverException(f"{method}: {data['error'].get('message')}")
                return data.get("result", {})
        except (self._websocket.WebSocketConnectionClosedException, ConnectionError, OSError) as exc:
            self._ws = None
            raise InvalidSessionIdException("the browser window was closed") from exc
        except self._websocket.WebSocketTimeoutException as exc:
            raise TimeoutException(f"{method} timed out") from exc

    def _eval(self, expression: str, timeout: float = 15):
        result = self._call("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                 "awaitPromise": True}, timeout=timeout)
        if result.get("exceptionDetails"):
            return None
        return result.get("result", {}).get("value")

    # -- the WebDriver subset the crawler uses ---------------------------
    def set_page_load_timeout(self, seconds: int) -> None:
        self.page_timeout = seconds

    def get(self, url: str) -> None:
        self._eval("window.__mmOld = true")
        result = self._call("Page.navigate", {"url": url})
        if result.get("errorText"):
            raise WebDriverException(f"navigation failed: {result['errorText']}")
        deadline = time.monotonic() + self.page_timeout
        while time.monotonic() < deadline:
            state = self._eval("window.__mmOld === true ? 'old' : document.readyState", timeout=5)
            if state in ("interactive", "complete"):
                return
            time.sleep(0.15)
        raise TimeoutException("page load timed out")

    @property
    def current_url(self) -> str:
        return self._eval("location.href") or ""

    def find_elements(self, _by, selector: str) -> list[_Element]:
        found = self._eval(f"({_READ_JS})({json.dumps(selector)})")
        return [_Element(d) for d in found or []]

    def find_element(self, by, selector: str) -> _Element:
        found = self.find_elements(by, selector)
        if not found:
            from selenium.common.exceptions import NoSuchElementException
            raise NoSuchElementException(selector)
        return found[0]

    def show_window(self) -> dict:
        """Bring the browser window to the front, out of the taskbar or from behind other windows.

        Returns what was done, for logging and tests.
        """
        done = {"devtools": False, "os": False, "state": ""}
        if self.headless:
            return done
        try:
            win = self._call("Browser.getWindowForTarget", timeout=5)
            wid = win["windowId"]
            # minimise → normal forces Windows to activate the window instead of only flashing it
            self._call("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "minimized"}}, timeout=5)
            for _ in range(5):  # window managers apply state changes asynchronously
                self._call("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}}, timeout=5)
                time.sleep(0.25)
                done["state"] = self._call("Browser.getWindowBounds", {"windowId": wid}, timeout=5)["bounds"].get("windowState", "")
                if done["state"] != "minimized":
                    break
            done["devtools"] = True
        except Exception:  # noqa: BLE001
            pass
        try:
            self._call("Page.bringToFront", timeout=5)
        except Exception:  # noqa: BLE001
            pass
        if self._proc is not None:
            done["os"] = _win32_raise(self._proc.pid)
        return done

    def quit(self) -> None:
        # Browser.close lets the browser flush cookies, so the panel login is kept for next time.
        if self._ws is not None:
            try:
                self._call("Browser.close", timeout=5)
            except Exception:  # noqa: BLE001
                pass
            try:
                self._ws.close()
            except Exception:  # noqa: BLE001
                pass
            self._ws = None
        if self._proc is not None:
            try:
                self._proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            self._proc = None

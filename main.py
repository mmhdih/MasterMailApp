"""MasterMail entry point.

    python main.py              open the desktop app (native window)
    python main.py --browser    open the UI in the default browser instead
    python main.py --serve      only run the local server (prints its URL)
    python main.py --version
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import traceback
import webbrowser


def _parse() -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="MasterMail")
    p.add_argument("--browser", action="store_true", help="open in the default browser")
    p.add_argument("--serve", action="store_true", help="run the server only")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--token", default=None)
    p.add_argument("--version", "-V", action="store_true")
    p.add_argument("--self-check", action="store_true", help="verify the bundled app works, then exit")
    return p.parse_args()


def _app_mode_browser(url: str) -> subprocess.Popen | None:
    """Edge / Chrome in --app mode: a chrome-less window that looks native."""
    candidates = []
    if sys.platform == "win32":
        pf = [os.environ.get(k, "") for k in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")]
        for base in filter(None, pf):
            candidates += [os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                           os.path.join(base, "Google", "Chrome", "Application", "chrome.exe")]
    else:
        candidates += [shutil.which(n) or "" for n in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser")]
        candidates.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    for exe in candidates:
        if exe and os.path.isfile(exe):
            try:
                return subprocess.Popen([exe, f"--app={url}", "--window-size=1320,880"])
            except OSError:
                continue
    return None


def _check_show_window() -> str:
    """Open a visible browser, minimise it and bring it back like the login 'show window' button does."""
    import tempfile
    import time

    try:
        from mastermail.browser import CdpDriver

        d = CdpDriver(profile_dir=tempfile.mkdtemp(prefix="mm-show-"), headless=False)
        try:
            wid = d._call("Browser.getWindowForTarget")["windowId"]
            d._call("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "minimized"}})
            time.sleep(1.0)
            done = d.show_window()
            state = d._call("Browser.getWindowBounds", {"windowId": wid})["bounds"]["windowState"]
            return "ok" if done["devtools"] and state != "minimized" else f"FAIL {done} state={state}"
        finally:
            d.quit()
    except Exception as exc:  # noqa: BLE001
        return f"FAIL {type(exc).__name__}: {exc}"


def _check_browser(engine: str = "direct", browser: str = "auto") -> str:
    """Open headless Chrome through the app's own crawler and read an email from a local page."""
    import http.server
    import threading

    page = '<html><body><input name="email" value="ok@example.ir"><input name="business_name_fa" value="فروشگاه"></body></html>'

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            data = page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        from mastermail.crawler import CrawlConfig, Crawler
        from mastermail.jobs import JobManager

        cfg = CrawlConfig(base_url=f"http://127.0.0.1:{httpd.server_address[1]}/seller/{{id}}/",
                          headless=True, keep_profile=False, delay=0, element_timeout=5, retries=0,
                          engine=engine, browser=browser)
        holder: dict = {}
        job = JobManager().start("check", "browser", lambda j: Crawler(cfg, j).run(["1"]))
        import time

        while not job.finished_at:
            time.sleep(0.2)
        if job.error:
            return f"FAIL {job.error}"
        res = (job.result.results or [{}])[0]
        holder.update(res)
        return "ok" if holder.get("email") == "ok@example.ir" else f"FAIL got {holder}"
    except Exception as exc:  # noqa: BLE001
        return f"FAIL {exc}"
    finally:
        httpd.shutdown()


def _self_check() -> int:
    """Import every runtime dependency and exercise the app end to end without a window."""
    import importlib
    import json
    import tempfile
    import urllib.request

    results: dict[str, str] = {}
    for mod in ("webview", "keyring", "selenium.webdriver", "selenium.webdriver.chrome.webdriver",
                "selenium.webdriver.chrome.service", "selenium.webdriver.chrome.options",
                "selenium.webdriver.common.by", "docx", "anthropic", "openpyxl", "xlrd"):
        try:
            importlib.import_module(mod)
            results[mod] = "ok"
        except Exception as exc:  # noqa: BLE001
            results[mod] = f"FAIL {exc}"
    try:
        from selenium.webdriver.common.selenium_manager import SeleniumManager

        results["selenium-manager"] = "ok" if SeleniumManager()._get_binary().is_file() else "FAIL missing"
    except Exception as exc:  # noqa: BLE001
        results["selenium-manager"] = f"FAIL {exc}"
    if "websocket" not in results:
        try:
            importlib.import_module("websocket")
            results["websocket"] = "ok"
        except Exception as exc:  # noqa: BLE001
            results["websocket"] = f"FAIL {exc}"
    if os.environ.get("MASTERMAIL_CHECK_BROWSER"):
        results["crawl with Chrome (direct, no chromedriver)"] = _check_browser(engine="direct", browser="chrome")
        results["crawl with Edge (direct, no chromedriver)"] = _check_browser(engine="direct", browser="edge")
        results["crawl with Chrome (selenium)"] = _check_browser(engine="selenium", browser="chrome")
        results["show browser window for login"] = _check_show_window()
    try:
        from mastermail.paths import resource

        for rel in ("web/index.html", "web/js/app.js", "web/css/app.css", "web/fonts/Vazirmatn-Regular.ttf", "web/img/icon.svg"):
            results[rel] = "ok" if resource(*rel.split("/")).is_file() else "FAIL missing"
        os.environ.setdefault("MASTERMAIL_DATA", tempfile.mkdtemp(prefix="mm-check-"))
        os.environ.setdefault("MASTERMAIL_WORKSPACE", tempfile.mkdtemp(prefix="mm-ws-"))
        from mastermail.server import AppServer
        from mastermail.service import Service

        server = AppServer(Service(), token="check").start()
        base = f"http://127.0.0.1:{server.port}"
        req = urllib.request.Request(base + "/api/state", headers={"X-Token": "check"})
        state = json.loads(urllib.request.urlopen(req, timeout=10).read())
        results["api"] = "ok" if state["app"]["name"] == "MasterMail" else "FAIL bad state"
        page = urllib.request.urlopen(base + "/", timeout=10).read().decode("utf-8")
        results["ui"] = "ok" if 'dir="rtl"' in page else "FAIL ui not served"
        req = urllib.request.Request(base + "/api/campaigns", data=json.dumps({"name": "کمپین آزمایشی"}).encode(),
                                     method="POST", headers={"X-Token": "check", "Content-Type": "application/json"})
        results["database"] = "ok" if json.loads(urllib.request.urlopen(req, timeout=10).read())["name"] == "کمپین آزمایشی" else "FAIL"
        server.stop()
    except Exception as exc:  # noqa: BLE001
        results["app"] = f"FAIL {exc}"
    failed = {k: v for k, v in results.items() if v != "ok"}
    print(json.dumps(results, ensure_ascii=True, indent=1))
    print("SELF-CHECK " + ("FAILED" if failed else "PASSED"))
    return 1 if failed else 0


def main() -> int:
    args = _parse()
    from mastermail import APP_NAME, APP_NAME_FA, POWERED_BY, __version__

    if args.version:
        print(f"{APP_NAME} {__version__} — {POWERED_BY}")
        return 0

    if args.self_check:
        return _self_check()

    from mastermail.server import AppServer
    from mastermail.service import Service

    svc = Service()
    server = AppServer(svc, port=args.port, token=args.token).start()

    if args.serve:
        print(server.url, flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return 0

    if not args.browser:
        try:
            import webview  # type: ignore

            window = webview.create_window(
                f"{APP_NAME_FA} — {APP_NAME}", server.url, width=1320, height=880,
                min_size=(1080, 720), background_color="#F5F5F7", text_select=True,
            )

            def dialogs(kind: str, opts: dict):
                dialog = webview.FOLDER_DIALOG if kind == "folder" else webview.OPEN_DIALOG
                result = window.create_file_dialog(dialog)
                return result[0] if result else ""

            svc.native_dialogs = dialogs
            webview.start(gui="edgechromium" if sys.platform == "win32" else None, debug=False)
            return 0
        except Exception:  # noqa: BLE001 - fall back to an app-mode browser window
            traceback.print_exc()

    proc = _app_mode_browser(server.url)
    if proc is None:
        webbrowser.open(server.url)
        print(f"{APP_NAME} is running at {server.url}  (Ctrl+C to quit)")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return 0
    # Keep serving while the app window is open.
    opened = time.monotonic()
    while proc.poll() is None:
        time.sleep(1)
    # A browser that was already running takes the window over and the launcher
    # exits at once; then we cannot tell when the window closes, so keep serving.
    if time.monotonic() - opened < 8:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        try:
            import ctypes

            if sys.platform == "win32":
                ctypes.windll.user32.MessageBoxW(0, traceback.format_exc()[-1500:], "MasterMail", 0x10)
        except Exception:  # noqa: BLE001
            pass
        raise SystemExit(1)

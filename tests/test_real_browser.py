"""The crawler against a real Chrome/Chromium over DevTools (no chromedriver, no Selenium Manager).

Skipped when no Chrome, Chromium or Edge is installed.
"""
import os
import time

import pytest

from fakes import FakeSMTP, Panel
from mastermail.browser import BrowserNotFound, CdpDriver, find_browser
from test_campaign_flow import wait

try:
    BROWSER = find_browser()
except BrowserNotFound:
    BROWSER = None
pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome/Chromium/Edge installed")

# ---------------------------------------------------------------- visible window (login)
import shutil as _shutil
import subprocess as _subprocess
import sys as _sys


@pytest.fixture(scope="module")
def display():
    """A screen for a visible (non-headless) browser: the real one, or Xvfb on a headless Linux box."""
    if _sys.platform != "linux" or os.environ.get("DISPLAY"):
        yield os.environ.get("DISPLAY", "")
        return
    if not _shutil.which("Xvfb"):
        pytest.skip("no display and no Xvfb")
    proc = _subprocess.Popen(["Xvfb", ":97", "-screen", "0", "1400x1000x24", "-nolisten", "tcp"],
                             stdout=_subprocess.DEVNULL, stderr=_subprocess.DEVNULL)
    time.sleep(1.0)
    os.environ["DISPLAY"] = ":97"
    wm = None
    if _shutil.which("openbox"):      # a window manager, so minimise/restore really happen
        wm = _subprocess.Popen(["openbox"], stdout=_subprocess.DEVNULL, stderr=_subprocess.DEVNULL)
        time.sleep(1.0)
    try:
        yield ":97"
    finally:
        if wm:
            wm.terminate()
        os.environ.pop("DISPLAY", None)
        proc.terminate()


SELLERS = {"1001": ("ali@shop.ir", "فروشگاه علی"), "1002": (None, "فقط نام"), "1003": ("reza@shop.ir", "لوازم رضا")}


def test_driver_reads_pages_without_chromedriver(tmp_path):
    panel = Panel(SELLERS)
    d = CdpDriver(profile_dir=str(tmp_path / "profile"), headless=True, page_timeout=15)
    try:
        assert d.kind in ("chrome", "edge")
        d.get(panel.base_url.replace("{id}", "1001"))
        assert d.current_url.endswith("/marketplace/sellers/item/1001/")
        email = d.find_elements(None, 'input[name="email"]')
        assert [e.get_attribute("value") for e in email] == ["ali@shop.ir"]
        assert d.find_elements(None, 'input[name="business_name_fa"]')[0].get_attribute("value") == "فروشگاه علی"
        assert d.find_elements(None, "input[[[broken") == []          # bad selector is not a crash
        d.get(panel.base_url.replace("{id}", "9999"))                 # page without the form
        assert d.find_elements(None, 'input[name="email"]') == []
    finally:
        d.quit()
        panel.stop()
    assert d._proc is None


def test_full_campaign_crawl_with_real_browser_and_login(env, display):
    from mastermail.db import Database
    from mastermail.jobs import JobManager
    from mastermail.service import Service
    from mastermail.settings import Settings

    panel = Panel(SELLERS, require_login=True)
    smtp = FakeSMTP()
    settings = Settings()
    settings.update({"crawler": {"base_url": panel.base_url, "delay": 0, "element_timeout": 2, "retries": 0,
                                 "headless": True, "login_wait": 60}})
    svc = Service(settings, Database(), JobManager())          # no stub: the real default driver factory
    c = svc.create_campaign({})
    svc.set_source(c["id"], {"mode": "ids", "text": "1001 1002 1003"})
    job = svc.crawl_campaign(c["id"], {"mode": "smart"})
    j = wait(svc, job, timeout=60, until=("waiting", "done", "failed"))
    assert j.state == "waiting" and j.action["type"] == "login", (j.state, j.error, j.logs[-3:])
    assert "/login" in j.action["url"] or j.action["url"].startswith("http://127.0.0.1")
    panel.logged_in = True                                     # the user signs in inside the window
    svc.jobs.control(job["id"], "confirm-login")
    j = wait(svc, job, timeout=90)
    assert j.state == "done", (j.error, [l["text"] for l in j.logs[-5:]])
    assert (j.result["ok"], j.result["partial"]) == (2, 1)
    emails = {r["seller_id"]: r["email"] for r in svc.get_campaign(c["id"])["recipients"]}
    assert emails == {"1001": "ali@shop.ir", "1002": "", "1003": "reza@shop.ir"}
    assert any("Chrome" in l["text"] or "Edge" in l["text"] for l in j.logs if l["level"] == "ok")
    panel.stop()
    smtp.stop()


def test_closed_window_is_reopened(tmp_path):
    """If the user closes the browser mid-run the crawler restarts it and carries on."""
    from mastermail.crawler import CrawlConfig, Crawler
    from mastermail.jobs import JobManager

    panel = Panel(SELLERS)
    cfg = CrawlConfig(base_url=panel.base_url, headless=True, delay=0, element_timeout=2, retries=1,
                      profile_dir=str(tmp_path / "p"))
    seen, crawlers = [], []

    def on_result(res):
        seen.append(res)
        if len(seen) == 1:                      # close the browser right after the first seller
            crawlers[0].driver._proc.kill()
            time.sleep(0.5)

    def work(job):
        crawlers.append(Crawler(cfg, job, on_result=on_result))
        return crawlers[0].run(["1001", "1003"])

    job = JobManager().start("crawl", "t", work)
    while not job.finished_at:
        time.sleep(0.1)
    assert job.state == "done", job.error
    assert [r.email for r in seen] == ["ali@shop.ir", "reza@shop.ir"]
    assert any("دوباره" in l["text"] for l in job.logs)   # "browser restarted" was logged
    panel.stop()


def _minimise_and_wait(driver):
    wid, _ = _window_state(driver)
    driver._call("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "minimized"}})
    deadline = time.time() + 5
    while _window_state(driver)[1] != "minimized" and time.time() < deadline:
        time.sleep(0.1)
    return _window_state(driver)[1]


def _window_state(driver):
    wid = driver._call("Browser.getWindowForTarget")["windowId"]
    return wid, driver._call("Browser.getWindowBounds", {"windowId": wid})["bounds"]["windowState"]


def test_show_window_restores_a_minimised_window(tmp_path, display):
    d = CdpDriver(profile_dir=str(tmp_path / "p"), headless=False, page_timeout=15)
    try:
        assert _minimise_and_wait(d) == "minimized"
        done = d.show_window()
        assert done["devtools"] is True and done["state"] == "normal"
        assert _window_state(d)[1] == "normal"
    finally:
        d.quit()


def test_login_reopens_a_hidden_browser_as_a_window_and_show_button_works(tmp_path, display):
    from mastermail.crawler import CrawlConfig, Crawler
    from mastermail.jobs import JobManager

    panel = Panel(SELLERS, require_login=True)
    cfg = CrawlConfig(base_url=panel.base_url, headless=True, delay=0, element_timeout=2, retries=0,
                      login_wait=60, profile_dir=str(tmp_path / "p"))
    crawlers = []

    def work(job):
        crawlers.append(Crawler(cfg, job))
        return crawlers[0].run(["1001", "1003"])

    jm = JobManager()
    job = jm.start("crawl", "t", work)
    deadline = time.time() + 60
    while job.state != "waiting" and not job.finished_at and time.time() < deadline:
        time.sleep(0.1)
    assert job.state == "waiting", (job.state, job.error, [l["text"] for l in job.logs])
    driver = crawlers[0].driver
    assert driver.headless is False                        # reopened as a real window for the login
    assert job.action["browser"] in ("Google Chrome", "Microsoft Edge")
    assert job.action["shown"] is True
    assert any("حالت مخفی" in l["text"] for l in job.logs)

    # the user minimised it / lost it: the "show browser window" button brings it back
    assert _minimise_and_wait(driver) == "minimized"
    jm.control(job.id, "show-browser")
    deadline = time.time() + 10
    while _window_state(driver)[1] != "normal" and time.time() < deadline:
        time.sleep(0.2)
    assert _window_state(driver)[1] == "normal"

    panel.logged_in = True                                  # the user signs in in that window
    driver.get(panel.base_url.replace("{id}", "1001"))      # (what the user's browsing does)
    deadline = time.time() + 60
    while not job.finished_at and time.time() < deadline:
        time.sleep(0.2)
    assert job.state == "done", (job.error, [l["text"] for l in job.logs[-4:]])
    assert [r["email"] for r in job.result.results] == ["ali@shop.ir", "reza@shop.ir"]
    assert any("خودکار تشخیص" in l["text"] for l in job.logs)   # login detected without pressing the button
    panel.stop()

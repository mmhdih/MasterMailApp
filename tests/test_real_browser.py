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


def test_full_campaign_crawl_with_real_browser_and_login(env):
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

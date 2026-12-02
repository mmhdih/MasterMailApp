"""Image signature: stored once, embedded (cid) in every sent email, shown in the preview."""
import base64
import struct
import zlib

import pytest

from fakes import FakeSMTP, Panel
from mastermail.service import UserError
from test_campaign_flow import make_service, wait


def tiny_png(w=4, h=2) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def setup(env):
    panel, smtp = Panel({"1001": ("ali@shop.ir", "فروشگاه علی")}), FakeSMTP()
    svc = make_service(env, panel, smtp)
    c = svc.create_campaign({"name": "امضا"})
    svc.set_source(c["id"], {"mode": "ids", "text": "1001"})
    wait(svc, svc.crawl_campaign(c["id"], {}))
    svc.update_campaign(c["id"], {"compose": {"subject": "سلام {seller_name}", "body": "متن ایمیل"}})
    return svc, c["id"], panel, smtp


def test_signature_image_is_embedded_in_sent_mail(env):
    svc, cid, panel, smtp = setup(env)
    png = tiny_png()
    up = svc.upload("امضای من.png", png)
    settings = svc.set_signature_image(up["file_id"])
    assert settings["derived"]["has_signature_image"] is True

    # preview: the image is inlined so the in-app preview can show it
    p = svc.preview(cid, {})
    assert 'src="data:image/png;base64,' + base64.b64encode(png).decode() in p["html"]
    assert 'alt="امضا"' in p["html"] and 'width="220"' in p["html"]

    j = wait(svc, svc.start_send(cid, {}))
    assert j.result["sent"] == 1, j.error
    msg = smtp.messages[-1]["msg"]
    html_part = msg.get_body(("html",))
    assert 'src="cid:mastermail-signature"' in html_part.get_content()
    images = [part for part in msg.walk() if part.get_content_type() == "image/png"]
    assert len(images) == 1
    assert images[0]["Content-ID"] == "<mastermail-signature>"
    assert images[0].get_content() == png
    assert images[0].get_content_disposition() == "inline"
    # the image travels with the HTML (multipart/related), not as a regular attachment
    assert [p.get_filename() for p in msg.iter_attachments()] == []
    panel.stop(); smtp.stop()


def test_signature_with_other_attachments_and_width(env):
    svc, cid, panel, smtp = setup(env)
    svc.set_signature_image(svc.upload("s.png", tiny_png())["file_id"])
    svc.settings.update({"sending": {"signature_image_width": 150}})
    f = svc.upload("بخشنامه.pdf", b"%PDF-1.4 test")
    svc.add_shared_attachment(cid, f["file_id"])
    wait(svc, svc.start_send(cid, {}))
    msg = smtp.messages[-1]["msg"]
    assert [p.get_filename() for p in msg.iter_attachments()] == ["بخشنامه.pdf"]
    assert 'width="150"' in msg.get_body(("html",)).get_content()
    assert sum(1 for p in msg.walk() if p.get_content_type() == "image/png") == 1
    panel.stop(); smtp.stop()


def test_invalid_images_are_rejected_in_persian(env):
    svc, cid, panel, smtp = setup(env)
    with pytest.raises(UserError, match="PNG، JPG یا GIF"):
        svc.set_signature_image(svc.upload("fake.png", b"not an image")["file_id"])
    big = tiny_png()[:8] + b"\x00" * (1024 * 1024 + 1)
    with pytest.raises(UserError, match="۱ مگابایت"):
        svc.set_signature_image(svc.upload("big.png", big)["file_id"])
    assert svc.signature_image() is None
    panel.stop(); smtp.stop()


def test_remove_signature_and_html_off(env):
    svc, cid, panel, smtp = setup(env)
    svc.set_signature_image(svc.upload("s.png", tiny_png())["file_id"])
    first = svc.settings.section("sending")["signature_image"]
    svc.set_signature_image(svc.upload("s2.gif", b"GIF89a" + b"\x00" * 20)["file_id"])   # replacing cleans up the old file
    from mastermail.paths import data_dir
    assert not (data_dir() / first).exists()
    assert svc.signature_image()[1] == "gif"

    svc.settings.update({"sending": {"html": False}})
    assert svc.preview(cid, {})["html"] == ""
    wait(svc, svc.start_send(cid, {}))
    assert not any(p.get_content_maintype() == "image" for p in smtp.messages[-1]["msg"].walk())

    svc.settings.update({"sending": {"html": True}})
    settings = svc.remove_signature_image()
    assert settings["derived"]["has_signature_image"] is False
    assert "<img" not in svc.preview(cid, {})["html"]
    panel.stop(); smtp.stop()

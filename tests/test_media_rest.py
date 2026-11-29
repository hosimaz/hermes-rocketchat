"""Inbound attachment discovery (media.py) and REST hardening (rest.py)."""
from __future__ import annotations

import pytest

from plugins.rocketchat.media import collect_inbound_media, external_image_urls, inbound_files

BASE = "https://chat.example.com"


# --------------------------------------------------------------------------- #
# candidate discovery
# --------------------------------------------------------------------------- #
def _image_message():
    """How Rocket.Chat 8.8 describes ONE uploaded image (sendFileMessage.ts):
    ``file`` and ``files[0]`` are the original, ``files[1]`` the generated
    thumbnail, and the attachment's ``image_url`` is REWRITTEN to the thumbnail
    while ``fileId`` / ``title_link`` keep naming the original."""
    return {
        "file": {"_id": "IMG1", "name": "shot.png", "type": "image/png"},
        "files": [
            {"_id": "IMG1", "name": "shot.png", "type": "image/png", "typeGroup": "image"},
            {"_id": "THUMB1", "name": "shot.png", "type": "image/jpeg", "typeGroup": "image"},
        ],
        "attachments": [
            {"title": "shot.png", "fileId": "IMG1", "title_link": "/file-upload/IMG1/shot.png",
             "title_link_download": True, "image_url": "/file-upload/THUMB1/shot.png",
             "image_type": "image/jpeg"}
        ],
    }


def test_one_image_is_one_candidate():
    """The thumbnail (named like the original, not 'thumb-…') is recognised via
    the attachment and never handed to the agent as a second image."""
    files = inbound_files(_image_message(), BASE)
    assert [(f.file_id, f.name, f.content_type) for f in files] == [("IMG1", "shot.png", "image/png")]


def test_multi_file_message_yields_each_upload_once():
    msg = {
        "file": {"_id": "A", "name": "a.pdf", "type": "application/pdf"},
        "files": [{"_id": "A", "name": "a.pdf"}, {"_id": "B", "name": "b.ogg", "type": "audio/ogg"}],
        "attachments": [
            {"title": "a.pdf", "title_link": "/file-upload/A/a.pdf"},
            {"title": "b.ogg", "audio_url": "/file-upload/B/b.ogg", "audio_type": "audio/ogg"},
        ],
    }
    assert [f.file_id for f in inbound_files(msg)] == ["A", "B"]
    assert inbound_files(msg)[1].content_type == "audio/ogg"


def test_attachments_alone_are_never_downloaded():
    """Any sender can fill in attachments; only server-set file/files[] ids are fetched."""
    msg = {"attachments": [{"title": "report.pdf", "fileId": "SOMEONEELSES1", "title_link": "/file-upload/SOMEONEELSES1/r.pdf"}]}
    assert inbound_files(msg, BASE) == []


def test_file_names_cannot_steer_the_path():
    msg = {"file": {"_id": "X9", "name": "../../etc/passwd", "type": "text/plain"}}
    (f,) = inbound_files(msg, BASE)
    assert f.name == "passwd" and f.path == "/file-upload/X9/passwd"


def test_external_image_urls_are_separate_and_http_only():
    msg = {"attachments": [
        {"image_url": "https://cdn.example.org/a.png"},
        {"image_url": f"{BASE}/file-upload/IMG1/a.png"},   # same host -> not external
        {"image_url": "javascript:alert(1)"},
        {"image_url": "/file-upload/IMG2/b.png"},          # relative -> an upload
    ]}
    assert external_image_urls(msg, BASE) == [("https://cdn.example.org/a.png", "image/png")]


class _DownloadREST:
    def __init__(self, data=b"\x89PNG\r\n\x1a\n" + b"x" * 10):
        self.data = data
        self.calls = []

    async def download(self, url, *, max_bytes, allow_private_redirects=False):
        self.calls.append((url, max_bytes, allow_private_redirects))
        return self.data


def test_collect_downloads_each_upload_once(run_async):
    rest = _DownloadREST()
    paths, types = run_async(collect_inbound_media(rest, _image_message(), base_url=BASE))
    assert len(paths) == 1 and types == ["image/png"]
    assert rest.calls[0][0] == f"{BASE}/file-upload/IMG1/shot.png"


def test_collect_respects_the_total_budget(run_async, monkeypatch):
    import gateway.platforms.base as base

    monkeypatch.setattr(base, "get_inbound_media_max_bytes", lambda: 15)
    rest = _DownloadREST(data=b"y" * 10)
    msg = {"files": [{"_id": "A", "name": "a.bin"}, {"_id": "B", "name": "b.bin"}, {"_id": "C", "name": "c.bin"}]}
    paths, _ = run_async(collect_inbound_media(rest, msg, base_url=BASE))
    # 10 bytes fit, then 5 remain as the next file's cap; the fake ignores the
    # cap, so the budget stops the third download.
    assert [c[1] for c in rest.calls] == [15, 5]
    assert len(paths) == 2


# --------------------------------------------------------------------------- #
# rest.download redirects (object storage)
# --------------------------------------------------------------------------- #
from conftest import FakeResponse  # noqa: E402


def _route_sequence(responses):
    seq = list(responses)

    def _handler(method, url, **kw):
        _handler.seen.append((url, dict(kw.get("headers") or {})))
        return seq.pop(0)

    _handler.seen = []
    return _handler


def test_same_host_download_uses_auth_and_no_redirects(run_async, make_rest):
    make, calls = make_rest
    rest = make({"/file-upload/": FakeResponse(200, raw_text="DATA")})
    assert run_async(rest.download(f"{BASE}/file-upload/F/x", max_bytes=100)) == b"DATA"
    assert calls[0]["kw"]["allow_redirects"] is False
    assert "X-Auth-Token" in calls[0]["kw"]["headers"]


def test_signed_url_redirect_is_followed_once_without_credentials(run_async, make_rest, monkeypatch):
    import tools.url_safety as url_safety

    monkeypatch.setattr(url_safety, "is_safe_url", lambda url: True)
    handler = _route_sequence([
        FakeResponse(302, headers={"Location": "https://bucket.s3.example.org/obj?sig=1"}),
        FakeResponse(200, raw_text="SIGNED"),
    ])
    make, _ = make_rest
    rest = make({"": handler})
    assert run_async(rest.download(f"{BASE}/file-upload/F/x", max_bytes=100)) == b"SIGNED"
    (first_url, first_headers), (second_url, second_headers) = handler.seen
    assert "X-Auth-Token" in first_headers
    assert second_url.startswith("https://bucket.s3.example.org/")
    assert "X-Auth-Token" not in second_headers   # the token never follows a redirect


@pytest.mark.parametrize(
    "location,safe",
    [
        ("http://bucket.example.org/obj", True),        # not https
        ("https://10.0.0.5/obj", False),                # SSRF guard says no
        ("https://user:pw@bucket.example.org/obj", True),
    ],
)
def test_unsafe_redirects_are_refused(run_async, make_rest, monkeypatch, location, safe):
    import tools.url_safety as url_safety

    monkeypatch.setattr(url_safety, "is_safe_url", lambda url: safe)
    handler = _route_sequence([FakeResponse(302, headers={"Location": location})])
    make, _ = make_rest
    rest = make({"": handler})
    assert run_async(rest.download(f"{BASE}/file-upload/F/x", max_bytes=100)) is None
    assert len(handler.seen) == 1


def test_private_redirects_allowed_when_configured(run_async, make_rest, monkeypatch):
    import tools.url_safety as url_safety

    monkeypatch.setattr(url_safety, "is_safe_url", lambda url: False)
    handler = _route_sequence([
        FakeResponse(302, headers={"Location": "http://minio.lan:9000/obj"}),
        FakeResponse(200, raw_text="LAN"),
    ])
    make, _ = make_rest
    rest = make({"": handler})
    data = run_async(rest.download(f"{BASE}/file-upload/F/x", max_bytes=100, allow_private_redirects=True))
    assert data == b"LAN"


def test_redirect_chains_are_refused(run_async, make_rest, monkeypatch):
    import tools.url_safety as url_safety

    monkeypatch.setattr(url_safety, "is_safe_url", lambda url: True)
    handler = _route_sequence([
        FakeResponse(302, headers={"Location": "https://a.example.org/1"}),
        FakeResponse(302, headers={"Location": "https://b.example.org/2"}),
    ])
    make, _ = make_rest
    rest = make({"": handler})
    assert run_async(rest.download(f"{BASE}/file-upload/F/x", max_bytes=100)) is None


def test_download_cap_is_enforced_while_reading(run_async, make_rest):
    make, _ = make_rest
    rest = make({"/file-upload/": FakeResponse(200, raw_text="x" * 50)})
    assert run_async(rest.download(f"{BASE}/file-upload/F/x", max_bytes=10)) is None


# --------------------------------------------------------------------------- #
# REST API hardening
# --------------------------------------------------------------------------- #
def test_api_redirect_is_refused_and_token_not_forwarded(run_async, make_rest):
    make, calls = make_rest
    rest = make({"me": FakeResponse(302, headers={"Location": "https://evil.example.org/"})})
    status, body = run_async(rest.get_raw("me"))
    assert status == 302 and body == {}
    assert len(calls) == 1 and calls[0]["kw"]["allow_redirects"] is False


def test_api_params_are_passed_encoded(run_async, make_rest):
    make, calls = make_rest
    rest = make({"chat.search": FakeResponse(200, {"success": True, "messages": []})})
    run_async(rest.get("chat.search", {"roomId": "R1", "searchText": "a&b c"}))
    assert calls[0]["kw"]["params"] == {"roomId": "R1", "searchText": "a&b c"}


def test_oversized_json_body_is_not_parsed(run_async, make_rest, monkeypatch):
    import plugins.rocketchat.rest as rest_mod

    monkeypatch.setattr(rest_mod, "_MAX_JSON_BYTES", 100)
    make, _ = make_rest
    rest = make({"me": FakeResponse(200, raw_bytes=b'{"x": "' + b"a" * 500 + b'"}')})
    status, body = run_async(rest.get_raw("me"))
    assert status == 200 and body == {"_raw": "[response too large]"}


def test_relogin_and_uploads_never_follow_redirects(run_async, make_rest):
    make, calls = make_rest
    rest = make(
        {
            "rooms.media": FakeResponse(200, {"success": True, "file": {"_id": "F1"}}),
            "rooms.mediaConfirm": FakeResponse(200, {"success": True, "message": {"_id": "M"}}),
            "login": FakeResponse(302, headers={"Location": "https://evil.example.org/"}),
        },
        password="pw",
        username="bot",
    )
    run_async(rest.upload("ROOM1", b"x", "a.txt", "text/plain"))
    assert run_async(rest._relogin()) is False
    assert calls and all(c["kw"].get("allow_redirects") is False for c in calls)


# --------------------------------------------------------------------------- #
# security review: attachment links must never steer a credentialed request
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "link",
    [
        "/file-upload/x/../../api/v1/rooms.get",
        "/file-upload/x/%2e%2e/%2e%2e/api/v1/rooms.get",
        "/file-upload/x/a/b",                       # extra segment
        "/api/v1/users.list",
        "https://evil.example.org/file-upload/ID1/a.png",
    ],
)
def test_crafted_attachment_links_are_not_uploads(link):
    msg = {"attachments": [{"title": "a.png", "title_link": link, "image_url": link}]}
    assert inbound_files(msg, BASE) == []


def test_upload_path_is_rebuilt_from_id_and_name():
    msg = {"files": [{"_id": "ID2", "name": "report v2.pdf", "type": "application/pdf"}]}
    (f,) = inbound_files(msg, BASE)
    assert (f.file_id, f.name, f.path) == ("ID2", "report v2.pdf", "/file-upload/ID2/report%20v2.pdf")
    assert inbound_files({"files": [{"_id": "../x", "name": "a"}]}, BASE) == []  # invalid id


def test_sub_path_installs():
    from plugins.rocketchat.rest import _is_upload_path

    base = "https://host.example/chat"
    msg = dict(_image_message())
    msg["attachments"] = [dict(msg["attachments"][0], image_url="/chat/file-upload/THUMB1/shot.png")]
    assert [f.file_id for f in inbound_files(msg, base)] == ["IMG1"]
    assert _is_upload_path(f"{base}/file-upload/IMG1/shot.png", "/chat")
    assert not _is_upload_path(f"{base}/api/v1/me", "/chat")
    assert not _is_upload_path("https://host.example/file-upload/IMG1/shot.png", "/chat")


@pytest.mark.parametrize(
    "url",
    [
        f"{BASE}/api/v1/rooms.get",
        f"{BASE}/file-upload/x/../../api/v1/rooms.get",
        f"{BASE}/file-upload/x/%2e%2e/api",
        f"{BASE}/file-upload/x",
    ],
)
def test_download_refuses_non_upload_paths(run_async, make_rest, url):
    make, calls = make_rest
    rest = make({"": FakeResponse(200, raw_text="SECRET")})
    assert run_async(rest.download(url, max_bytes=100)) is None
    assert calls == []   # nothing was requested with the token

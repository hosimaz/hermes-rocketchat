"""Outbound file / image sends.

Pins the two regressions that made every agent attachment vanish silently:
  * core calls ``send_image_file(image_path=...)`` / ``send_voice(audio_path=...)``
    / ``send_video(video_path=...)`` by KEYWORD — a mismatched parameter name
    raised TypeError that the dispatcher swallowed;
  * RC 8.5.1 has no ``rooms.upload`` — a file message is ``rooms.media`` then
    ``rooms.mediaConfirm``.
Plus the standalone (cron / out-of-process) sender, which receives
``(path, is_voice)`` tuples from core.
"""
from __future__ import annotations

import pytest

from _profile import del_secret, set_secret

from gateway.config import PlatformConfig
from plugins.rocketchat.adapter import MAX_MESSAGE_LENGTH, RocketChatAdapter
from plugins.rocketchat.standalone import _standalone_send


def _media_routes(*, media_status=200, confirm_status=200, legacy_status=200):
    """One callable route for every upload endpoint (``rooms.media`` is a
    substring of ``rooms.mediaConfirm``, so substring routes would collide)."""
    from conftest import FakeResponse

    def _route(method, url, **kw):
        if "/rooms.mediaConfirm/" in url:
            return FakeResponse(
                confirm_status,
                {"success": True, "message": {"_id": "FILEMSG1"}}
                if confirm_status < 400
                else {"success": False, "error": "invalid-file"},
            )
        if "/rooms.media/" in url:
            return FakeResponse(
                media_status,
                {"success": True, "file": {"_id": "FID1", "url": "/file-upload/FID1/x"}}
                if media_status < 400
                else {"success": False, "error": "no route"},
            )
        if "/rooms.upload/" in url:
            return FakeResponse(legacy_status, {"success": True, "message": {"_id": "LEGACY1"}})
        return FakeResponse(404, {"success": False})

    return {"rooms.": _route}


def _adapter(rc_config, make_rest, routes):
    a = RocketChatAdapter(rc_config)
    rest_factory, calls = make_rest
    a._rest = rest_factory(routes)
    return a, calls


def _upload_calls(calls):
    return [c for c in calls if "/rooms." in c["url"]]


def _form_fields(form):
    return {f[0]["name"]: f for f in form._fields}


@pytest.fixture
def png(tmp_path):
    p = tmp_path / "chart.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    return str(p)


# --------------------------------------------------------------------------- #
# Keyword names the core dispatcher actually uses
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "method,kw",
    [
        ("send_image_file", "image_path"),
        ("send_voice", "audio_path"),
        ("send_video", "video_path"),
        ("send_document", "file_path"),
    ],
)
def test_media_methods_accept_core_keyword_names(run_async, rc_config, make_rest, png, method, kw):
    a, calls = _adapter(rc_config, make_rest, _media_routes())
    res = run_async(getattr(a, method)(chat_id="ROOM1", **{kw: png}, metadata={"thread_id": "T1"}))
    assert res.success is True
    assert res.message_id == "FILEMSG1"
    assert len(_upload_calls(calls)) == 2


def test_media_methods_accept_positional_like_send_message_tool(run_async, rc_config, make_rest, png):
    # tools/send_message_tool: method(chat_id, path, caption=..., reply_to=thread_id, metadata=...)
    a, calls = _adapter(rc_config, make_rest, _media_routes())
    res = run_async(a.send_image_file("ROOM1", png, caption="here", reply_to="T9", metadata=None))
    assert res.success is True
    confirm = _upload_calls(calls)[1]
    assert confirm["kw"]["json"] == {"msg": "here", "tmid": "T9"}


def test_legacy_file_path_keyword_still_works(run_async, rc_config, make_rest, png):
    a, _ = _adapter(rc_config, make_rest, _media_routes())
    res = run_async(a.send_image_file(chat_id="ROOM1", file_path=png))
    assert res.success is True


# --------------------------------------------------------------------------- #
# Two-step upload protocol
# --------------------------------------------------------------------------- #
def test_upload_is_media_then_confirm(run_async, rc_config, make_rest, png):
    a, calls = _adapter(rc_config, make_rest, _media_routes())
    res = run_async(a.send_image_file("ROOM1", png, caption="*Q3* chart", metadata={"thread_id": "T1"}))
    assert res.success is True

    media, confirm = _upload_calls(calls)
    assert media["url"] == "https://chat.example.com/api/v1/rooms.media/ROOM1"
    fields = _form_fields(media["kw"]["data"])
    assert set(fields) == {"file"}  # caption/tmid belong on the confirm, not here
    assert fields["file"][0]["filename"] == "chart.png"
    assert fields["file"][1]["Content-Type"] == "image/png"
    assert "Content-Type" not in media["kw"]["headers"]  # aiohttp sets the boundary

    assert confirm["url"] == "https://chat.example.com/api/v1/rooms.mediaConfirm/ROOM1/FID1"
    assert confirm["kw"]["json"]["tmid"] == "T1"
    assert "Q3" in confirm["kw"]["json"]["msg"]


def test_old_server_falls_back_to_rooms_upload(run_async, rc_config, make_rest, png):
    a, calls = _adapter(rc_config, make_rest, _media_routes(media_status=404))
    res = run_async(a.send_image_file("ROOM1", png, caption="hi", metadata={"thread_id": "T1"}))
    assert res.success is True
    assert res.message_id == "LEGACY1"
    legacy = _upload_calls(calls)[-1]
    assert "/rooms.upload/ROOM1" in legacy["url"]
    assert {"file", "msg", "tmid"} <= set(_form_fields(legacy["kw"]["data"]))


def test_confirm_failure_is_reported(run_async, rc_config, make_rest, png):
    a, _ = _adapter(rc_config, make_rest, _media_routes(confirm_status=400))
    res = run_async(a.send_document("ROOM1", png))
    assert res.success is False
    assert "invalid-file" in res.error


def test_media_forbidden_not_retryable(run_async, rc_config, make_rest, png):
    a, calls = _adapter(rc_config, make_rest, _media_routes(media_status=403))
    res = run_async(a.send_document("ROOM1", png))
    assert res.success is False
    assert res.retryable is False
    assert len(_upload_calls(calls)) == 1  # no confirm after a failed store


def test_missing_file_fails_loudly(run_async, rc_config, make_rest, tmp_path):
    a, calls = _adapter(rc_config, make_rest, _media_routes())
    res = run_async(a.send_document("ROOM1", str(tmp_path / "nope.pdf")))
    assert res.success is False
    assert res.retryable is False
    assert calls == []


def test_oversized_caption_sent_as_text_first(run_async, rc_config, make_rest, png):
    from conftest import FakeResponse

    routes = _media_routes()
    routes["chat.sendMessage"] = FakeResponse(200, {"message": {"_id": "TXT1"}})
    a, calls = _adapter(rc_config, make_rest, routes)
    res = run_async(a.send_image_file("ROOM1", png, caption="x" * (MAX_MESSAGE_LENGTH + 10)))
    assert res.success is True
    assert any("chat.sendMessage" in c["url"] for c in calls)
    confirm = _upload_calls(calls)[-1]
    assert "msg" not in confirm["kw"]["json"]


@pytest.mark.parametrize("rid", ["ROOM/../x", "..", "RO OM", "R\r\nX", "R?x"])
def test_upload_rejects_unsafe_room_id(run_async, make_rest, rid):
    rest_factory, calls = make_rest
    rest = rest_factory(_media_routes())
    status, _ = run_async(rest.upload(rid, b"x", "a.txt", "text/plain"))
    assert status == 0
    assert calls == []


# --------------------------------------------------------------------------- #
# Standalone (cron / out-of-process) sender
# --------------------------------------------------------------------------- #
@pytest.fixture
def standalone_session(monkeypatch, fake_session_factory):
    import aiohttp

    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "tok")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "uid")
    factory, calls = fake_session_factory

    def _install(routes):
        session = factory(routes)

        class _CM:
            async def __aenter__(self_inner):
                return session

            async def __aexit__(self_inner, *exc):
                return False

        monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: _CM())
        monkeypatch.setattr(aiohttp, "TCPConnector", lambda *a, **k: object())
        return calls

    return _install


def test_standalone_uploads_every_tuple_descriptor(run_async, standalone_session, png, tmp_path):
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    calls = standalone_session(_media_routes())
    res = run_async(
        _standalone_send(
            PlatformConfig(extra={}),
            "ROOM1",
            "Here you go",
            thread_id="T1",
            media_files=[(png, False), (str(pdf), False)],
        )
    )
    assert res.get("success") is True, res
    ups = _upload_calls(calls)
    assert [("mediaConfirm" in c["url"]) for c in ups] == [False, True, False, True]
    first_confirm, second_confirm = ups[1], ups[3]
    assert first_confirm["kw"]["json"] == {"msg": "Here you go", "tmid": "T1"}
    assert second_confirm["kw"]["json"] == {"tmid": "T1"}  # caption only once
    assert "X-Auth-Token" in ups[0]["kw"]["headers"]
    assert "Content-Type" not in ups[0]["kw"]["headers"]


def test_standalone_missing_media_is_an_error(run_async, standalone_session, tmp_path):
    calls = standalone_session(_media_routes())
    res = run_async(
        _standalone_send(
            PlatformConfig(extra={}), "ROOM1", "x", media_files=[(str(tmp_path / "gone.png"), False)]
        )
    )
    assert "error" in res
    assert calls == []


def test_standalone_upload_failure_reports_progress(run_async, standalone_session, png):
    standalone_session(_media_routes(confirm_status=400))
    res = run_async(
        _standalone_send(PlatformConfig(extra={}), "ROOM1", "", media_files=[(png, False)])
    )
    assert "error" in res
    assert "0/1" in res["error"]


def test_standalone_ignores_unknown_kwargs(run_async, standalone_session, png):
    standalone_session(_media_routes())
    res = run_async(
        _standalone_send(
            PlatformConfig(extra={}), "ROOM1", "", media_files=[png], caption="cap", mentions=["x"]
        )
    )
    assert res.get("success") is True

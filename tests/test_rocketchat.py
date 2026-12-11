"""Adapter-level tests: registration, config, redaction, send classification.

Covers:
  * registration kwargs
  * config-from-env (+ ROCKETCHAT_TOKEN alias, URL rstrip)
  * init + allowlist + verify_tls default
  * redaction (RC PAT masked)
  * SessionSource round-trip
  * default-deny authorization
  * _standalone_send success vs error
  * send-failure classification
  * delete_message true/false
  * cold-room rooms.info type lookup is cached (no 2nd REST call)
"""
from __future__ import annotations


import pytest

from _profile import del_secret, set_secret

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from plugins.rocketchat.adapter import MAX_MESSAGE_LENGTH, RocketChatAdapter, _random_message_id
from plugins.rocketchat.plugin import check_requirements, is_connected, register, validate_config
from plugins.rocketchat.standalone import _standalone_send


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #
def test_platform_resolves_after_register():
    # The autouse fixture has registered rocketchat already.
    p = Platform("rocketchat")
    assert p.value == "rocketchat"
    assert Platform("rocketchat") is p  # identity-stable


def test_register_passes_expected_kwargs(mock_ctx):
    register(mock_ctx)
    assert len(mock_ctx.register_calls) == 1
    kw = mock_ctx.register_calls[0]
    assert kw["name"] == "rocketchat"
    assert kw["label"] == "Rocket.Chat"
    assert callable(kw["adapter_factory"])
    assert callable(kw["check_fn"])
    assert kw["required_env"] == [
        "ROCKETCHAT_URL",
        "ROCKETCHAT_AUTH_TOKEN",
        "ROCKETCHAT_USER_ID",
    ]
    assert kw["allowed_users_env"] == "ROCKETCHAT_ALLOWED_USERS"
    assert kw["allow_all_env"] == "ROCKETCHAT_ALLOW_ALL_USERS"
    assert kw["cron_deliver_env_var"] == "ROCKETCHAT_HOME_CHANNEL"
    assert kw["standalone_sender_fn"] is _standalone_send
    # max_message_length sourced from the single constant, not a literal.
    assert kw["max_message_length"] == MAX_MESSAGE_LENGTH
    assert kw["pii_safe"] is False  # intentional
    assert kw["allow_update_command"] is True
    assert callable(kw["validate_config"])
    assert callable(kw["is_connected"])
    assert callable(kw["env_enablement_fn"])
    assert callable(kw["apply_yaml_config_fn"])
    assert callable(kw["setup_fn"])


# --------------------------------------------------------------------------- #
# Config-from-env (+ token alias, URL rstrip)
# --------------------------------------------------------------------------- #
def test_config_from_env_basic(monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com/")  # trailing slash
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "pat_primary")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "UID9")
    monkeypatch.setenv("ROCKETCHAT_USERNAME", "agent-1")

    a = RocketChatAdapter(PlatformConfig(extra={}))
    assert a._base_url == "https://chat.example.com"  # rstrip("/")
    assert a._token == "pat_primary"
    assert a._user_id == "UID9"
    assert a._username == "agent-1"


def test_config_token_alias(monkeypatch):
    # ROCKETCHAT_TOKEN is the back-compat alias; used only if AUTH_TOKEN unset.
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_TOKEN", "pat_alias")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "UID9")

    a = RocketChatAdapter(PlatformConfig(extra={}))
    assert a._token == "pat_alias"


def test_config_auth_token_wins_over_alias(monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "pat_primary")
    set_secret(monkeypatch, "ROCKETCHAT_TOKEN", "pat_alias")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "UID9")

    a = RocketChatAdapter(PlatformConfig(extra={}))
    assert a._token == "pat_primary"


def test_config_extra_overrides_env(monkeypatch):
    # config.extra is the higher-priority source for url/token/user_id.
    monkeypatch.setenv("ROCKETCHAT_URL", "https://env.example.com")
    cfg = PlatformConfig(
        token="pat_cfg",
        extra={"url": "https://extra.example.com/", "user_id": "EXTRAUID"},
    )
    a = RocketChatAdapter(cfg)
    assert a._base_url == "https://extra.example.com"
    assert a._token == "pat_cfg"
    assert a._user_id == "EXTRAUID"


# --------------------------------------------------------------------------- #
# init + allowlist + verify_tls default
# --------------------------------------------------------------------------- #
def test_verify_tls_default_on(rc_config):
    a = RocketChatAdapter(rc_config)
    assert a._verify_tls is True


@pytest.mark.parametrize("val,expected", [("false", False), ("0", False), ("no", False), ("true", True), ("1", True)])
def test_verify_tls_env(monkeypatch, rc_config, val, expected):
    monkeypatch.setenv("ROCKETCHAT_VERIFY_TLS", val)
    a = RocketChatAdapter(rc_config)
    assert a._verify_tls is expected


def test_allowlist_channels_parsed(monkeypatch, rc_config):
    monkeypatch.setenv("ROCKETCHAT_ALLOWED_CHANNELS", "room1, room2 ,room3")
    a = RocketChatAdapter(rc_config)
    assert a._allowed_channels == {"room1", "room2", "room3"}


def test_require_mention_default_true(rc_config):
    a = RocketChatAdapter(rc_config)
    assert a._require_mention is True


def test_reply_mode_default_thread(rc_config):
    a = RocketChatAdapter(rc_config)
    assert a._reply_mode == "thread"


def test_init_requires_registration():
    # with rocketchat registered (autouse), construction succeeds. Verify
    # the platform is wired through to the base.
    a = RocketChatAdapter(PlatformConfig(extra={}))
    assert a.platform.value == "rocketchat"


# --------------------------------------------------------------------------- #
# check_requirements / validate_config / is_connected
# --------------------------------------------------------------------------- #
def test_check_requirements_missing(monkeypatch):
    assert check_requirements() is False  # nothing set


def test_check_requirements_present(monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "t")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "u")
    assert check_requirements() is True


def test_validate_config_rejects_bad_scheme():
    cfg = PlatformConfig(token="t", extra={"url": "ftp://nope", "user_id": "u"})
    assert validate_config(cfg) is False


def test_validate_config_accepts_full():
    cfg = PlatformConfig(
        token="t", extra={"url": "https://chat.example.com", "user_id": "u"}
    )
    assert validate_config(cfg) is True


def test_is_connected_reads_the_profile_like_the_adapter(monkeypatch):
    """Setup screens and the adapter must agree on whether the bot is configured."""
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "tok")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "uid")
    assert is_connected(PlatformConfig()) is True

    del_secret(monkeypatch, "ROCKETCHAT_USER_ID")
    monkeypatch.setenv("ROCKETCHAT_USER_ID", "ambient-uid")  # not the profile's: ignored
    assert is_connected(PlatformConfig()) is False


# --------------------------------------------------------------------------- #
# Redaction (RC PAT masked)
# --------------------------------------------------------------------------- #
def _register_redaction(ctx):
    import plugins.rocketchat.redaction as redaction

    redaction.register(ctx)
    return redaction, ctx


def test_redaction_every_pattern_is_accepted_by_hermes_rules(mock_ctx):
    import agent.redact as stub

    redaction, ctx = _register_redaction(mock_ctx)
    assert ctx.redaction_patterns == redaction.PATTERNS
    assert all(p in stub._plugin_patterns for p in redaction.PATTERNS)


@pytest.mark.parametrize("line", [
    'DDP login frame {{"resume":"{t}"}} sent',
    '{{"authToken":"{t}","userId":"u"}}',
    '{{"auth_token" : "{t}"}}',
    '{{"token":"{t}"}}',
    '{{"X-Auth-Token":"{t}"}}',
    'GET /api/v1/me?authToken={t}&userId=u',
    'GET /x?rc_token={t}',
    'GET /x?a=1&token={t}',
    'GET /x?auth_token={t}',
])
def test_redaction_masks_rocketchat_token_forms(line, mock_ctx):
    from agent.redact import redact_sensitive_text

    _register_redaction(mock_ctx)
    secret = "AbCdEf0123456789_aBcDeFgHiJkLmNoPqRsTuV"
    out = redact_sensitive_text(line.format(t=secret))
    assert secret not in out
    assert secret[:-4] not in out  # at most the last four characters survive


def test_redaction_leaves_short_values_and_prose_alone(mock_ctx):
    from agent.redact import redact_sensitive_text

    _register_redaction(mock_ctx)
    for text in ('{"token":"short"}', "the token=abc is fine", "resume your work"):
        assert redact_sensitive_text(text) == text


def test_redaction_without_the_hermes_hook_is_a_no_op():
    import plugins.rocketchat.redaction as redaction

    assert redaction.register(object()) == 0


def test_redaction_hook_failure_never_raises():
    import plugins.rocketchat.redaction as redaction

    class Broken:
        def register_redaction_patterns(self, patterns):
            raise RuntimeError("boom")

    assert redaction.register(Broken()) == 0


def test_plugin_never_rebinds_hermes_redact(mock_ctx):
    import agent.redact as stub
    import plugins.rocketchat  # noqa: F401

    before = (stub.redact_sensitive_text, stub.redact_terminal_output)
    register(mock_ctx)
    assert (stub.redact_sensitive_text, stub.redact_terminal_output) == before
    assert mock_ctx.redaction_patterns  # register() wires masking through the public hook


def test_redact_header_form_already_covered():
    # X-Auth-Token header is covered by the built-in secret-header
    # regex — present in the stub too. The PAT must not survive.
    from agent.redact import redact_sensitive_text

    secret = "headerSecretToken1234567890ABCDEFGHIJ"
    out = redact_sensitive_text(f"X-Auth-Token: {secret}")
    assert secret not in out


# --------------------------------------------------------------------------- #
# SessionSource round-trip
# --------------------------------------------------------------------------- #
def test_session_source_round_trip(rc_config):
    a = RocketChatAdapter(rc_config)
    src = a.build_source(
        chat_id="ROOM123",
        chat_name="general",
        chat_type="channel",
        user_id="USER7",
        user_name="alice",
        thread_id="THREAD9",
        message_id="MSG1",
    )
    d = src.to_dict()
    from gateway.session import SessionSource

    src2 = SessionSource.from_dict(d)
    for field in ("chat_id", "chat_name", "chat_type", "user_id", "user_name", "thread_id", "message_id"):
        assert getattr(src2, field) == getattr(src, field)
    assert src2.platform.value == "rocketchat"


# --------------------------------------------------------------------------- #
# Default-deny authorization (registry wiring)
# --------------------------------------------------------------------------- #
def test_default_deny_authorization_env_wiring(mock_ctx):
    register(mock_ctx)
    kw = mock_ctx.register_calls[0]
    # The gateway gathers these env var NAMES from the registry; default-deny
    # holds because neither is set unless the operator opts in.
    import os

    assert kw["allowed_users_env"] == "ROCKETCHAT_ALLOWED_USERS"
    assert kw["allow_all_env"] == "ROCKETCHAT_ALLOW_ALL_USERS"
    assert os.getenv("ROCKETCHAT_ALLOWED_USERS") is None
    assert os.getenv("ROCKETCHAT_ALLOW_ALL_USERS") is None


# --------------------------------------------------------------------------- #
# _standalone_send success vs error
# --------------------------------------------------------------------------- #
def test_standalone_send_missing_config_returns_error(run_async):
    cfg = PlatformConfig(extra={})
    res = run_async(_standalone_send(cfg, "ROOM1", "hi"))
    assert "error" in res
    assert "ROCKETCHAT_URL" in res["error"]


def test_standalone_send_rejects_control_chars(run_async, monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "t")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "u")
    res = run_async(_standalone_send(PlatformConfig(extra={}), "ROOM\r\n1", "hi"))
    assert "error" in res
    assert "invalid chat_id" in res["error"]


def test_standalone_send_success(run_async, monkeypatch, fake_session_factory):
    import aiohttp

    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "tok")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "uid")

    factory, calls = fake_session_factory
    from conftest import FakeResponse

    routes = {
        "chat.sendMessage": FakeResponse(
            200, {"success": True, "message": {"_id": "NEWMSGID"}}
        )
    }
    session = factory(routes)

    # Patch aiohttp.ClientSession to return our fake (context-manager protocol).
    class _CM:
        async def __aenter__(self_inner):
            return session

        async def __aexit__(self_inner, *exc):
            return False

    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: _CM())
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda *a, **k: object())

    res = run_async(_standalone_send(PlatformConfig(extra={}), "ROOM1", "hello"))
    assert res.get("success") is True
    assert res["message_id"] == "NEWMSGID"
    assert res["platform"] == "rocketchat"
    # Verify it actually hit chat.sendMessage.
    assert any("chat.sendMessage" in c["url"] for c in calls)


def test_standalone_send_http_error(run_async, monkeypatch, fake_session_factory):
    import aiohttp

    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "tok")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "uid")

    factory, calls = fake_session_factory
    from conftest import FakeResponse

    routes = {"chat.sendMessage": FakeResponse(403, None, raw_text="forbidden")}
    session = factory(routes)

    class _CM:
        async def __aenter__(self_inner):
            return session

        async def __aexit__(self_inner, *exc):
            return False

    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: _CM())
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda *a, **k: object())

    res = run_async(_standalone_send(PlatformConfig(extra={}), "ROOM1", "hello"))
    assert "error" in res
    assert "403" in res["error"]


# --------------------------------------------------------------------------- #
# Send-failure classification
# --------------------------------------------------------------------------- #
def _adapter_with_routes(rc_config, make_rest, routes):
    """Build an adapter whose REST is stubbed to ``routes``."""
    a = RocketChatAdapter(rc_config)
    rest_factory, _ = make_rest
    a._rest = rest_factory(routes)
    return a


@pytest.mark.parametrize(
    "status,body,exp_kind,exp_retry",
    [
        (429, {"error": "rate"}, "rate_limited", True),
        (500, {"error": "boom"}, "transient", True),
        (502, {"error": "bad gw"}, "transient", True),
        (0, {}, "transient", True),  # transport failure
        (413, {"error": "too big"}, "too_long", False),
        (400, {"errorType": "error-message-size-exceeded"}, "too_long", False),
        (403, {"errorType": "error-not-allowed"}, "forbidden", False),
        (401, {"error": "unauth"}, "forbidden", False),
        (404, {"errorType": "error-not-found"}, "not_found", False),
    ],
)
def test_classify_send_failure(rc_config, status, body, exp_kind, exp_retry):
    a = RocketChatAdapter(rc_config)
    kind, retryable = a._classify_send_failure(status, body)
    assert kind == exp_kind
    assert retryable is exp_retry


def test_send_success(run_async, rc_config, make_rest):
    from conftest import FakeResponse

    routes = {"chat.sendMessage": FakeResponse(200, {"message": {"_id": "M1"}})}
    a = _adapter_with_routes(rc_config, make_rest, routes)
    res = run_async(a.send("ROOM1", "hi there"))
    assert isinstance(res, SendResult)
    assert res.success is True
    assert res.message_id == "M1"


def test_send_429_classified_retryable(run_async, rc_config, make_rest):
    from conftest import FakeResponse

    routes = {"chat.sendMessage": FakeResponse(429, {"error": "slow down"})}
    a = _adapter_with_routes(rc_config, make_rest, routes)
    res = run_async(a.send("ROOM1", "hi"))
    assert res.success is False
    assert res.error_kind == "rate_limited"
    assert res.retryable is True


def test_send_403_classified_not_retryable(run_async, rc_config, make_rest):
    from conftest import FakeResponse

    routes = {"chat.sendMessage": FakeResponse(403, {"errorType": "error-not-allowed"})}
    a = _adapter_with_routes(rc_config, make_rest, routes)
    res = run_async(a.send("ROOM1", "hi"))
    assert res.success is False
    assert res.error_kind == "forbidden"
    assert res.retryable is False


def test_send_duplicate_id_is_idempotent_success(run_async, rc_config, make_rest):
    from conftest import FakeResponse

    routes = {
        "chat.sendMessage": FakeResponse(
            400, {"error": "Message already exists", "errorType": "error-duplicate-message"}
        )
    }
    a = _adapter_with_routes(rc_config, make_rest, routes)
    res = run_async(a.send("ROOM1", "hi"))
    # Duplicate-_id error => treated as already-delivered success.
    assert res.success is True


def test_send_empty_content_short_circuits(run_async, rc_config):
    a = RocketChatAdapter(rc_config)
    # No REST set; empty content returns success without touching the network.
    res = run_async(a.send("ROOM1", ""))
    assert res.success is True


def test_send_not_connected(run_async, rc_config):
    a = RocketChatAdapter(rc_config)
    a._rest = None
    res = run_async(a.send("ROOM1", "hi"))
    assert res.success is False
    assert res.error_kind == "transient"
    assert res.retryable is True


# --------------------------------------------------------------------------- #
# delete_message true/false
# --------------------------------------------------------------------------- #
def test_delete_message_success(run_async, rc_config, make_rest):
    from conftest import FakeResponse

    routes = {"chat.delete": FakeResponse(200, {"success": True})}
    a = _adapter_with_routes(rc_config, make_rest, routes)
    assert run_async(a.delete_message("ROOM1", "MSG1")) is True


def test_delete_message_failure(run_async, rc_config, make_rest):
    from conftest import FakeResponse

    routes = {"chat.delete": FakeResponse(403, {"error": "no"})}
    a = _adapter_with_routes(rc_config, make_rest, routes)
    assert run_async(a.delete_message("ROOM1", "MSG1")) is False


def test_delete_message_not_connected(run_async, rc_config):
    a = RocketChatAdapter(rc_config)
    a._rest = None
    assert run_async(a.delete_message("ROOM1", "MSG1")) is False


def test_delete_uses_as_user(run_async, rc_config, make_rest):
    from conftest import FakeResponse

    routes = {"chat.delete": FakeResponse(200, {"success": True})}
    rest_factory, calls = make_rest
    a = RocketChatAdapter(rc_config)
    a._rest = rest_factory(routes)
    run_async(a.delete_message("ROOM1", "MSG1"))
    delete_call = [c for c in calls if "chat.delete" in c["url"]][0]
    # asUser:true is the least-privilege flag (S10).
    assert delete_call["kw"]["json"]["asUser"] is True


# --------------------------------------------------------------------------- #
# Cold-room rooms.info type lookup is cached (no 2nd REST call)
# --------------------------------------------------------------------------- #
def test_cold_room_type_lookup_cached(run_async, make_ddp):
    # A channel rid NOT in _dm_rooms triggers ONE rooms.info call, then caches.
    ddp = make_ddp(rooms={"CHANROOM": {"t": "c"}}, dm_rooms=set())
    t1 = run_async(ddp.resolve_chat_type("CHANROOM"))
    t2 = run_async(ddp.resolve_chat_type("CHANROOM"))
    assert t1 == "channel"
    assert t2 == "channel"
    # Exactly ONE rooms.info call despite two resolutions (cached).
    assert ddp._test_rest.room_info_calls == ["CHANROOM"]


def test_cold_room_group_maps_to_group(run_async, make_ddp):
    ddp = make_ddp(rooms={"PRIVROOM": {"t": "p"}}, dm_rooms=set())
    assert run_async(ddp.resolve_chat_type("PRIVROOM")) == "group"


def test_cold_room_dm_added_to_dm_set(run_async, make_ddp):
    dm = set()
    ddp = make_ddp(rooms={"DMROOM": {"t": "d"}}, dm_rooms=dm)
    assert run_async(ddp.resolve_chat_type("DMROOM")) == "dm"
    assert "DMROOM" in dm  # promoted into the shared dm set


def test_dm_in_set_skips_rest(run_async, make_ddp):
    ddp = make_ddp(rooms={}, dm_rooms={"KNOWNDM"})
    assert run_async(ddp.resolve_chat_type("KNOWNDM")) == "dm"
    assert ddp._test_rest.room_info_calls == []  # never queried REST


# --------------------------------------------------------------------------- #
# random id format
# --------------------------------------------------------------------------- #
def test_random_message_id_shape():
    rid = _random_message_id()
    assert len(rid) == 17
    assert rid.isalnum()


# --------------------------------------------------------------------------- #
# Operational notices -> home channel (not the working thread, not a DM)
# --------------------------------------------------------------------------- #
def _notice_adapter(rc_config, monkeypatch, home="HOMERID", home_thread=""):
    """Adapter whose send() is captured, with home-channel env applied."""
    a = RocketChatAdapter(rc_config)
    monkeypatch.setenv("ROCKETCHAT_HOME_CHANNEL", home)
    monkeypatch.setenv("ROCKETCHAT_HOME_CHANNEL_THREAD_ID", home_thread)
    sent = []

    async def _cap(chat_id, content, reply_to=None, metadata=None):
        sent.append({"chat_id": chat_id, "content": content,
                     "reply_to": reply_to, "metadata": metadata})
        return SendResult(success=True, message_id="N1")

    a.send = _cap  # type: ignore[assignment]

    async def _name(rid, is_dm):
        return "project-room"

    a._lazy_room_name = _name  # type: ignore[assignment]
    return a, sent


def test_notice_goes_to_home_channel_not_the_conversation(run_async, rc_config, monkeypatch):
    a, sent = _notice_adapter(rc_config, monkeypatch)
    res = run_async(a.send_private_notice("ROOM1", "USER7", "⚠️ Credits low"))
    assert res.success is True
    assert len(sent) == 1
    assert sent[0]["chat_id"] == "HOMERID"          # NOT ROOM1
    assert "Credits low" in sent[0]["content"]


def test_notice_carries_an_origin_pointer(run_async, rc_config, monkeypatch):
    a, sent = _notice_adapter(rc_config, monkeypatch)
    run_async(a.send_private_notice("ROOM1", "USER7", "notice",
                                    metadata={"thread_id": "ROOTX"}))
    body = sent[0]["content"]
    assert "#project-room" in body and "ROOTX" in body


def test_notice_never_threads_into_the_origin_thread(run_async, rc_config, monkeypatch):
    """The caller's reply_to/metadata point at the working thread — the very
    place a notice must not land."""
    a, sent = _notice_adapter(rc_config, monkeypatch)
    run_async(a.send_private_notice("ROOM1", "USER7", "notice",
                                    reply_to="MSG9",
                                    metadata={"thread_id": "ROOTX"}))
    assert sent[0]["reply_to"] is None
    assert sent[0]["metadata"] is None               # top-level in home channel


def test_notice_honours_home_channel_thread(run_async, rc_config, monkeypatch):
    a, sent = _notice_adapter(rc_config, monkeypatch, home_thread="HOMETHREAD")
    run_async(a.send_private_notice("ROOM1", "USER7", "notice"))
    assert sent[0]["metadata"] == {"thread_id": "HOMETHREAD"}


def test_notice_falls_back_to_conversation_without_home_channel(run_async, rc_config, monkeypatch):
    a, sent = _notice_adapter(rc_config, monkeypatch, home="")
    run_async(a.send_private_notice("ROOM1", "USER7", "notice"))
    assert len(sent) == 1
    assert sent[0]["chat_id"] == "ROOM1"             # base behaviour preserved


def test_notice_in_home_channel_does_not_self_redirect(run_async, rc_config, monkeypatch):
    """A notice already in the home channel must post plainly, with no origin
    pointer and no second hop."""
    a, sent = _notice_adapter(rc_config, monkeypatch, home="ROOM1")
    run_async(a.send_private_notice("ROOM1", "USER7", "notice"))
    assert len(sent) == 1
    assert sent[0]["chat_id"] == "ROOM1"
    assert "notice from" not in sent[0]["content"]


def test_notice_origin_label_survives_room_lookup_failure(run_async, rc_config, monkeypatch):
    a, sent = _notice_adapter(rc_config, monkeypatch)

    async def _boom(rid, is_dm):
        raise RuntimeError("rooms.info down")

    a._lazy_room_name = _boom  # type: ignore[assignment]
    run_async(a.send_private_notice("ROOM1", "USER7", "notice"))
    assert sent[0]["chat_id"] == "HOMERID"           # still delivered
    assert "ROOM1" in sent[0]["content"]

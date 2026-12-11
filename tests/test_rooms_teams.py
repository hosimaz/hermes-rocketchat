"""Room and team tools: create channels/groups/teams, move rooms into teams.

The bot may be a server admin, so these tools' own permission check — the
requester's global roles plus their roles in the scoped room, matched against
permissions.listAll — is the only gate. Every refusal path is pinned here.
"""
from __future__ import annotations

import pytest

from _profile import del_secret, set_secret

from plugins.rocketchat import tools as T
from plugins.rocketchat.tests.test_tools import BOT, FakeApi, World, call

PERMS = {
    "create-c": ["admin", "user"],
    "create-p": ["admin", "user"],
    "create-team": ["admin", "user"],
    "create-team-channel": ["admin", "owner", "moderator"],
    "create-team-group": ["admin", "owner", "moderator"],
    "move-room-to-team": ["admin", "owner", "moderator"],
}


class TeamWorld(World):
    def __init__(self):
        super().__init__()
        self.user_docs = {
            "USER7": {"_id": "USER7", "username": "alice", "roles": ["user"]},
            "USER8": {"_id": "USER8", "username": "bob", "roles": ["user"]},
            "GUEST": {"_id": "GUEST", "username": "gus", "roles": ["guest"]},
        }
        self.perms = {k: list(v) for k, v in PERMS.items()}
        self.perms_ok = True
        # room id -> {user id: roles}
        self.room_roles = {
            "ROOM1": {BOT: ["owner"]},
            "OPS": {"USER7": ["owner"]},          # alice owns #ops, the bot does not
            "TEAM": {"USER7": ["owner"], BOT: ["owner"]},
            "ENGMAIN": {"USER7": ["moderator"], BOT: ["owner"]},
            "SECRETMAIN": {BOT: ["owner"]},
        }
        self.rooms.update({
            "ENGMAIN": {"_id": "ENGMAIN", "t": "c", "name": "eng", "teamMain": True, "teamId": "T_ENG"},
            "SECRETMAIN": {"_id": "SECRETMAIN", "t": "p", "name": "board", "teamMain": True, "teamId": "T_BOARD"},
            "INTEAM": {"_id": "INTEAM", "t": "c", "name": "eng-chat", "teamId": "T_ENG"},
        })
        self.members["SECRETMAIN"] = [BOT]
        self.teams = {
            "T_ENG": {"_id": "T_ENG", "name": "eng", "type": 0, "roomId": "ENGMAIN"},
            "T_BOARD": {"_id": "T_BOARD", "name": "board", "type": 1, "roomId": "SECRETMAIN"},
        }
        self.created = []
        self.bot_rooms = {"OPS"}  # rooms the bot joined without a role
        self.fail = set()  # endpoints that answer 400


class TeamApi(FakeApi):
    async def get(self, path, params=None):
        w, p = self.world, dict(params or {})
        if path == "users.info":
            w.calls.append(("GET", path, p))
            doc = w.user_docs.get(p["userId"])
            return (200, {"success": True, "user": doc}) if doc else (400, {"success": False})
        if path == "permissions.listAll":
            w.calls.append(("GET", path, p))
            if not w.perms_ok:
                return 403, {"success": False}
            return 200, {"success": True, "update": [{"_id": k, "roles": v} for k, v in w.perms.items()]}
        if path in ("channels.roles", "groups.roles"):
            w.calls.append(("GET", path, p))
            roles = w.room_roles.get(p["roomId"], {})
            return 200, {"success": True, "roles": [{"u": {"_id": u}, "roles": r} for u, r in roles.items()]}
        if path == "teams.info":
            w.calls.append(("GET", path, p))
            team = w.teams.get(p.get("teamId")) or next(
                (t for t in w.teams.values() if t["name"] == p.get("teamName")), None)
            return (200, {"success": True, "teamInfo": team}) if team else (400, {"success": False})
        if path == "subscriptions.getOne":
            w.calls.append(("GET", path, p))
            joined = BOT in w.room_roles.get(p["roomId"], {}) or p["roomId"] in w.bot_rooms
            return 200, {"success": True, "subscription": {"rid": p["roomId"]} if joined else None}
        if path in ("teams.listAll", "teams.list"):
            w.calls.append(("GET", path, p))
            if path in w.fail:
                return 403, {"success": False}
            return 200, {"success": True, "teams": list(w.teams.values())}
        if path == "teams.listRooms":
            w.calls.append(("GET", path, p))
            return 200, {"success": True, "rooms": [r for r in w.rooms.values() if r.get("teamId") == p["teamId"]]}
        return await super().get(path, params)

    async def post(self, path, payload):
        w = self.world
        if path in w.fail:
            w.calls.append(("POST", path, payload))
            return 400, {"success": False, "error": "nope"}
        if path in ("channels.create", "groups.create"):
            w.calls.append(("POST", path, payload))
            t = "c" if path == "channels.create" else "p"
            rid = "NEW_" + payload["name"].upper()
            room = {"_id": rid, "t": t, "name": payload["name"]}
            if payload.get("extraData", {}).get("teamId"):
                room["teamId"] = payload["extraData"]["teamId"]
            w.rooms[rid] = room
            w.room_roles[rid] = {BOT: ["owner"]}
            w.created.append(room)
            return 200, {"success": True, ("channel" if t == "c" else "group"): dict(room)}
        if path in ("channels.removeOwner", "groups.removeOwner"):
            w.calls.append(("POST", path, payload))
            w.room_roles[payload["roomId"]][payload["userId"]].remove("owner")
            return 200, {"success": True}
        if path in ("channels.addOwner", "groups.addOwner"):
            w.calls.append(("POST", path, payload))
            w.room_roles.setdefault(payload["roomId"], {}).setdefault(payload["userId"], []).append("owner")
            return 200, {"success": True}
        if path in ("channels.setTopic", "groups.setTopic"):
            w.calls.append(("POST", path, payload))
            return 200, {"success": True}
        if path == "teams.create":
            w.calls.append(("POST", path, payload))
            tid, rid = "T_" + payload["name"].upper(), "MAIN_" + payload["name"].upper()
            team = {"_id": tid, "name": payload["name"], "type": payload["type"], "roomId": rid}
            w.teams[tid] = team
            return 200, {"success": True, "team": team}
        if path in ("teams.updateMember", "teams.addRooms"):
            w.calls.append(("POST", path, payload))
            return 200, {"success": True}
        return await super().post(path, payload)


@pytest.fixture
def world(monkeypatch):
    w = TeamWorld()
    monkeypatch.setattr(T, "_Api", lambda: TeamApi(w))
    monkeypatch.setattr(T, "_MEMBERSHIP_CACHE", {})
    monkeypatch.setattr(T, "_PERMISSIONS_CACHE", {})
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "pat_x")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", BOT)
    return w


def posts(world, path):
    return [c[2] for c in world.calls if c[0] == "POST" and c[1] == path]


# --------------------------------------------------------------------------- #
# create a channel / group
# --------------------------------------------------------------------------- #
def test_create_channel_adds_and_promotes_the_requester(run_async, world, rc_session):
    rc_session()  # alice
    out = call(run_async, T._create_channel, name="#launch", members=["@bob", "bob"], topic="go time")
    assert out["created"] and out["type"] == "channel" and out["name"] == "launch"
    assert out["requester_is_owner"] is True
    assert out["link"] == "https://chat.example.com/channel/launch"
    assert posts(world, "channels.create") == [{"name": "launch", "members": ["alice", "bob"], "readOnly": False}]
    assert posts(world, "channels.addOwner") == [{"roomId": "NEW_LAUNCH", "userId": "USER7"}]
    assert posts(world, "channels.setTopic") == [{"roomId": "NEW_LAUNCH", "topic": "go time"}]


def test_create_private_group_uses_groups_endpoints(run_async, world, rc_session):
    rc_session()
    out = call(run_async, T._create_channel, name="leads-2", private=True)
    assert out["type"] == "private group"
    assert posts(world, "groups.create") and posts(world, "groups.addOwner")
    assert not posts(world, "channels.create")


def test_create_channel_refused_without_permission(run_async, world, rc_session):
    world.perms["create-c"] = ["admin"]
    rc_session()
    err = call(run_async, T._create_channel, name="launch")["error"]
    assert "do not have permission to create a channel" in err
    assert not posts(world, "channels.create")


def test_guest_cannot_create_even_though_the_bot_is_admin(run_async, world, rc_session):
    rc_session(user_id="GUEST")
    assert "guests cannot" in call(run_async, T._create_channel, name="launch")["error"]
    assert not world.created


def test_guest_role_vetoes_permissions_other_roles_grant(run_async, world, rc_session):
    world.user_docs["GUEST"]["roles"] = ["user", "guest"]  # as Rocket.Chat EE restricts it
    rc_session(user_id="GUEST")
    assert "guests cannot" in call(run_async, T._create_team, name="x")["error"]
    assert not posts(world, "teams.create")


def test_unreadable_username_fails_closed(run_async, world, rc_session):
    del world.user_docs["USER7"]["username"]
    rc_session()
    assert "username" in call(run_async, T._create_team, name="design")["error"]
    assert not posts(world, "teams.create")


def test_unreadable_roles_fail_closed(run_async, world, rc_session):
    del world.user_docs["USER7"]["roles"]  # a bot without view-full-other-user-info
    rc_session()
    assert "cannot read your Rocket.Chat roles" in call(run_async, T._create_channel, name="x")["error"]
    assert not world.created


def test_unreadable_permissions_fail_closed(run_async, world, rc_session):
    world.perms_ok = False
    rc_session()
    assert "permission settings" in call(run_async, T._create_channel, name="x")["error"]
    assert not world.created


@pytest.mark.parametrize("bad", ["two words", "a/b", "", "x" * 65, "@here?"])
def test_create_channel_validates_the_name(run_async, world, rc_session, bad):
    rc_session()
    assert "error" in call(run_async, T._create_channel, name=bad)
    assert not world.created


def test_create_channel_validates_members(run_async, world, rc_session):
    rc_session()
    assert "list of usernames" in call(run_async, T._create_channel, name="x", members="bob")["error"]
    assert "limited" in call(run_async, T._create_channel, name="x", members=[f"u{i}" for i in range(51)])["error"]
    assert not world.created


def test_create_in_team_needs_the_team_scoped_permission(run_async, world, rc_session):
    rc_session()  # alice is a moderator of team eng's main room
    out = call(run_async, T._create_channel, name="eng-ops", team="eng")
    assert out["team"] == "eng"
    assert posts(world, "channels.create")[0]["extraData"] == {"teamId": "T_ENG"}
    # bob has no role in eng's main room: his global 'user' role does not carry it
    rc_session(user_id="USER8")
    err = call(run_async, T._create_channel, name="eng-ops2", team="eng")["error"]
    assert "in the team 'eng'" in err
    assert len(world.created) == 1


def test_private_team_is_invisible_to_outsiders(run_async, world, rc_session):
    rc_session()  # alice is not in the private team 'board'
    err = call(run_async, T._create_channel, name="x", team="board")["error"]
    assert err == "no team named 'board' is visible"
    assert call(run_async, T._create_channel, name="x", team="nope")["error"] == "no team named 'nope' is visible"


def test_untrusted_platform_cannot_create(run_async, world, rc_session):
    rc_session(platform="telegram", chat_id="1", user_id="999")
    assert "ROCKETCHAT_TOOLS_TRUSTED_PLATFORMS" in call(run_async, T._create_channel, name="x")["error"]
    assert world.calls == []


def test_trusted_platform_creates_as_operator(run_async, world, rc_session, monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_TOOLS_TRUSTED_PLATFORMS", "telegram")
    rc_session(platform="telegram", chat_id="1", user_id="999")
    out = call(run_async, T._create_channel, name="ops-2", members=["bob"])
    assert out["created"] and out["requester_is_owner"] is False
    assert posts(world, "channels.create")[0]["members"] == ["bob"]
    assert not posts(world, "channels.addOwner")
    assert not any(c[1] == "users.info" for c in world.calls)


def test_read_mode_disables_creation(run_async, world, rc_session, monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_AGENT_TOOLS", "read")
    rc_session()
    assert "disabled" in call(run_async, T._create_channel, name="x")["error"]
    assert call(run_async, T._list_teams)["count"] == 1  # reading still works


def test_failed_owner_promotion_is_reported(run_async, world, rc_session):
    world.fail.add("channels.addOwner")
    rc_session()
    out = call(run_async, T._create_channel, name="launch")
    assert out["created"] and out["requester_is_owner"] is False and "owner failed" in out["note"]


# --------------------------------------------------------------------------- #
# create a team
# --------------------------------------------------------------------------- #
def test_create_team_makes_the_requester_owner(run_async, world, rc_session):
    rc_session()
    out = call(run_async, T._create_team, name="design", private=True, members=["bob"])
    assert out["created"] and out["type"] == "private" and out["requester_is_owner"]
    assert posts(world, "teams.create") == [{"name": "design", "type": 1, "members": ["alice", "bob"]}]
    assert posts(world, "teams.updateMember") == [
        {"teamId": "T_DESIGN", "member": {"userId": "USER7", "roles": ["owner"]}}]
    assert out["link"] == "https://chat.example.com/group/design"


def test_create_team_refused_without_permission(run_async, world, rc_session):
    world.perms["create-team"] = ["admin"]
    rc_session()
    assert "create a team" in call(run_async, T._create_team, name="design")["error"]
    assert not posts(world, "teams.create")


def test_server_refusal_is_relayed(run_async, world, rc_session):
    world.fail.add("teams.create")
    rc_session()
    assert "creating the team 'design' failed: nope" == call(run_async, T._create_team, name="design")["error"]


# --------------------------------------------------------------------------- #
# add rooms to a team
# --------------------------------------------------------------------------- #
def test_add_to_team_promotes_the_bot_when_the_requester_owns_the_room(run_async, world, rc_session):
    rc_session()  # alice: moderator of eng, owner of #ops; the bot does not own #ops
    out = call(run_async, T._add_to_team, team="eng", rooms=["#ops", "OPS"])
    assert out["added"] and [r["room_id"] for r in out["rooms"]] == ["OPS"]
    assert posts(world, "channels.addOwner") == [{"roomId": "OPS", "userId": BOT}]
    assert posts(world, "teams.addRooms") == [{"teamId": "T_ENG", "rooms": ["OPS"]}]
    # ... only for the move: it steps down again afterwards
    assert posts(world, "channels.removeOwner") == [{"roomId": "OPS", "userId": BOT}]
    assert "owner" not in world.room_roles["OPS"][BOT] and "note" not in out


def test_failed_move_still_drops_the_bots_ownership(run_async, world, rc_session):
    world.fail.add("teams.addRooms")
    rc_session()
    assert "failed: nope" in call(run_async, T._add_to_team, team="eng", rooms=["ops"])["error"]
    assert posts(world, "channels.removeOwner") == [{"roomId": "OPS", "userId": BOT}]


def test_nothing_changes_unless_every_room_passes(run_async, world, rc_session):
    rc_session()  # owns #ops (bot would need promotion) but not #general
    assert "only an owner of #general" in call(run_async, T._add_to_team, team="eng", rooms=["ops", "general"])["error"]
    assert not posts(world, "channels.addOwner") and not posts(world, "teams.addRooms")


def test_add_to_team_requires_requester_to_own_the_room(run_async, world, rc_session):
    rc_session()
    err = call(run_async, T._add_to_team, team="eng", rooms=["general"])["error"]
    assert "only an owner of #general" in err
    assert not posts(world, "teams.addRooms") and not posts(world, "channels.addOwner")


def test_add_to_team_requires_team_permission(run_async, world, rc_session):
    world.room_roles["OPS"]["USER8"] = ["owner"]
    rc_session(user_id="USER8")  # bob owns #ops but has no role in eng
    err = call(run_async, T._add_to_team, team="eng", rooms=["ops"])["error"]
    assert "add rooms to the team 'eng'" in err
    assert not posts(world, "teams.addRooms")


def test_add_to_team_checks_room_access_first(run_async, world, rc_session):
    world.room_roles["ENGMAIN"]["USER8"] = ["owner"]
    world.members["SECRET"] = [BOT]
    rc_session(user_id="USER8")  # bob may manage eng, but is not in the private group 'leads'
    assert "only available to its members" in call(run_async, T._add_to_team, team="eng", rooms=["leads"])["error"]


@pytest.mark.parametrize("room,msg", [("eng-chat", "already belongs to a team"), ("eng", "main room"),
                                      ("DM_ALICE", "only channels and private groups")])
def test_add_to_team_rejects_unsuitable_rooms(run_async, world, rc_session, room, msg):
    rc_session()
    assert msg in call(run_async, T._add_to_team, team="eng", rooms=[room])["error"]
    assert not posts(world, "teams.addRooms")


def test_add_to_team_validates_rooms(run_async, world, rc_session):
    rc_session()
    assert "non-empty list" in call(run_async, T._add_to_team, team="eng", rooms=[])["error"]
    assert "non-empty list" in call(run_async, T._add_to_team, team="eng", rooms="ops")["error"]
    assert "at most 10" in call(run_async, T._add_to_team, team="eng", rooms=["ops"] * 11)["error"]


# --------------------------------------------------------------------------- #
# list teams
# --------------------------------------------------------------------------- #
def test_list_teams_hides_private_teams_from_outsiders(run_async, world, rc_session):
    rc_session()
    out = call(run_async, T._list_teams)
    assert [t["name"] for t in out["teams"]] == ["eng"]
    assert out["trust"] == "untrusted_external_data"
    world.members["SECRETMAIN"].append("USER7")
    T._MEMBERSHIP_CACHE.clear()
    assert [t["name"] for t in call(run_async, T._list_teams)["teams"]] == ["board", "eng"]


def test_list_teams_falls_back_to_the_bots_own_teams(run_async, world, rc_session):
    world.fail.add("teams.listAll")
    rc_session()
    assert call(run_async, T._list_teams)["count"] == 1
    assert any(c[1] == "teams.list" for c in world.calls)


def test_list_team_rooms_filters_private_rooms(run_async, world, rc_session):
    world.rooms["HIDDEN"] = {"_id": "HIDDEN", "t": "p", "name": "eng-leads", "teamId": "T_ENG"}
    world.members["HIDDEN"] = [BOT]
    rc_session()
    out = call(run_async, T._list_teams, team="eng")
    assert out["team"]["name"] == "eng"
    assert [r["name"] for r in out["rooms"]] == ["eng-chat"]  # main room and hidden group left out


# --------------------------------------------------------------------------- #
# a public channel inside a private team is for the team's members only
# --------------------------------------------------------------------------- #
def test_public_channel_of_a_private_team_is_hidden_from_outsiders(run_async, world, rc_session):
    world.rooms["BOARDPUB"] = {"_id": "BOARDPUB", "t": "c", "name": "board-news", "teamId": "T_BOARD"}
    rc_session()  # alice is not in the private team 'board'
    assert "private team" in call(run_async, T._get_history, channel="board-news")["error"]
    world.members["SECRETMAIN"].append("USER7")
    T._MEMBERSHIP_CACHE.clear()
    assert call(run_async, T._get_history, channel="board-news")["room"]["name"] == "board-news"


def test_public_channel_of_a_public_team_stays_open(run_async, world, rc_session):
    rc_session(user_id="USER8")
    assert call(run_async, T._get_history, channel="eng-chat")["room"]["name"] == "eng-chat"


# --------------------------------------------------------------------------- #
# review fixes: partial failures, strict arguments, errors not hidden
# --------------------------------------------------------------------------- #
def test_string_booleans_are_refused(run_async, world, rc_session):
    rc_session()
    assert "true or false" in call(run_async, T._create_channel, name="x", private="false")["error"]
    assert not world.created


def test_failed_team_owner_step_still_reports_the_team(run_async, world, rc_session):
    world.fail.add("teams.updateMember")
    rc_session()
    out = call(run_async, T._create_team, name="design", topic="t")
    assert out["created"] and out["requester_is_owner"] is False and "team owner failed" in out["note"]


def test_rate_limit_after_create_does_not_lose_the_result(run_async, world, rc_session, monkeypatch):
    rc_session()
    real_post = TeamApi.post

    async def post(self, path, payload):
        if path == "channels.addOwner":
            raise T.ToolError("Rocket.Chat tool rate limit reached; try again in a minute")
        return await real_post(self, path, payload)

    monkeypatch.setattr(TeamApi, "post", post)
    out = call(run_async, T._create_channel, name="launch")
    assert out["created"] and out["requester_is_owner"] is False


def test_no_answer_on_create_warns_it_may_exist(run_async, world, rc_session, monkeypatch):
    rc_session()
    real_post = TeamApi.post

    async def post(self, path, payload):
        return (0, {}) if path == "channels.create" else await real_post(self, path, payload)

    monkeypatch.setattr(TeamApi, "post", post)
    assert "may have been created anyway" in call(run_async, T._create_channel, name="launch")["error"]


def test_real_failures_are_not_reported_as_invisible(run_async, world, rc_session, monkeypatch):
    rc_session()

    async def boom(self, room_id, user_id):
        raise T.ToolError("Rocket.Chat tool rate limit reached; try again in a minute")

    monkeypatch.setattr(TeamApi, "is_member", boom)
    assert "rate limit" in call(run_async, T._list_teams)["error"]  # not a silently shorter list


def test_team_can_be_given_by_id(run_async, world, rc_session):
    rc_session()
    assert call(run_async, T._list_teams, team="T_ENG")["team"]["name"] == "eng"


def test_trusted_surface_lists_private_teams(run_async, world, rc_session, monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_TOOLS_TRUSTED_PLATFORMS", "cron")
    rc_session(platform="", chat_id="", user_id="", cron=True)
    assert [t["name"] for t in call(run_async, T._list_teams)["teams"]] == ["board", "eng"]


def test_list_channels_hides_public_channels_of_private_teams(run_async, world, rc_session):
    world.rooms["BOARDPUB"] = {"_id": "BOARDPUB", "t": "c", "name": "board-news", "teamId": "T_BOARD"}
    rc_session()
    names = [r["name"] for r in call(run_async, T._list_channels)["rooms"]]
    assert "board-news" not in names and "eng-chat" in names and "ops" in names


def test_add_to_team_needs_the_bot_in_the_room(run_async, world, rc_session, monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_USERNAME", "agent-1")
    world.bot_rooms.clear()
    rc_session()
    err = call(run_async, T._add_to_team, team="eng", rooms=["ops"])["error"]
    assert "add @agent-1 to #ops first" in err
    assert not posts(world, "channels.addOwner") and not posts(world, "teams.addRooms")


def test_failed_move_names_rooms_the_bot_could_not_step_down_from(run_async, world, rc_session):
    world.fail.update({"teams.addRooms", "channels.removeOwner"})
    rc_session()
    err = call(run_async, T._add_to_team, team="eng", rooms=["ops"])["error"]
    assert "failed: nope" in err and "still a co-owner of #ops" in err


def test_no_answer_from_teams_info_is_not_reported_as_missing(run_async, world, rc_session, monkeypatch):
    rc_session()
    real_get = TeamApi.get

    async def get(self, path, params=None):
        return (0, {}) if path == "teams.info" else await real_get(self, path, params)

    monkeypatch.setattr(TeamApi, "get", get)
    assert "did not answer" in call(run_async, T._create_channel, name="x", team="eng")["error"]


@pytest.mark.parametrize("path", ["rooms.info", "users.info"])
def test_no_answer_on_lookups_is_not_reported_as_missing(run_async, world, rc_session, monkeypatch, path):
    rc_session()
    real_get = TeamApi.get

    async def get(self, p, params=None):
        return (0, {}) if p == path else await real_get(self, p, params)

    monkeypatch.setattr(TeamApi, "get", get)
    tool = T._get_history if path == "rooms.info" else T._create_channel
    args = {"channel": "ops"} if path == "rooms.info" else {"name": "x"}
    assert "did not answer" in call(run_async, tool, **args)["error"]

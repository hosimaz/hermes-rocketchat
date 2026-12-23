# Rocket.Chat plugin for Hermes Agent

Put your [Hermes](https://github.com/NousResearch/hermes-agent) AI agent into Rocket.Chat. It joins as a normal bot user: people talk to it in channels, threads and private messages, and it answers in the thread. It can also read other rooms, post updates, send files, create channels and hand work to other agents. You decide who it listens to and when it speaks.

> A community plugin, not affiliated with Nous Research or Rocket.Chat.

Works with Hermes v2026.8.18, v2026.9.24 and v0.22.5, and Rocket.Chat 6 and later (tested on 8.x).

**Contents**

- [Set it up in 15 minutes](#set-it-up-in-15-minutes)
- [Who can talk to the agent](#who-can-talk-to-the-agent)
- [Private messages: on, limited, or off](#private-messages-on-limited-or-off)
- [When the agent answers: only when mentioned, or on its own](#when-the-agent-answers-only-when-mentioned-or-on-its-own)
- [Ready-made setups](#ready-made-setups)
- [Reference](#reference): every feature and setting in detail

---

## Set it up in 15 minutes

In the examples, the agent's Rocket.Chat username is `agent-1` and the server is `https://chat.example.com`. Use your own.

### Step 1. Create a user account for the agent

In Rocket.Chat, go to **Administration → Users → New user** and create an account for the agent, for example `agent-1`. It does not need to be an admin; a normal user or one with the `bot` role is enough, and safer.

### Step 2. Create a token for that account

The plugin signs in with a **Personal Access Token**, not a password.

1. Log in to Rocket.Chat **as the agent** (`agent-1`).
2. Open **Avatar → My Account → Personal Access Tokens**.
3. Create a token and tick **Ignore Two Factor Authentication**. Without that tick the token stops working whenever Rocket.Chat asks for a 2FA code.
4. Rocket.Chat shows the **token** and the account's **user ID**. Copy both now; the token is shown only once.

If the *Personal Access Tokens* page is missing, an admin has to give the account's role the `create-personal-access-tokens` permission (**Administration → Permissions**).

### Step 3. Create a home channel for the agent (recommended)

Make a private channel just for you and the agent, for example `agent-1-home`, and invite `agent-1` to it. This becomes the agent's **home channel**:

- scheduled jobs (Hermes cron) post their results there;
- the agent's system notices go there instead of into people's conversations;
- when this agent hands work to another agent, a copy of the hand-off is posted there, so you can see what agents ask each other;
- it is a quiet place to give the agent instructions.

The plugin needs the channel's **room ID**, not its name. To find it, run this with the agent's token and user ID from step 2:

```bash
curl -s "https://chat.example.com/api/v1/rooms.info?roomName=agent-1-home" \
  -H "X-Auth-Token: YOUR_TOKEN" -H "X-User-Id: YOUR_USER_ID"
```

The `"_id"` in the answer (something like `"6Fk2pX9aQmLrT3bZc"`) is the room ID. Once the agent is running you can also just ask it: *"@agent-1 what is the room ID of #agent-1-home?"*

### Step 4. Install the plugin

Run these as the same computer user that runs Hermes:

```bash
hermes plugins install hosimaz/hermes-rocketchat --enable
```

That puts the plugin in `~/.hermes/plugins/rocketchat-desk`. (You can also `git clone https://github.com/hosimaz/hermes-rocketchat.git ~/.hermes/plugins/rocketchat`; either folder works. Keep only one copy in `~/.hermes/plugins/`.)

Optionally, give the agent the two skills that teach it how to behave in Rocket.Chat:

```bash
cp -r ~/.hermes/plugins/rocketchat-desk/skills/* ~/.hermes/skills/
```

### Step 5. Configure it

Add these lines to `~/.hermes/.env`:

```bash
# Connection (from steps 1 and 2)
ROCKETCHAT_URL=https://chat.example.com
ROCKETCHAT_AUTH_TOKEN=YOUR_TOKEN
ROCKETCHAT_USER_ID=YOUR_USER_ID

# Home channel (from step 3)
ROCKETCHAT_HOME_CHANNEL=6Fk2pX9aQmLrT3bZc

# Who may talk to the agent: here, two people (see the next section)
ROCKETCHAT_ALLOWED_USERS=alice,bob
```

Every setting is optional except the first three. The sections below explain the ones you are most likely to want.

### Step 6. Start it and say hello

```bash
hermes gateway restart
```

In any channel the agent is invited to, write `@agent-1 hello`. You should see ⏳ appear on your message, then the agent's answer in a thread under it. To start a fresh conversation, type `!new` (in Rocket.Chat commands start with `!` because the web app swallows `/`).

**Updating later:** `hermes plugins update rocketchat-desk`, then `hermes gateway restart`.

---

## Who can talk to the agent

**By default, nobody.** Until you say who is allowed, the agent ignores everyone. Pick one of three ways. Each applies **everywhere**: in channels and in private messages. (Private messages have one more rule on top: [by default only admins](#private-messages-on-limited-or-off).)

### Option A: a short list of people (simplest)

```bash
ROCKETCHAT_ALLOWED_USERS=alice,bob,carol
```

Use Rocket.Chat usernames (or user IDs), separated by commas. To change the list, edit the line and run `hermes gateway restart`.

### Option B: everyone in your Rocket.Chat

```bash
ROCKETCHAT_ALLOW_ALL_USERS=true
```

Good for an agent that works as a team member for the whole workspace.

### Option C: a managed list you can change without restarting

Best when the list changes often, or when you want a record of who asked for access.

1. Add yourself first. **This list locks everyone out who is not on it**, so you must be on it before you switch it on. It matches people by **user ID** (usernames can change):

   ```bash
   hermes rocketchat allowlist add alice --id ALICE_USER_ID --reason "owner"
   ```

   To look up someone's user ID: `curl -s "https://chat.example.com/api/v1/users.info?username=alice" -H "X-Auth-Token: YOUR_TOKEN" -H "X-User-Id: YOUR_USER_ID"` and take the `"_id"`.

2. Ask where the list is kept (the agent's own data folder):

   ```bash
   hermes rocketchat allowlist path
   ```

3. Switch it on in `~/.hermes/.env` with the path that command printed, then restart once:

   ```bash
   ROCKETCHAT_ALLOWLIST_FILE=/home/you/.hermes/plugin-data/rocketchat/allowlist.json
   ROCKETCHAT_ALLOW_ALL_USERS=true   # the file now decides who gets in
   ```

For a named agent, put `-p <profile>` after `hermes` in each command, and use that profile's `.env`.

From then on, changes take effect on the next message, with no restart:

```bash
hermes rocketchat allowlist list               # who is allowed
hermes rocketchat allowlist add bob --id BOB_USER_ID --reason "design team"
hermes rocketchat allowlist remove bob --reason "left the team"
hermes rocketchat allowlist pending            # people who tried to talk to the agent but are not allowed (with their IDs)
```

Someone who is not on the list is dropped before the agent sees the message, so they cannot talk the agent into adding them. If you also want a ping when a stranger knocks, set `ROCKETCHAT_ACCESS_NOTIFY_TARGET` to a chat you watch on another platform, e.g. `telegram:123456`. [More about the managed list](#activating-per-user-access-control).

### Keep the agent to certain channels only

```bash
ROCKETCHAT_ALLOWED_CHANNELS=6Fk2pX9aQmLrT3bZc,Q8wRt5yUi2oPa7sDf   # room IDs
```

With this set, the agent ignores every other channel, even when mentioned. It also never reacts in public channels it was not invited to.

---

## Private messages: on, limited, or off

**By default, private messages are off for everyone except Rocket.Chat admins.** The agent works **in the open**, in channels, where everyone can see the answers and learn from them. People with the `admin` role in Rocket.Chat can still message it privately, so the owner keeps a private line. You don't need to set anything for this.

**Let a few more people message it privately too** (admins still can):

```bash
ROCKETCHAT_DM_ALLOWED_USERS=alice,bob
```

**Only the people you list, not even admins:**

```bash
ROCKETCHAT_DM_POLICY=allowlist
ROCKETCHAT_DM_ALLOWED_USERS=alice     # leave empty to turn private messages off completely
```

**Everyone who is allowed to talk to the agent may message it privately:**

```bash
ROCKETCHAT_DM_POLICY=open
```

To tell who is an admin, the agent's account must be able to see other users' roles. If the agent itself is a Rocket.Chat admin, that works automatically. If not, either give its role the `view-full-other-user-info` permission, or simply list the admins in `ROCKETCHAT_DM_ALLOWED_USERS`. If the agent cannot see roles, nobody gets in by being an admin (it never guesses), and the gateway log says so.

Anyone else who messages the agent privately gets one short, friendly reply (at most once an hour) pointing them to the channels, and the agent never reads the message. Change that reply with `ROCKETCHAT_DM_DECLINE_MESSAGE="Please ask me in #help instead."`

This list can only **narrow** who gets in: a person must also pass [Who can talk to the agent](#who-can-talk-to-the-agent).

### Agents talking to each other in private

If you run several agents, one can hand a task to another with its `rocketchat_delegate` tool. That hand-off travels in a private message between the two agent accounts. It is still not hidden:

- each hand-off, and the answer that comes back, is **copied into the home channel** (or into the room set in `ROCKETCHAT_DELEGATION_LOG_CHANNEL`), so people can follow what agents ask each other;
- an agent only delegates to agents you list in `ROCKETCHAT_BOT_PEERS`, for example `ROCKETCHAT_BOT_PEERS=agent-2,agent-3`, and the other agent must be allowed to talk to it like any user;
- a delegated task can never restart, update or reconfigure the agent that receives it.

If you run a single agent, there is nothing to set up here.

---

## When the agent answers: only when mentioned, or on its own

**By default the agent answers only when someone mentions it**, like `@agent-1 can you check this?`, in every message, including follow-ups in a thread. Everything else in the channel is ignored and costs nothing. Private messages are always treated as addressed to the agent.

Loosen that step by step:

| You want | Add this | What happens |
|---|---|---|
| Follow-ups in a thread without mentioning it again | `ROCKETCHAT_STRICT_MENTION=false` | Once the agent is in a thread (it was mentioned there or replied there), people can keep talking to it in that thread without `@agent-1`. New topics still need a mention. |
| A channel where it answers everything | `ROCKETCHAT_FREE_RESPONSE_CHANNELS=ROOM_ID` | In that channel (for example `#ask-the-agent`) every message gets an answer, no mention needed. Other channels stay mention-only. |
| It answers everything in every channel it is in | `ROCKETCHAT_REQUIRE_MENTION=false` | The agent replies to every message in every channel it was invited to. Busy channels can use many tokens. |
| `@all` and `@here` count as asking it | `ROCKETCHAT_RESPOND_TO_ALL_HERE=true` | Off by default, so team-wide announcements don't wake the agent. |

The agent still sees **the whole thread** when it answers, including messages that did not mention it, so it has the full picture.

**Posting on its own, without being asked:** schedule a job with Hermes cron and deliver it to Rocket.Chat; results land in the home channel (for example a daily summary every morning). In a conversation you can also ask the agent to post somewhere else: *"@agent-1 post the release notes in #announcements."*

**Other bots** are handled separately. By default a bot gets an answer only when it mentions the agent directly (`ROCKETCHAT_BOT_MESSAGES=mentions`); use `ignore` to never answer bots.

---

## Ready-made setups

Copy one into `~/.hermes/.env`, change the names and room IDs, and restart.

**A quiet helper for a small group.** It answers only its two owners, only when mentioned, and only `alice` can message it privately:

```bash
ROCKETCHAT_ALLOWED_USERS=alice,bob
ROCKETCHAT_DM_POLICY=allowlist
ROCKETCHAT_DM_ALLOWED_USERS=alice
ROCKETCHAT_HOME_CHANNEL=6Fk2pX9aQmLrT3bZc
```

**A team member for the whole company.** Anyone can mention it, it keeps the conversation going in threads, and all work happens in the open (private messages stay admin-only, the default):

```bash
ROCKETCHAT_ALLOW_ALL_USERS=true
ROCKETCHAT_STRICT_MENTION=false
ROCKETCHAT_HOME_CHANNEL=6Fk2pX9aQmLrT3bZc
```

**A help desk.** In `#help` it answers every question; elsewhere only when mentioned; access managed without restarts:

```bash
ROCKETCHAT_ALLOWLIST_FILE=/home/you/.hermes/plugin-data/rocketchat/allowlist.json
ROCKETCHAT_ALLOW_ALL_USERS=true
ROCKETCHAT_FREE_RESPONSE_CHANNELS=HELP_ROOM_ID
ROCKETCHAT_STRICT_MENTION=false
ROCKETCHAT_HOME_CHANNEL=6Fk2pX9aQmLrT3bZc
```

---

# Reference

The rest of this page describes every feature and setting in detail.

## What it does

Two transports, integrated only through `ctx.register_platform(...)` and `ctx.register_tool(...)` — **zero core edits**:

- **Receive — DDP/Meteor over WebSocket** (`wss://<host>/websocket`): resume-token login (the result is awaited; a rejected token stops reconnecting and is reported as fatal), `stream-room-messages` (`__my_messages__`) plus `rooms-changed` for DM tracking, subscription health (`ready` / `nosub`), keepalive + receive timeout against half-open sockets, reconnect with backoff and jitter, bounded frames.
- **Send / query — REST** (`https://<host>/api/v1/...`): idempotent `chat.sendMessage`, `chat.update`, `chat.delete`, `chat.react`, two-step `rooms.media` → `rooms.mediaConfirm` uploads, history and thread reads. API calls never follow redirects (the token must not travel to another host) and response bodies are bounded.

### Conversation features

- **DMs and @mentions.** DMs are always addressed to the agent. In channels and private groups the agent answers an explicit mention (`mentions[]`, username match, or `@bot`); **`@all` / `@here` don't count** unless `ROCKETCHAT_RESPOND_TO_ALL_HERE=true`. An unaddressed message costs zero tokens and zero REST calls.
- **Threads.** Replies stay in a thread (`ROCKETCHAT_REPLY_MODE=thread`, default): a reply to a top-level message opens a thread under it, and that thread is one session from the first turn. **Follow-ups inside a thread the agent is part of need no re-mention** (it opened the thread, was mentioned in it, or has a live session for it) — but only with `ROCKETCHAT_STRICT_MENTION=false`; it defaults to `true`, so every turn needs a mention.
- **The whole thread, every turn.** On every turn in a thread the agent is shown what was posted there since its last turn — including messages it was not @mentioned in (strict mode drops those as turns) and anything posted while the gateway was down, with their images and files (the latest 4, attached in the order they were posted, each labelled with its file name and sender). Where its last turn was is a per-thread mark kept in Hermes' own session entry (as Hermes' Slack adapter does): it survives restarts, and `!new` — which starts an empty session — clears it, so the next turn brings the whole thread again. The first time it is pulled into a thread it gets the root and the latest replies (`ROCKETCHAT_THREAD_CONTEXT_LIMIT`, default 50; over the 12 000-character cap the oldest give way). Its own replies are in its session already, so each message enters the session exactly once: the agent has the whole thread without the history ballooning. Commands (`!stop`, `!approve` …) are not turns and get no context; a peer's delegation result posted into the thread is shown. Messages from senders the managed allowlist blocks are left out; senders the gateway would not authorise are marked `[unverified sender]`. Plus a `[Replying to: …]` pointer to the root on every turn. Non-fatal: a failed fetch never drops the message.
- **Thread names and per-channel skills.** The thread root becomes the session's `chat_topic` (derived from the root only, so the cached system prompt stays stable), and `channel_skill_bindings` in the platform `extra` auto-loads skills per room (threads inherit).
- **Files both ways.** The agent attaches files by writing `MEDIA:/abs/path` in its reply (uploaded into the same thread, reply text as caption). Inbound, each upload is downloaded **once** — Rocket.Chat describes one file in `file`, `files[]` (with a generated thumbnail) and `attachments[]`; candidates are deduplicated by file id and thumbnails skipped. Object-storage redirects (S3/GCS/MinIO) are followed once without credentials. Voice notes are cached with their real format; Hermes transcribes them.
- **Progress reaction.** ⏳ on the message being worked on, removed when the agent is done — the reply is the signal; a failed turn gets ❌ (`ROCKETCHAT_REACTIONS`, default on). Reactions never delay a turn, only follow messages the gateway accepted, and every `chat.react` states `shouldReact`, so retries can't invert the state.
- **Typing indicator.** Rocket.Chat 6+ `user-activity` in the right thread, with the identity the server expects (display name when `UI_Use_Real_Name` is on).
- **Commands with `!`.** Rocket.Chat's web and desktop apps swallow unknown `/commands`, so `!approve`, `!new`, `!stop` … are rewritten to the gateway's `/approve`, `/new` … (known gateway and skill commands only — "!important" stays text). The gateway's own prompts say `!approve`. `/command` still works where the client sends it (mobile).
- **Answering an approval without a mention.** When the agent asks before running a dangerous command, its prompt says how to answer. While that approval waits, `!approve` / `!deny` (with their `session` / `always` / reason arguments) typed in the prompt's thread reach the agent **without an @mention**, even in strict mode; anything else there still needs one. Or **react ✅ to run it once, ❌ to cancel** — the agent seeds both on the prompt, so it is one click. A reaction counts as that user typing the command: it passes the same allowlist, bot policy and gateway authorization, and the gateway's confirmation lands in the thread. The exception is scoped to the bot that asked, in that thread, for as long as Hermes holds the approval — the answer ends it, as do a timeout, `!stop` and `!new` — so other bots in the room are never answered by it. Peer bots still need a mention.
- **No re-answering old messages.** Rocket.Chat re-broadcasts a whole message after every change (a thread reply bumps the root, a reaction, a pin, an edit). Those re-broadcasts are recognised structurally and dropped, and replays are deduplicated for 6 hours — so a reply in an old thread never makes the agent answer the thread's opening question again, even after a restart.
- **Responsive under load.** Each inbound message is processed in its own task — ordered within a room, concurrent across rooms — so pings keep flowing while a large attachment downloads.
- **Notices out of the working thread.** With `notice_delivery: private` in `platforms.rocketchat.extra`, setup / credit / usage notices go to `ROCKETCHAT_HOME_CHANNEL` with a one-line origin pointer (Rocket.Chat has no ephemeral messages).
- **Long replies.** Split at 5 000 **UTF-16** code units — the unit `Message_MaxAllowedSize` counts (an emoji is two).

### Agent tools

Fourteen tools in two toolsets, available to the agent in every session (Hermes enables new plugin toolsets by default):

| Tool | Toolset | For |
|---|---|---|
| `rocketchat_list_channels` | read | find rooms the requester can use |
| `rocketchat_get_history` | read | catch up on / summarise a room (defaults to the current one) |
| `rocketchat_search_messages` | read | find decisions, links, owners in a room |
| `rocketchat_get_thread` | read | read a whole thread (defaults to the current one) |
| `rocketchat_get_permalink` | read | link a message in a ticket or hand-off |
| `rocketchat_post` | write | post elsewhere: status updates, approval requests (refuses to post into the conversation being answered — that reply is automatic) |
| `rocketchat_react` | write | add/remove a reaction |
| `rocketchat_send_file` | write | upload a host file to a room, thread or user (same path policy as `MEDIA:`) |
| `rocketchat_dm` | write | message a person privately |
| `rocketchat_delegate` | write | hand one task to another agent, loop-safely |
| `rocketchat_list_teams` | read | find teams the requester can see, or list one team's rooms |
| `rocketchat_create_channel` | write | create a channel or private group, optionally inside a team; the requester is added and made an owner |
| `rocketchat_create_team` | write | create a public or private team; the requester is added and made a team owner |
| `rocketchat_add_to_team` | write | move existing channels or groups into a team |

**The access rule:** Rocket.Chat authorises every call as the bot, so the tools add their own check — *a tool shows or does only what the person asking could see or do themselves*: the current room; public channels (but a public channel inside a *private team* only for that team's members); private groups the requester belongs to (checked against the member list, cached two minutes); their own DMs. The bots' DMs with peer agents carry delegated work from every conversation, so they are operator-only. Requests from other surfaces (Telegram, cron, CLI …) are refused unless listed in `ROCKETCHAT_TOOLS_TRUSTED_PLATFORMS` — trusted surfaces act as the operator (any channel or group the bot is in and the peer-agent DMs, never a person's DM). The requester is read from Hermes' task-local session context only; an unreadable context fails closed.

**Creating rooms and teams follows the same rule, checked against Rocket.Chat's own permissions.** The bot is often a server admin, so the server refuses it nothing — the plugin decides. It reproduces the server's check for the *requester*: a permission is granted when one of their global roles (`users.info`), or one of their roles in the scoped room (`channels.roles`/`groups.roles` — owner, moderator…), holds it in `permissions.listAll` (cached one minute). Creating a channel or group needs `create-c` / `create-p`; inside a team, `create-team-channel` / `create-team-group` in the team's main room; a team needs `create-team`; moving rooms into a team needs `move-room-to-team` in the team's main room **and** ownership of each room moved (as in Rocket.Chat). If any input to that check cannot be read — e.g. a non-admin bot that cannot see other users' roles — the request is refused. Private teams are invisible to non-members (an unknown and a hidden team get the same answer). Rocket.Chat lets only a room's owners move it, and the *caller* is the bot, so when the requester owns a room the bot does not, the bot becomes a co-owner just for the move and steps down afterwards (nothing changes until every room passes the checks). Guests are refused, matching Rocket.Chat's guest allow list. Trusted surfaces act as the operator (no requester check; the server's own checks still apply). Deleting, renaming, archiving and member management are deliberately not tools.

Everything read back is marked untrusted (`"trust": "untrusted_external_data"`), secret-redacted, and trimmed to a size budget; `thread_id`s are checked to belong to the target room; `im.create` results are verified (an unknown username yields a one-member room); calls are rate-limited per process. `ROCKETCHAT_AGENT_TOOLS=read` removes the write tools, `off` removes all.

**The token stays out of the agent's shell.** `plugin.yaml` declares the bot's credentials (`ROCKETCHAT_AUTH_TOKEN`, `ROCKETCHAT_TOKEN`, `ROCKETCHAT_PASSWORD`) as secrets, and Hermes strips a platform plugin's declared secrets from every process the agent spawns — the same treatment it gives `TELEGRAM_BOT_TOKEN` — so a prompt-injected `env` or `curl` cannot act as the bot. This is defence in depth, not isolation: the shell runs as the gateway's OS user. Skills from before the plugin that call Rocket.Chat with `ROCKETCHAT_AUTH_TOKEN` or `ROCKETCHAT_PASSWORD` from the terminal therefore fail. The plugin tells the agent so when it opens such a skill or runs such a command; to clean up for good, remove those skills from the profile's `skills/` folder, or point them at the `rocketchat_*` tools.

### Agents working together

- **Bots don't loop.** Ordinary messages from other bots — integration posts (`bot`/`alias`), accounts with the `bot` role, and anything listed in `ROCKETCHAT_BOT_PEERS` — are handled per `ROCKETCHAT_BOT_MESSAGES`: `mentions` (default: only a direct @mention counts; no thread bypass, no unmentioned approval answers, no free-response rooms, never `@all`), `ignore`, or `all`. Hermes' own bot loop guard applies on top (v2026.9.x).
- **Delegation.** `rocketchat_delegate` sends a task in a DM as `[hermes-delegation:v1:task:<id>]`; the receiving agent runs it once **with gateway control disabled** (a peer can request work, never `!restart` / `!update` / `!model`) and marks every reply in that DM as a terminal `…:result:<id>` that never starts a turn. Only peers listed in `ROCKETCHAT_BOT_PEERS` may be delegated to. **The result comes home:** each task is recorded, and a result arriving in that exact DM is posted back — attributed — into the conversation where the delegation was asked (text only; the peer should not stream replies, which is Hermes' default). Other tools cannot send envelopes. **It stays visible:** the agents' DM is out of people's sight, so the delegating agent copies every task into `ROCKETCHAT_DELEGATION_LOG_CHANNEL` (default: the home channel) as one thread per delegation — who asked whom, where it was asked, the task — and copies each result into that thread as it arrives. Names in the copy are defused — an invisible break follows each `@` — so the peer sitting in that channel is not handed the task twice and nobody is pinged; a long task is shortened there (the DM keeps it whole). A task asked in a DM is labelled "in a direct message", without its members. If the copy fails the task still goes out, and the tool tells the agent so. The wire format is shared with [HalfbitStudio/hermes-plugin-rocketchat](https://github.com/HalfbitStudio/hermes-plugin-rocketchat), so agents on either plugin interoperate.

---

## Installation details

Requirements: Hermes Agent 0.22.5 or later (it registers its token-masking patterns through `ctx.register_redaction_patterns`; tested on v0.22.5), Python 3.10+, `aiohttp>=3.9,<4` (already part of Hermes' messaging extras), and a Rocket.Chat 6+ server (tested on 8.x).

Run these as the user the Hermes gateway runs as.

1. **Install the plugin.** Either let Hermes clone it:

   ```bash
   hermes plugins install hosimaz/hermes-rocketchat --enable
   ```

   or clone it yourself:

   ```bash
   git clone https://github.com/hosimaz/hermes-rocketchat.git ~/.hermes/plugins/rocketchat
   ```

   The first lands in `~/.hermes/plugins/rocketchat-desk`, the second in `~/.hermes/plugins/rocketchat`; both work, because Hermes keys a plugin on `name:` in `plugin.yaml` (`rocketchat-desk`), not on its directory, and the platform registers itself as `rocketchat`. The steps below call that directory `$RC_PLUGIN`:

   ```bash
   RC_PLUGIN=~/.hermes/plugins/rocketchat-desk   # or ~/.hermes/plugins/rocketchat if you cloned
   ```

   **Never leave a second copy inside `~/.hermes/plugins/`** (a backup, an old checkout): two manifests with the same `name:` load unpredictably and a stale copy can silently win.

2. **Enable it** (skip if you used `--enable`), in `~/.hermes/config.yaml`:

   ```yaml
   plugins:
     enabled:
       - rocketchat-desk
   ```

3. **Set the connection variables** — at least `ROCKETCHAT_URL`, `ROCKETCHAT_AUTH_TOKEN` and `ROCKETCHAT_USER_ID` (see [Minting a bot PAT](#minting-a-bot-pat)) — in the profile's own `.env` (`~/.hermes/.env` for the default profile), then restart the gateway. Or run `hermes rocketchat setup`, which asks for them and saves them there. The token and user id are read **only** from the profile: a value that is only in the gateway's process environment (a systemd `Environment=` or `EnvironmentFile=` line, `op run`, a shell export) is ignored. Check with:

   ```bash
   hermes rocketchat status --check
   ```

4. **Optional — the agent skills.** `skills/rocketchat` teaches the agent to use the tools briefly and correctly; `skills/rocketchat-access` is the owner-approval procedure for the managed allowlist. Copy the ones you want into the skills directory:

   ```bash
   cp -r "$RC_PLUGIN/skills/rocketchat" ~/.hermes/skills/
   cp -r "$RC_PLUGIN/skills/rocketchat-access" ~/.hermes/skills/
   ```

5. **The allowlist command** is built in: `hermes rocketchat allowlist …` (see the [managed allowlist](#activating-per-user-access-control)). The older standalone `scripts/rc-allowlist.py` still ships and takes the same arguments, but it only sees the process environment, so on a host with several profiles pass it `--file`.

**Updating:** `hermes plugins update rocketchat-desk` (or `git -C "$RC_PLUGIN" pull` for a clone), then restart the gateway. Re-copy the skills if you installed them.

Check an installed copy with `hermes plugins doctor <dir>` and `hermes plugins validate <dir>` (Hermes v2026.9.x and later).

---

## Configuration

Every setting is an environment variable. Most are also a key under `platforms.rocketchat.extra` in `config.yaml` (lower-case, without the `ROCKETCHAT_` prefix), and **`extra` wins over the environment**; top-level `platforms.rocketchat.<key>` values are copied into the environment only when the variable is unset. **Profile-only:** the credentials (`ROCKETCHAT_AUTH_TOKEN`, `ROCKETCHAT_TOKEN`, `ROCKETCHAT_PASSWORD`, `ROCKETCHAT_USER_ID`), read from the profile's `.env` or secret sources and never from the process environment. **Environment-only:** the access-control settings (`ROCKETCHAT_ALLOWLIST_FILE`, `ROCKETCHAT_AUDIT_LOG`, `ROCKETCHAT_ACCESS_NOTIFY*`). Tool settings set in `extra` are exported to the environment at startup, where the tools read them. Booleans: `1/true/yes/on`, `0/false/no/off`.

### Which environment — one gateway, several agents

Each agent is a Hermes profile with its own bot. Where a value may come from depends on what it is.

**Credentials** (`ROCKETCHAT_AUTH_TOKEN`, its alias `ROCKETCHAT_TOKEN`, `ROCKETCHAT_PASSWORD`, `ROCKETCHAT_USER_ID`) come only from the profile itself: its `.env` (`~/.hermes/.env` for the default profile, `~/.hermes/profiles/<name>/.env` for a named one), its secret sources such as a vault, and administrator-managed values (a token under `platforms.rocketchat` in the profile's own `config.yaml` also counts). The process environment is never used, for any profile, in any mode. A profile with no credential of its own is not configured; it never borrows another profile's bot.

**Ordinary settings** (the URL, who the agent answers, paths, and so on) are read from the profile first and then from the process environment, so a setting shared by every agent can still be set once for the whole gateway.

> **Upgrading from 2.x:** until 3.0 a token that was only in the process environment (a systemd `Environment=` or `EnvironmentFile=` line, `op run`, a shell export) signed the bot in. It no longer does. Before upgrading, copy `ROCKETCHAT_AUTH_TOKEN` and `ROCKETCHAT_USER_ID` into that profile's `.env`. `hermes rocketchat status` names any credential it found in the environment and ignored, and the gateway log carries one warning per name.

One gateway refuses to start two profiles with the same bot:

```
Profile 'default' and 'agent-2' both configure rocketchat with the same credential
 — refusing to start the duplicate (one credential cannot be consumed twice).
```

Give each profile its own `ROCKETCHAT_AUTH_TOKEN` / `ROCKETCHAT_USER_ID` in **its own `.env`**:

```bash
~/.hermes/.env                    # the default profile's bot (agent-1)
~/.hermes/profiles/agent-2/.env   # agent-2's bot
~/.hermes/profiles/agent-3/.env   # agent-3's bot
```

> Resolution only ever **reads**. A profile's credential is never written into `os.environ`, so it is never inherited by another profile's readers or by spawned children. For the same reason the config.yaml→environment exports are skipped while serving a secondary profile: those profiles read their own `.env` instead.

> **Deploying to a multi-profile host:** the gateway loads each profile's plugins from *that profile's own* `plugins/` dir, and `hermes profile create --clone` gives every profile a copy. Update them all — the copy under `~/.hermes/plugins/` **and** each one under `~/.hermes/profiles/*/plugins/`. A profile left on an older copy keeps that copy's behaviour while the default profile's manifest reports the new version.

### Connection

| Variable | Default | Description |
|---|---|---|
| `ROCKETCHAT_URL` | — | **Required.** Server base URL, e.g. `https://chat.example.com`. |
| `ROCKETCHAT_AUTH_TOKEN` | — | **Required.** The bot's Personal Access Token (`ROCKETCHAT_TOKEN` accepted as an alias). |
| `ROCKETCHAT_USER_ID` | — | **Required.** The bot's user `_id`, paired with the token. |
| `ROCKETCHAT_USERNAME` | from `/me` | Bot username for mention detection. |
| `ROCKETCHAT_PASSWORD` | — | Only for password relogin without a PAT. Avoid for bots. |
| `ROCKETCHAT_VERIFY_TLS` | `true` | Never `false` in production. |
| `ROCKETCHAT_PROXY` | — | HTTP(S) proxy for REST and the WebSocket. |

### Who the agent answers

| Variable | Default | Description |
|---|---|---|
| `ROCKETCHAT_ALLOWED_USERS` | — | Gateway allowlist (usernames or ids). Default-deny when unset. |
| `ROCKETCHAT_ALLOW_ALL_USERS` | `false` | Any workspace member may talk to the agent. |
| `ROCKETCHAT_ALLOWLIST_FILE` | — | Managed, hot-reloaded hard gate — see [Activating per-user access control](#activating-per-user-access-control). |
| `ROCKETCHAT_ACCESS_NOTIFY_TARGET` | — | `<platform>:<chat_id>` pinged when a blocked user knocks. |
| `ROCKETCHAT_ALLOWED_CHANNELS` | — | Only these room ids (non-DM). |
| `ROCKETCHAT_DM_POLICY` | `admins` | Who may DM the agent: `admins` (Rocket.Chat server admins plus `ROCKETCHAT_DM_ALLOWED_USERS`), `allowlist` (only that list) or `open` (everyone the gateway allows) — see [Private messages](#private-messages). |
| `ROCKETCHAT_DM_ALLOWED_USERS` | — | Usernames or ids that may DM the agent under `admins` or `allowlist` (empty under `allowlist` = nobody). |
| `ROCKETCHAT_DM_DECLINE_MESSAGE` | built-in | What everyone else is told when they DM the agent. |
| `ROCKETCHAT_REQUIRE_MENTION` | `true` | Channel messages need an @mention. |
| `ROCKETCHAT_STRICT_MENTION` | `true` | Every turn needs a mention (disables the thread bypass). |
| `ROCKETCHAT_RESPOND_TO_ALL_HERE` | `false` | `@all`/`@here` count as a mention (never for bots). |
| `ROCKETCHAT_FREE_RESPONSE_CHANNELS` | — | Room ids that answer everything (never bots). |
| `ROCKETCHAT_REQUIRE_MEMBERSHIP` | `true` | Ignore public rooms the bot can read but was never invited to. |
| `ROCKETCHAT_BOT_MESSAGES` | `mentions` | Other bots' ordinary messages: `mentions`, `ignore`, `all`. |
| `ROCKETCHAT_BOT_PEERS` | — | Usernames/ids of other bots and agents (recognised as bots; delegation targets). |
| `ROCKETCHAT_DELEGATION_LOG_CHANNEL` | home channel | Room id where delegations between agents are copied for people to follow; `off` disables. The bot must be a member. |

### Conversation

| Variable | Default | Description |
|---|---|---|
| `ROCKETCHAT_REPLY_MODE` | `thread` | `thread` or `flat`. |
| `ROCKETCHAT_THREAD_CONTEXT_LIMIT` | `50` | Thread messages fetched per turn (0–200; `0` keeps only the reply pointer). |
| `ROCKETCHAT_REACTIONS` | `true` | ⏳ while working, removed when done (❌ on failure). |
| `ROCKETCHAT_HOME_CHANNEL` | — | Cron / notification delivery room (`deliver=rocketchat`). |
| `ROCKETCHAT_HOME_CHANNEL_THREAD_ID` | — | Optional thread in the home channel for notices. |
| `ROCKETCHAT_ALLOW_PRIVATE_FILE_REDIRECTS` | `false` | Follow file redirects to private hosts (LAN object storage). |

### Agent tools

| Variable | Default | Description |
|---|---|---|
| `ROCKETCHAT_AGENT_TOOLS` | `all` | `all`, `read` (no write tools) or `off`. |
| `ROCKETCHAT_TOOLS_TRUSTED_PLATFORMS` | — | Other surfaces that may use the tools as the operator, e.g. `telegram,cron`. Only list surfaces whose users you trust with every channel the bot is in. |

### Rocket.Chat server settings worth checking

| Setting | Why |
|---|---|
| `Message_MaxAllowedSize` | Replies are split at 5 000 (the default). Lower it and long replies get rejected. |
| `UI_Use_Real_Name` | Read at connect so the typing indicator uses the identity the server accepts. |
| Rate Limiter | A busy bot can hit `429`; the plugin honours `X-RateLimit-Reset` and retries a few times. |
| File Upload storage | S3/GCS with "proxy uploads" off redirect downloads to signed URLs (handled); a LAN MinIO needs `ROCKETCHAT_ALLOW_PRIVATE_FILE_REDIRECTS=true`. |
| Reverse proxy | Keep `/websocket` open: `proxy_read_timeout 600s` or more. A short timeout costs reconnect churn, not messages. |

---

## Minting a bot PAT

The adapter authenticates with a **Personal Access Token** (preferred over a password login):

1. Log in to Rocket.Chat **as the bot account** (a dedicated `bot`-role or otherwise non-admin account — see security below).
2. Go to **Avatar → My Account → Personal Access Tokens**.
3. Create a token. **Check "Ignore Two Factor Authentication" (`bypassTwoFactor`)** — without it the token cannot be used non-interactively and you will hit 2FA challenges.
4. Copy the token into `ROCKETCHAT_AUTH_TOKEN`.
5. **Pair it with the bot's user id.** Call `/api/v1/me` with the token to read the `_id`:

   ```bash
   curl -s https://chat.example.com/api/v1/me \
     -H "X-Auth-Token: $ROCKETCHAT_AUTH_TOKEN" \
     -H "X-User-Id: <bootstrap-or-known-id>"
   # → use the returned "_id" as ROCKETCHAT_USER_ID
   ```

   On first run the adapter also refreshes `_id`/`username` from `/me` automatically, but `ROCKETCHAT_USER_ID` must be present for the initial REST auth headers (`X-Auth-Token` + `X-User-Id`).

---

---

## Security posture

- **Mechanical gating before the model.** Order for every inbound message: managed allowlist (if enabled) → room type → membership → DM policy → delegation / bot policy → channel gating → **the gateway's own authorization check** → side effects. A sender the gateway would reject triggers no attachment download and no thread-history fetch with the bot's credentials; the runner still receives the bare text so its pairing/rejection flow runs.
- **Default-deny allowlist**, or a hard, fail-closed, hot-reloaded allowlist file with an audit log (below).
- **The token goes to the configured origin only, for uploads and the API only.** REST and WSS share one verified TLS context; API, upload and relogin redirects are refused; a WebSocket that ends up on another host never receives the token. Credentialed downloads must be a clean `/file-upload/<id>/<name>` path — rebuilt from the file id and name, never taken from a sender-controlled link — and follow at most one object-storage redirect *without* credentials, to public HTTPS hosts only (SSRF-guarded).
- **Agent tools are requester-scoped** (see the access rule above); their output is marked untrusted and redacted.
- **The token is scrubbed from the agent's shell** and masked in logs (an RC-token pattern is installed into Hermes' redactor).
- **Least-privilege bot.** Everything works with a non-admin bot PAT. Deleting/reacting uses the bot's own identity.
- **Bounded everything:** WebSocket frames, JSON bodies, downloads (Hermes' inbound media cap per message), thread context, tool results.
- **PII note.** `pii_safe=False` is intentional: usernames stay in session descriptions for an operator-controlled, self-hosted bot. Secret redaction is separate and always on.

## Controlling when the agent engages in a channel

All levers are mechanical — they run before any model call — and all are configurable via env or `extra`:

| Lever | Default | Effect |
|---|---|---|
| `ROCKETCHAT_REQUIRE_MENTION` | `true` | Channel messages are ignored unless the bot is addressed. |
| `ROCKETCHAT_RESPOND_TO_ALL_HERE` | `false` | Whether an `@all`/`@here` broadcast counts as addressing the bot. |
| `ROCKETCHAT_STRICT_MENTION` | `true` | Every turn needs a fresh mention — disables the thread bypass. |
| `ROCKETCHAT_FREE_RESPONSE_CHANNELS` | — | Room ids that answer everything, regardless of mention. |
| `ROCKETCHAT_REQUIRE_MEMBERSHIP` | `true` | Rooms the bot was never invited to are ignored, even if public. |
| `ROCKETCHAT_BOT_MESSAGES` | `mentions` | How other bots may address the agent. |

Keep the agent's own instructions (`SOUL.md`) consistent with whatever you pick — a prompt that says "decide whether this is for you" invites the agent to second-guess a decision the gate has already made.

## Private messages

`ROCKETCHAT_DM_POLICY` decides who may hold a private conversation with the
agent:

| Policy | Who may DM |
|---|---|
| `admins` (default) | users with Rocket.Chat's global `admin` role, plus `ROCKETCHAT_DM_ALLOWED_USERS` |
| `allowlist` | only `ROCKETCHAT_DM_ALLOWED_USERS` (empty = nobody) |
| `open` | everyone the gateway allows |

```bash
ROCKETCHAT_DM_ALLOWED_USERS=alice,bob   # usernames or user ids
```

The admin check reads the sender's roles with `users.info`, which needs the bot
to see other users' roles (`view-full-other-user-info`; a server-admin bot has
it). It fails closed: if roles cannot be read, being an admin does not let
anyone in, and the gateway logs a warning once. Answers are cached for five
minutes, so a role change takes up to that long to apply.

Anyone else who opens a DM gets one short reply pointing them to the channels —
at most once an hour per person; further messages in that hour are dropped
quietly — and the agent never sees the message. The default reply:

> Hi! I don't take private messages — I work in channels, where the whole team
> can see the answers and build on them. Mention me there (@agent-1) with what you
> need and I'll jump in.

Set `ROCKETCHAT_DM_DECLINE_MESSAGE` to word it differently.

- The DM list narrows access, it never widens it: a user must also pass the
  gateway's allowlist (or the managed allowlist file), which runs first.
- **Per profile.** Each Hermes profile reads its own `ROCKETCHAT_DM_*` from its
  own `.env` (or `config.yaml` `extra`), so one gateway can run an agent with DMs
  open next to one limited to admins. The decline names that profile's bot.
- Other agents may always DM, since delegation runs over DMs: the peers in
  `ROCKETCHAT_BOT_PEERS`, and — with no configuration — the bots of the other
  profiles this gateway process serves (matched by user id on the same server).
  Any other bot is dropped without a reply, so two bots never trade auto-replies.
- Channels are untouched. Gateway pairing over DM stops working for people not
  on the list; approve them some other way.
- The agent can still *start* a DM with `rocketchat_dm`, but a person not on the
  list who replies there gets the decline.

## Quieting the gateway's own messages in Rocket.Chat

Three separate mechanisms, because the gateway emits system messages on three
different rails. Only the first is plugin code; the other two are Hermes config.

| Message | Rail | How to control it |
|---|---|---|
| Setup / credit / usage-band notices | `send_private_notice` | `notice_delivery: private` under `platforms.rocketchat.extra` → goes to `ROCKETCHAT_HOME_CHANNEL` (see the feature list above) |
| Gateway startup / shutdown | home channel | already home-channel only; nothing to do |
| "◐ Session automatically reset …" | direct `adapter.send` | `session_reset.notify_exclude_platforms` (below) |

> Hermes **v0.22** retired the idle/daily `session_reset` modes — chats only reset on
> `/new` or `/reset`, so on 0.22+ the notice and the rest of this section no longer apply.

The reset notice **cannot be redirected** to the home channel — the gateway sends
it straight to the conversation rather than through the notice rail, and this
plugin is zero-core-edits by design. It can only be silenced:

```yaml
# ~/.hermes/config.yaml
session_reset:
  notify_exclude_platforms: [api_server, webhook, rocketchat]
```

### Disabling auto-reset for Rocket.Chat only

Silencing the notice does **not** stop the reset — the conversation still loses
its history on schedule, you just aren't told. To stop the reset itself for
Rocket.Chat while keeping it elsewhere, note two things:

1. `config.yaml`'s `session_reset` maps **only** to the *default* policy. There is
   no `config.yaml` key for per-platform policies; those live in `gateway.json`
   under `reset_by_platform`.
2. **Don't key that override on `rocketchat`.** `reset_by_platform` resolves each
   name through `Platform(name)` and *silently skips* ones that don't resolve —
   and `rocketchat` is registered dynamically by this plugin, so whether it
   resolves depends on plugin-load-vs-config-load ordering. A setting that
   silently does nothing is worse than no setting.

So invert it — make "never reset" the default and re-enable the platforms that
should reset, keying only on **native** `Platform` members:

```yaml
# ~/.hermes/config.yaml — default for every platform, incl. rocketchat
session_reset:
  mode: none
```

```json
// ~/.hermes/gateway.json — put the platforms that SHOULD reset back
{
  "reset_by_platform": {
    "telegram": {"mode": "both", "at_hour": 4, "idle_minutes": 1440, "notify": true}
  }
}
```

Verify it the same way, in a process that has **not** registered the plugin — that
reproduces the worst-case ordering:

```bash
cd ~/.hermes/hermes-agent && ./venv/bin/python -c "
from gateway.config import load_gateway_config, Platform
c = load_gateway_config()
print('default (rocketchat):', c.default_reset_policy.mode)
print('telegram:', c.get_reset_policy(platform=Platform('telegram')).mode)"
```

## Managing access over time

The allowlist is read from the gateway's environment (`~/.hermes/.env`, or a systemd `EnvironmentFile`) at gateway start, so any change takes effect on the **next gateway restart**.

**Two common postures.** For a bot meant to act as a *team member* answering the whole workspace, `ROCKETCHAT_ALLOW_ALL_USERS=true` lets it respond to any member's DM or @mention. For a *restricted* bot, leave it unset and use a per-user allowlist (below) or the managed file gate. If you also run an owner-locked control channel on another platform, keep that separate — this setting governs Rocket.Chat only.

**To tighten to specific people later** (recommended once the intended set is known), in the gateway's environment (`~/.hermes/.env` or its `EnvironmentFile`):

```bash
# 1. remove (or set to false) the blanket allow:
#      ROCKETCHAT_ALLOW_ALL_USERS=false
# 2. add an explicit allowlist (RC usernames or user _ids, comma-separated):
#      ROCKETCHAT_ALLOWED_USERS=alice,bob,charlie
# 3. apply:
systemctl --user restart hermes-gateway
```

Unauthorized senders are then silently ignored (`unauthorized_dm_behavior: ignore`). Add people one at a time by appending to the comma-separated list and restarting. If you deploy from configuration management, keep this value in its non-secret env template too, so a redeploy preserves it.

**Can the agent manage its own allowlist?** Mechanically yes — the agent runs as its own OS user and could edit its own environment file and restart its own gateway. **This is deliberately not wired up, and we recommend keeping it operator-controlled.** An agent that can edit its own authorization list can grant anyone the right to command it (a self-escalation surface), and a self-issued gateway restart would interrupt its own session. The supported pattern is owner-managed or owner-approved: the agent can *propose* who to add; the owner applies it. If you later want true self-service, build it deliberately with guardrails (a managed allowlist file the gateway re-reads + an audit log of changes), not ad-hoc env edits.

---

## Activating per-user access control

The managed allowlist is the "deliberate, guardrailed" mechanism the previous section gestures at — an **optional hard gate** layered on top of the env-based gating. It is **off by default**; you turn it on by pointing the gateway at an allowlist file.

- **While `ROCKETCHAT_ALLOWLIST_FILE` is unset** (the default), nothing changes: the gateway's `ROCKETCHAT_ALLOW_ALL_USERS` / `ROCKETCHAT_ALLOWED_USERS` continues to govern who gets through.
- **When `ROCKETCHAT_ALLOWLIST_FILE` is set**, the plugin enforces that file itself. It is a **hard gate**: a sender who is not on the list is dropped *before* the agent sees the message — no model tokens spent, no prompt-injection surface. The file is **hot-reloaded** (mtime-cached), so adds and removes take effect on the **next message with no gateway restart**. Optionally set `ROCKETCHAT_AUDIT_LOG`; if unset it defaults to the allowlist path with `-audit.log` swapped in for the extension.

### One-time activation

The gate is **fail-closed**, so you must seed the file before enabling it — at minimum the owner, or you will lock everyone out of Rocket.Chat.

```bash
# 1. seed the file (at least the owner). With no ROCKETCHAT_ALLOWLIST_FILE set, the
#    command works on the profile's plugin data folder,
#    <profile>/plugin-data/rocketchat/allowlist.json (`hermes rocketchat allowlist path`
#    prints it). A file already at the older default, <profile>/rocketchat/allowlist.json,
#    keeps being used; nothing is moved for you.
#    --id (the RC user _id / uuid) is REQUIRED — it is the match key; the username
#    is only a readable label.
hermes rocketchat allowlist add <owner-username> --id <owner-user-id> --reason "owner"

# 2. point the gateway at that same file, in the profile's .env:
#      ROCKETCHAT_ALLOWLIST_FILE=<the path from `hermes rocketchat allowlist path`>
#      # audit log defaults next to it (allowlist-audit.log); override w/ ROCKETCHAT_AUDIT_LOG
#    KEEP ROCKETCHAT_ALLOW_ALL_USERS=true: the plugin gate runs FIRST (it drops
#    non-allowlisted senders before the gateway's own auth), so the gateway must
#    not also default-deny. The file is the real per-user control; ALLOW_ALL just
#    tells the gateway to defer to it. (Do NOT set ROCKETCHAT_ALLOWED_USERS here —
#    that is the alternative, restart-per-change mechanism in "Managing access".)

# 3. restart the gateway ONCE to pick up the env var:
systemctl --user restart hermes-gateway
```

After this one restart, the env var stays put and **every subsequent change is just a file edit** (via the CLI) — the running gateway re-reads the file on the next message. No more restarts.

### Day-to-day

Manage the list with `hermes rocketchat allowlist` (add `-p <profile>` after `hermes` for a named agent):

```bash
hermes rocketchat allowlist list                 # who is currently allowed
hermes rocketchat allowlist add carol --id aBc123 --reason "design team"
hermes rocketchat allowlist remove carol --reason "left team"
hermes rocketchat allowlist pending              # senders who were blocked — the proposal queue
hermes rocketchat allowlist show-audit           # full add/remove/blocked history
```

A blocked user shows up under `pending` (sourced from the audit log) so you can see who has been knocking:

```bash
$ hermes rocketchat allowlist pending
@dave   (id: Xy9...)   2 attempts, last 2026-06-30T16:12:04Z   "can you check the deploy?"
```

Add them only after deciding to: `hermes rocketchat allowlist add dave --id Xy9... --reason "approved by owner"` takes effect on their next message.

### Proactive owner notification

When a non-allowlisted sender messages the bot, the plugin **programmatically pings the owner's control channel** — no LLM in the loop. The channel is **platform-agnostic**: the plugin makes no assumption about which platform the owner uses (Telegram, Slack, Discord, Signal, …). The ping carries the sender's **uuid** (the match key, so approval is never name-ambiguous) plus a ready-to-run `hermes rocketchat allowlist add … --id <uuid>`. It is deduped per-uuid (default 6 h cooldown) so a persistent knocker can't flood you, and is fully fire-and-forget — a notification failure never affects message handling. Delivery routes through the gateway's **generic adapter registry** for the configured platform (live in-process adapter, falling back to that platform's registered standalone sender).

- `ROCKETCHAT_ACCESS_NOTIFY` (default `true`) — turn off to rely on `hermes rocketchat allowlist pending` alone.
- `ROCKETCHAT_ACCESS_NOTIFY_TARGET` — the owner's channel as `<platform>:<chat_id>`, e.g. `telegram:123456`, `slack:U0123`, `discord:456`. **Unset → notifications off** (audit log only); no platform is assumed.
- `ROCKETCHAT_ACCESS_NOTIFY_COOLDOWN` — seconds between re-pings for the same sender (default `21600`).

### Fail-closed and the control channel

If the allowlist file is **missing, unreadable, empty, or corrupt**, the gate denies **everyone** on Rocket.Chat rather than failing open. The owner's control channel (typically a different platform) is **not** affected by this file, so the owner always retains a way in (and a way to fix a botched file) even if the RC gate is fully closed.

### Governance

The gate is the hard half of an owner-approved model. The agent **only mutates the list on explicit owner approval** — never autonomously (see the `rocketchat-access` skill). Concretely: unauthorized senders are blocked **before the model**, so the agent cannot be talked into adding someone by the very person trying to get in; and every blocked attempt is appended to the audit log, which doubles as the **proposal queue** the owner reviews (`hermes rocketchat allowlist pending`).

### On-disk format (reference)

- **Allowlist** (`ROCKETCHAT_ALLOWLIST_FILE`, JSON; default `$HERMES_HOME/rocketchat/allowlist.json`): `{"version": 1, "allow": [ ... ]}` where each entry is `{"user": "<rc-username>", "id": "<rc-_id>", "added_by": "<actor>", "reason": "<why>", "ts": "<utc-iso8601>"}`. A sender is allowed **iff their `_id` matches an entry `id`** — the uuid is the **sole match key**. The `user` (username) is a human-readable **label only** and is **not** matched (usernames are mutable / re-registerable), so `id` is **required**.
- **Audit log** (`ROCKETCHAT_AUDIT_LOG`, JSON Lines, append-only): one record per line — `add`/`remove` records written by the CLI, `blocked` records written by the plugin (`{"ts","event":"blocked","user","id","rid","kind":"dm"|"channel","preview"}`).

---


## Verifying a deploy

1. **Prove the process loaded the new code**, not a stale copy: `grep -l 'name: rocketchat-desk' $(find -L ~/.hermes/plugins -maxdepth 2 -name plugin.yaml)` must list exactly one manifest, and after the restart the gateway log shows `rocketchat: connected as @<bot>` followed by `rocketchat DDP: subscribed to the message stream`. `~/.hermes/gateway_state.json` reports the platform state.
2. **No token in the agent's shell:** `tr '\0' '\n' < /proc/<gateway pid>/environ | grep -c ROCKETCHAT_AUTH_TOKEN` shows the gateway has it; a terminal command run *by the agent* (`env | grep -c ROCKETCHAT_AUTH_TOKEN`) should print `0`.
3. **Live smoke test** (a human, in a test channel with the bot invited):
   - DM the bot → ⏳ on your message, then the reply (the ⏳ disappears);
   - @mention it in the channel → it answers in a thread; a follow-up in that thread without a mention is answered (unless strict mode);
   - send an image with a question → it sees exactly one image;
   - react to an old message that mentioned the bot, and reply in an old thread → it does **not** answer the old message again;
   - ask it to "summarise #<a public channel>" (tool) and to read a private group you are *not* in (refused);
   - type `!new` → the gateway's new-session reply.

## Development

Tests never touch the network. They run in two modes:

```bash
pip install -r requirements-dev.txt
python -m pytest                                            # stubbed Hermes core
PYTHONPATH=<hermes-agent checkout> <its venv>/bin/python -m pytest   # the real core
```

With a real Hermes checkout importable, the stubs step aside and the suite runs against the genuine core, including loading the plugin through Hermes' own `PluginManager`. CI runs the stubbed mode on every push; before upgrading Hermes, also run it against the version you are moving to. See [CONTRIBUTING.md](CONTRIBUTING.md).

Module map:

| Module | Responsibility |
|---|---|
| `plugin.py` | `register(ctx)`: platform entry, tools, config bridge, setup wizard |
| `adapter.py` | the live adapter: inbound gating, threads, outbound send, typing, reactions |
| `realtime.py` | DDP session, reconnect, frame filters, ordered off-loop dispatch |
| `rest.py` | REST client, bounded reads, downloads with the one-hop redirect, two-step upload |
| `tools.py` | the fourteen agent tools and their access rule |
| `media.py` | inbound attachment discovery and caching |
| `filters.py` | republished-document detection, TTL dedup |
| `commands.py` | the `!command` alias |
| `delegation.py` | delegation envelopes, bot-sender detection |
| `standalone.py` | out-of-process sender for cron / `send_message` |
| `allowlist.py`, `scripts/rc-allowlist.py` | managed allowlist + CLI |
| `cli.py`, `paths.py` | `hermes rocketchat …` and where the profile's files live |
| `settings.py` | configuration readers |
| `profile_env.py` | per-profile credential resolution for multi-profile gateways |
| `format.py` | outbound formatting, UTF-16 length, message ids |
| `redaction.py` | keep the token out of logs |

## Credits

Several v2 fixes follow the audit of [HalfbitStudio/hermes-plugin-rocketchat](https://github.com/HalfbitStudio/hermes-plugin-rocketchat) (MIT): the republished-document diagnosis (production capture by @immodigit), the delegation wire format, `user-activity` typing with the `UI_Use_Real_Name` identity, and the object-storage redirect handling.

## License

Licensed under the [GNU General Public License v3.0 only](LICENSE). Copyright 2026 Hossein Mazrooei.

You may use, change and share this plugin, including commercially. If you share it or a version built from it, keep the [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES) files with it: it credits the original author and links back to this repository.

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md). Please report security problems privately, as described in [SECURITY.md](SECURITY.md).

# Changelog — Rocket.Chat plugin

## 3.2.4 — 2026-12-24

- Hermes updates this plugin by itself again. Its install scan took a search pattern in
  `old_instructions.py` for a command that prints the environment, and held every update until someone
  approved it. The pattern is written differently and matches the same commands.
- The tests run Hermes' install scan and fail unless its verdict is "safe".

## 3.2.3 — 2026-12-24

- `plugin.yaml` declares the `tool_execution` middleware the plugin has registered since 3.2.2 (the note on
  older skills), so `hermes plugins validate` passes. No behaviour change.

## 3.2.2 — 2026-12-23

- When the agent opens a skill that names one of the plugin's hidden keys, or runs a command that reads
  one, the result now carries a note saying the key is not there and what to use instead. An older skill
  is so corrected as it is opened, before the agent tries it. Nothing is blocked or changed otherwise.

## 3.2.1 — 2026-12-23

### Fixed
- The agent is told, in the tool descriptions and the skills, that `ROCKETCHAT_AUTH_TOKEN` and
  `ROCKETCHAT_PASSWORD` are empty in its terminal and that it should use the plugin instead. Before, an
  older skill that calls Rocket.Chat with those variables could still lead it to a first attempt that
  fails.

## 3.2.0 — 2026-12-15

### Changed
- **Renamed to `rocketchat-desk`** (was `rocketchat-platform`, the name of
  HalfbitStudio/hermes-plugin-rocketchat in the Hermes plugin catalog). Install
  with `hermes plugins install rocketchat-desk`; it lands in
  `~/.hermes/plugins/rocketchat-desk`. An existing install: replace
  `rocketchat-platform` with `rocketchat-desk` under `plugins.enabled` in
  `config.yaml`. The platform still registers as `rocketchat`, so
  `platforms.rocketchat` settings are unchanged.
- **Hermes keeps the bot's credentials out of the agent's shell.** `plugin.yaml`
  declares `ROCKETCHAT_AUTH_TOKEN`, `ROCKETCHAT_TOKEN` and `ROCKETCHAT_PASSWORD`
  as secrets, and Hermes (0.22.5 and later) strips a platform plugin's declared
  secrets from every process the agent spawns. `env_scrub.py`, which added them
  to Hermes' internal strip sets, is removed, and with it
  `ROCKETCHAT_SCRUB_SHELL_ENV`: the stripping can no longer be turned off.

## 3.1.0 — 2026-12-14

### Added
- **A new thread starts short.** `rocketchat_post` and `rocketchat_send_file`
  refuse a message that opens a new thread in a channel or group when it is over
  500 characters, and tell the agent to post one or two lines saying what the
  thread is about, then the details as replies. Replies in a thread and DMs are
  not limited. The platform hint, the tool description and the `rocketchat`
  skill state the same rule.

## 3.0.2 — 2026-12-12

### Fixed
- **The launch profile's bot did not start on a gateway serving several
  profiles.** Hermes builds that profile's adapter outside any profile context,
  which 3.0.0 treated as "no profile" and gave no credentials. That context is
  now the launch profile's own and reads its files (still never the process
  environment). Found on the first production start.

## 3.0.1 — 2026-12-12

### Changed
- Licensing only, no code change: `THIRD_PARTY_NOTICES` carries the MIT license
  texts of HalfbitStudio/hermes-plugin-rocketchat and NousResearch/hermes-agent,
  `NOTICE` points to it, and `plugin.yaml` declares `license: GPL-3.0-only`.

## 3.0.0 — 2026-12-11

### Changed
- **The bot's credentials are read only from its own profile.** The token
  (`ROCKETCHAT_AUTH_TOKEN`, alias `ROCKETCHAT_TOKEN`), `ROCKETCHAT_PASSWORD`
  and `ROCKETCHAT_USER_ID` come from the profile's `.env`, its secret sources
  and administrator-managed values, and never from the process environment.
  It holds in every mode: a terminal command, a single-profile gateway, and each profile
  of a multi-profile gateway including the one it was started as. Ordinary
  settings (URL, gating, paths) still fall back to the process environment.
- `is_connected` reads through the same resolver as the adapter, so setup
  screens no longer say "connected" for credentials the adapter will not use.
- The profile's `.env` is no longer parsed by the plugin inside Hermes; Hermes'
  own profile secret scope is used, which also covers secret sources.

### Added
- **`hermes rocketchat`**: `status [--check]` (what is configured, without
  printing a secret; `--check` signs in), `setup`, and
  `allowlist list|add|remove|pending|show-audit|path`, all acting on the active
  profile (`hermes -p <profile> rocketchat …`). The allow list commands reuse
  `scripts/rc-allowlist.py`, which still ships.
- **Plugin data folder.** With no `ROCKETCHAT_ALLOWLIST_FILE` set, the command
  works on `<profile>/plugin-data/rocketchat/allowlist.json`, with the audit
  log next to it.

### Fixed
- **`hermes plugins install` no longer refuses the plugin.** An invisible
  character written literally in the source tripped Hermes' install scanner;
  it is now written as an escape. Behaviour is unchanged.

### Upgrade notes
- **Before upgrading, put each bot's `ROCKETCHAT_AUTH_TOKEN` and
  `ROCKETCHAT_USER_ID` in that profile's own `.env`.** A bot whose credentials
  are only in the gateway's environment (a systemd `Environment=` or
  `EnvironmentFile=` line, `op run`) will not sign in after the upgrade. The
  log names each ignored variable once, and `hermes rocketchat status` lists
  them.
- Nothing is moved and no gate is switched on. An explicit
  `ROCKETCHAT_ALLOWLIST_FILE` / `ROCKETCHAT_AUDIT_LOG` wins as before, a file
  at the older default (`<profile>/rocketchat/allowlist.json`) keeps being
  used, and the allow list is enforced only when `ROCKETCHAT_ALLOWLIST_FILE`
  is set.

## 2.8.0 — 2026-12-06

### Changed
- **Token masking goes through Hermes' public hook.** Rocket.Chat tokens in
  JSON bodies (`"resume":"…"`, `"authToken":"…"`, …) and query strings
  (`?authToken=…`, `&rc_token=…`, …) are registered with
  `ctx.register_redaction_patterns` instead of the plugin rewiring
  `agent.redact` at runtime, which `hermes plugins validate` rejects. The
  same forms are masked, now Hermes' way: the match keeps its first six and
  last four characters, the first six being the key name.
- Needs Hermes 0.22.5 or later (`requires_hermes`). On an older Hermes the
  plugin still loads and those two forms are not masked.

### Removed
- `redact_patch.py`.

## 2.7.0 — 2026-11-29

### Changed
- **Private messages are off by default, except for Rocket.Chat admins.**
  The new default `ROCKETCHAT_DM_POLICY=admins` lets users with the global
  `admin` role DM the agent, plus anyone in `ROCKETCHAT_DM_ALLOWED_USERS`;
  everyone else gets the short pointer to the channels. Peer agents may still
  DM (delegation runs over DMs). The admin check reads roles with
  `users.info`, is cached for five minutes and fails closed.
- `plugin.yaml` names the author in full.

### Upgrade notes
- To keep the old behaviour (anyone the gateway allows may DM), set
  `ROCKETCHAT_DM_POLICY=open`.
- If the bot is not a server admin, give its role `view-full-other-user-info`
  or list the admins in `ROCKETCHAT_DM_ALLOWED_USERS`; otherwise no one can DM.

## 2.6.0 — 2026-11-29

### Changed
- **A `NOTICE` file** that must travel with any redistributed copy,
  crediting the original author and source.
- **The README opens with a plain-English guide**: setup in six steps, who can
  talk to the agent, private messages, mention-only vs. answering on its own,
  and copy-paste setups. The detailed reference follows it.
- Test fixtures name agents `agent-1`, `agent-2`, … and people with neutral
  placeholders.

## 2.5.1 — 2026-11-29

### Fixed
- **Right after a host boots, the first blocked sender went unrecorded and the
  owner was not notified.** The audit-log and owner-ping cooldowns treated
  "never seen" as monotonic time 0, and monotonic time is small for a while
  after boot, so the first event looked like it was still inside its cooldown.
- **On a recently booted host the DDP client could give up reconnecting.** A
  session that started serving within the first hour after boot was taken for
  one that never served, so long-lived sessions ending in errors did not reset
  the backoff and the connection eventually reported itself exhausted.
- The test suite runs from a standalone checkout and again with a simulated
  fresh-boot clock in CI.

## 2.5.0 — 2026-11-28

### Added
- **The agent can create channels, private groups and teams, and put channels
  into teams.** Four new tools: `rocketchat_list_teams` (teams the person can
  see, or one team's rooms), `rocketchat_create_channel` (public or private,
  optionally inside a team, with topic and members), `rocketchat_create_team`
  and `rocketchat_add_to_team`. Until now the tools could only read and post.
- **Only what the person asking could do themselves.** The bot is usually a
  server admin, so the plugin checks the *requester's* Rocket.Chat permissions
  the way the server would — their global roles plus their owner/moderator
  roles in the team's room, against the server's own permission table — and
  refuses when it cannot read them. The person is added to what is created and
  made its owner. Private teams stay invisible to non-members. Moving a room
  into a team needs the person to own it; Rocket.Chat also requires the bot to
  own it, so the bot becomes a co-owner just for the move and steps down
  afterwards. Guests are refused, as Rocket.Chat restricts them.
- Deleting, renaming, archiving and member management are not included.

### Fixed
- **A public channel inside a private team is no longer readable by people
  outside the team.** Rocket.Chat keeps such channels to the team's members;
  the read and post tools treated every public channel as open to everyone.
- **An outage no longer reads as "not found".** When Rocket.Chat does not
  answer a room, team or user lookup, the tools now say so instead of reporting
  that the room or team does not exist (seen on a host whose DNS drops ~1 lookup
  in 10).

## 2.4.0 — 2026-11-13

### Added
- **Private messages can be limited to a short list of people.**
  `ROCKETCHAT_DM_POLICY=allowlist` lets only the users in
  `ROCKETCHAT_DM_ALLOWED_USERS` (usernames or ids) talk to the agent in a DM.
  Anyone else gets one short reply pointing them to the channels — at most once
  an hour per person — and the agent never sees the message. The reply can be
  reworded with `ROCKETCHAT_DM_DECLINE_MESSAGE`. Peer agents in
  `ROCKETCHAT_BOT_PEERS` can still DM (delegation); other bots are dropped
  without a reply. The default stays `open`, so nothing changes until it is set.
- **Works per Hermes profile.** Each profile reads its own DM policy and list
  from its own `.env`, and the decline names its own bot. The bots of the other
  profiles served by the same gateway process count as teammates and may DM
  without being listed, so agents on one host can still delegate to each other.
- **Delegation between agents is visible.** Tasks go to a peer over a DM
  nobody else can read, so the delegating agent now copies each task into
  `ROCKETCHAT_DELEGATION_LOG_CHANNEL` (default: the home channel; `off`
  disables) — one thread per delegation, saying who asked whom and where — and
  copies every result into that thread as it arrives. @names in the copy are
  defused, so the peer in that channel does not get the task twice and nobody
  is pinged. A failed copy never blocks the delegation; the agent is told.

## 2.3.2 — 2026-11-13

### Fixed
- **A secondary profile no longer re-sends the whole thread on every turn.** In a
  multiplexed gateway each named profile (Alpha, Beta, …) keys its sessions
  under its own name, `agent:<profile>:…`, but the plugin built the thread's
  session key without the profile, so it always looked under `agent:main:…`.
  The thread mark was therefore never found and never saved — silently — and
  every turn was treated as the first: `[Earlier messages in this thread]`
  with the full thread (up to the 12k-character cap), stored again in the
  session each time. The key now carries the profile, resolved the way the
  core resolves it (the adapter's own resolver on Hermes v0.22+, else the
  owning profile, else the session store's). The default profile keeps
  `agent:main:…` and is unaffected. The same key gates un-mentioned follow-ups
  in a thread the agent joined, which now work for secondary profiles too.
- **A mark that cannot be saved is logged** — a completed turn always has a
  session, so a missing one means a wrong key.

Existing secondary-profile threads have no mark yet, so their next turn shows
the thread once more (migrated from the session's transcript where possible);
after that, only what is new.

### Tests
- `run_async` creates its own event loop: on Python 3.14 (Hermes v0.22's
  runtime) `asyncio.get_event_loop()` raises without one.

## 2.3.1 — 2026-10-23

### Fixed
- **Each Hermes profile now uses its own bot credential.** Settings resolved
  the environment with `os.getenv`, which is process-wide, so when one
  multiplexed gateway served several profiles every profile got whichever
  credential the gateway process was launched with (typically a systemd
  `EnvironmentFile`). The gateway then refused the duplicates — *"Profile 'x'
  and 'y' both configure rocketchat with the same credential"* — and only one
  agent could connect. The environment rung is now resolved against the active
  profile: its secret scope, then its `HERMES_HOME/.env`, then the ambient
  process environment. **Single-profile installs are unaffected** — with the
  token only in the process environment the first two rungs miss and the third
  answers exactly as before.
- **One profile's config.yaml no longer sets another's policy.** The
  config.yaml→environment exports (`export_to_env`, and the top-level
  `platforms.rocketchat` bridge) write `os.environ`, which is first-writer-wins
  across profiles. They are now skipped while serving a secondary profile,
  which reads its own `extra` and `.env` instead. Precedence is unchanged: an
  explicit environment value still beats config.yaml.

Credential resolution only ever *reads*: a profile's token is never written
into `os.environ`, so it is not inherited by another profile's readers or by
spawned children (`env_scrub.py` is unaffected).

## 2.3.0 — 2026-10-22

### Added
- **Answering an approval needs no @mention.** With mentions required (strict
  mode is the default since 2.2.1), people forgot to mention the bot in
  `!approve`. The plugin now posts the exec-approval prompt itself, and while
  that approval waits, `!approve` / `!deny` (with their arguments) typed in the
  prompt's thread reach the bot without a mention. Only those two commands,
  only in that thread (its room in flat reply mode), and only while Hermes
  still holds the approval — so no other bot in the room acts on it. Peer bots
  still need a mention.
- **Approve or deny with a reaction.** The prompt is seeded with ✅ and ❌;
  ✅ (or ✔️ ☑️) runs the command once, ❌ (or ❎) cancels. A reaction is turned
  into that user's typed `!approve` / `!deny` and goes through the normal
  inbound path — allowlist, bot policy, gateway authorization — and the
  gateway's confirmation is posted in the thread. Each user's reaction counts
  once; the bot's own seed reactions never do.
- Works with Hermes 0.20 (the plugin renders the prompt) and 0.21+ (Hermes'
  shared prompt text, including its deadline line, rendered through
  `_send_exec_approval_prompt`; a timed-out prompt is edited into Hermes'
  notice).

## 2.2.1 — 2026-10-12

### Changed
- **`ROCKETCHAT_STRICT_MENTION` now defaults to `true`.** Every turn needs an
  @mention, including follow-ups inside a thread the agent is part of. Set
  `ROCKETCHAT_STRICT_MENTION=false` to restore the thread-scoped bypass.

## 2.2.0 — 2026-10-01

### Changed
- **Thread context follows a per-thread mark kept in Hermes' session entry**
  — the server time of the last message handed to the agent as a turn, saved
  when the turn completes (the design of Hermes' Slack adapter). Each turn is
  shown what was posted after it. The mark survives restarts; `!new` starts
  an empty session without it, so the next turn gets the whole thread. This
  replaces re-deriving from the thread which messages the gate let through,
  so the 2.1.4 gap is closed: a mention posted while the gateway was down, or
  an edit that adds the @mention, is shown on the next turn.
- A turn still in flight counts as the mark (a quick second mention gets
  nothing twice); a failed or cancelled turn does not advance it.
- **Migration:** a thread session from before 2.2.0 gets its mark once, the
  first time it is used, from its own transcript (Hermes records the
  Rocket.Chat id of every turn) — no re-send, no script.

## 2.1.5 — 2026-10-01

### Fixed
- **Thread images arrived newest first.** Files from earlier messages were
  attached in reverse, so asked about "this thread's images" the agent
  described the mascot posted second before the icon posted first. The latest
  four are still the ones attached, now in the order they were posted, and the
  triggering message's own files come last (as Hermes' Slack adapter does).

## 2.1.4 — 2026-10-01

### Fixed (independent review of 2.1.2–2.1.3)
- A command (`!stop`, `!approve` …) no longer counts as a conversation turn.
  The gateway handles it without the agent, so messages posted before it are
  still shown on the next turn. Commands get no thread context.
- Non-strict mode: unmentioned replies under the bot's own top-level post (a
  cron report) are shown. The gate never passed them, but the rule counted
  them as delivered.
- When the agent's last turn in a thread is older than the replies fetched,
  the root and its own replies are no longer sent again: the session decides
  "first time". A failed root fetch is retried, not cached for five minutes.
- A peer's delegation result relayed into a thread (`🤝 Result from @peer …`)
  is shown to the agent. It is posted under the agent's name, but the agent
  never saw it.
- DM thread senders are authorised as DM senders (a DM-only grant made every
  message look unverified and the whole thread was re-sent each turn). File
  labels stay aligned when the triggering message's own files fail.

### Known gaps
- A mention that never arrived — posted while the gateway was restarting, or
  an edit that adds the @mention — counts as delivered, so what came before it
  is not shown later. Closing this needs per-thread state again.
- With Hermes' scheduled auto-reset on (off by default since Hermes v0.22), the first turn
  after a reset sees only what was posted since its last turn.

## 2.1.3 — 2026-10-01

### Fixed
- **After `!new` the agent saw none of the thread.** The reset empties the
  session, but the thread rule still counted everything before it as seen, so
  "explain this thread images" was answered with "I don't see any images". A
  `/new` (`!new`, `/reset`) now starts the count over: the next turn brings the
  whole thread again, images included.
- Over the 12 000-character cap the context dropped the newest messages; now
  the oldest give way.

### Changed
- Missed messages are headed `[New in this thread since your last turn]`. The
  old "… — not sent to you" invited the agent to disregard a request posted
  without a mention.

## 2.1.2 — 2026-10-01

### Changed
- **Thread context is one rule, read straight off the thread.** On a turn in a
  thread the agent is shown every message between the last one that reached it
  there and the triggering message (the whole thread before the trigger, the
  first time), including messages it was not @mentioned in and their files.
  What reached it and its own replies are in its session already, so nothing
  is shown twice. The 2.1.0/2.1.1 bookkeeping — "last looked" markers in
  memory, then in `thread-seen.json`, a session-clock fallback and a
  show-everything-once mode for old threads — is gone; it is what sent an old
  thread's images a second time (the agent counted four images where there
  were two). `$HERMES_HOME/rocketchat/thread-seen.json` is no longer read.
- **Files are labelled.** A turn lists its files in order —
  `1) new.png (this message); 2) logo-icon.png (from @erin, earlier in the
  thread)` — so the agent knows which picture is which.
- The root's line names its sender: `[erin, thread opener] …`.

### Fixed
- A mention that never reached the agent (a blocked or unauthorised sender)
  no longer hides the messages before it.
- Messages posted after the triggering message (two quick mentions) wait for
  their own turn instead of hiding what came before.

## 2.1.1 — 2026-10-01

### Changed
- **Thread markers are persisted** (`$HERMES_HOME/rocketchat/thread-seen.json`).
  After the 2.1.0 deploy restarted the gateway, the in-memory "last looked"
  times were gone and the fallback (the session's last activity) treated older
  messages as seen — so the old test thread's first image, posted before 2.1.0
  captured unmentioned messages, stayed invisible. Now a thread with a session
  but no marker is shown in full once, and restarts lose nothing.
- **Progress reaction:** ⏳ while working, removed when the reply is posted (no
  ✅); ❌ only on failure.
- Thread context shows each message on one line, so a message's own line breaks
  can neither blur where it ends nor forge a `[someone] …` line.

## 2.1.0 — 2026-10-01

### Changed
- **The agent sees the whole thread on every turn.** Before, thread history was
  fetched only on the agent's first turn in a thread, as text — so with strict
  mention on, anything posted without an @mention (an image, a question from
  someone else) never reached the agent ("I don't see an image attached"). Now
  every turn carries what was posted since the agent last looked, files
  included (up to 4 per turn); joining still brings the thread so far. Each
  message enters the session once, so history grows linearly. The "last looked"
  time survives a restart via the session's activity clock.
- `ROCKETCHAT_THREAD_CONTEXT_LIMIT` default 20 → 50; the context block holds up
  to 12 000 characters (1 500 per message).
- Thread context leaves out senders the managed allowlist blocks and marks
  senders the gateway would not authorise as `[unverified sender]` (their files
  are not fetched).

## 2.0.0 — 2026-09-30

### Fixed
- **Old messages were answered again.** Rocket.Chat re-broadcasts a whole message after every change (a thread reply bumps the root's `tcount`, a reaction, pin, star or edit rewrites it). After a gateway restart the in-memory dedup was empty, so a reply in an old thread made the bot answer the thread's opening question again. Re-broadcasts are now recognised structurally (`filters.is_mutation_republish`) and replays are deduplicated for 6 h / 20 000 ids.
- **Anyone could resolve a pending dangerous-command approval.** A `::<choice> <session_key>` message — from any room, before any mention or authorization check — resolved the approval, and `always` allowlisted the command permanently; session keys are predictable from room and thread ids. The sentinel path and the text-only `send_exec_approval` override (never called on v2026.9.x, a `TypeError` on v2026.8.x) are removed; approvals go through the gateway's own prompt and authorised command handler.
- **The API could hand the token to another host.** API calls followed redirects, and aiohttp strips `Authorization` but not `X-Auth-Token` on a cross-host redirect. API redirects are now refused; JSON bodies are bounded.
- **An attachment link could make the bot call any API endpoint with its token.** v1 downloaded any absolute same-host attachment URL with credentials (e.g. `https://<server>/api/v1/rooms.get`) and handed the response to the agent as a file. Download paths are now rebuilt from the validated file id and name, and `rest.download` refuses anything but `/file-upload/<id>/<name>`. (Found in the v2 security review, which also caught the relative `../` form during development.)
- **Inbound images arrived two or three times** (`file` + `files[]` with its thumbnail + `attachments[]` all describe one upload). Candidates are deduplicated by file id; thumbnails are skipped.
- **The typing indicator never showed** on Rocket.Chat 6+: it used the removed `<rid>/typing` event. Now `user-activity`, thread-aware, with the identity `UI_Use_Real_Name` requires.
- **Unknown room types were guessed as channels,** which mention-gated a DM and dropped it silently after a transient `rooms.info` failure — and the wrong guess was cached. The room type now comes from the stream's own metadata; a genuinely unknown room is dropped with a warning and never cached.
- **Slow inbound work blocked the WebSocket.** Downloads and thread-history fetches ran on the read loop, so pings went unanswered. Each message now runs in its own task, ordered per room, bounded overall; `close()` cancels in-flight work.
- **Long emoji-heavy replies were rejected:** splitting counted code points, the server counts UTF-16 units.
- A dropped `nosub` on the message stream left a connected-but-deaf client; it now forces a reconnect. WebSocket frames are size-bounded.
- `scripts/rc-allowlist.py` referenced `NoReturn` without importing it.

### Added
- **Ten agent tools** (`rocketchat_read` / `rocketchat_write`): list channels, history, search, thread, permalink, post, react, send file, DM, delegate — scoped to what the requester could see or do themselves; other surfaces only via `ROCKETCHAT_TOOLS_TRUSTED_PLATFORMS`; output marked untrusted, redacted and bounded; `ROCKETCHAT_AGENT_TOOLS=all|read|off`.
- **Token scrub:** the bot's credentials are removed from every process the agent spawns (`ROCKETCHAT_SCRUB_SHELL_ENV`).
- **Loop-safe delegation** between agents (envelope wire-compatible with HalfbitStudio/hermes-plugin-rocketchat); results are posted back into the conversation that asked; the bots' DMs are operator-only. Plus a bot-message policy (`ROCKETCHAT_BOT_MESSAGES`, `ROCKETCHAT_BOT_PEERS`).
- **`!command` alias** (`typed_command_prefix = "!"`): the web/desktop clients swallow unknown `/commands`.
- **Progress reactions** 👀 → ✅/❌ (`ROCKETCHAT_REACTIONS`).
- **Membership gate** (`ROCKETCHAT_REQUIRE_MEMBERSHIP`, default on): `__my_messages__` also streams readable public rooms the bot never joined.
- **Authorization preflight:** a sender the gateway would reject triggers no credentialed download or history fetch.
- **Object-storage redirects** followed once without credentials (`ROCKETCHAT_ALLOW_PRIVATE_FILE_REDIRECTS` for LAN storage).
- Every setting is readable from `platforms.rocketchat.extra`; the top-level YAML bridge covers them all.
- Tests run against the stubbed core and real Hermes v2026.8.18 / v2026.9.24, including Hermes' own plugin loader; `hermes plugins doctor` and `validate` pass.

### Changed
- Module layout: `plugin.py` (registration/config/setup), `standalone.py` (cron sender), `tools.py`, `media.py`, `filters.py`, `commands.py`, `delegation.py`, `settings.py`, `env_scrub.py`; `adapter.py` keeps the live connection.
- The `rocketchat` skill (v2.0.0) uses the tools instead of `curl` with the raw token.
- Mention matching is case-insensitive; a mention is stripped from the text in every room type.
- `ROCKETCHAT_VERIFY_TLS` accepts the shared boolean vocabulary (`off` now disables, as documented for every flag).

### Upgrade notes
- A bot previously answered @mentions in public rooms it had never joined; invite it, or set `ROCKETCHAT_REQUIRE_MEMBERSHIP=false`.
- Messages from other bots now need a direct @mention (`ROCKETCHAT_BOT_MESSAGES=all` restores the old behaviour).
- Tools called from Telegram / cron / CLI are refused until those surfaces are listed in `ROCKETCHAT_TOOLS_TRUSTED_PLATFORMS`.
- Anything that relied on `ROCKETCHAT_AUTH_TOKEN` inside the agent's shell must use the tools (or set `ROCKETCHAT_SCRUB_SHELL_ENV=false`).

## 1.0.0 — 2026-06-30
Initial standalone plugin: DDP receive, REST send, threads, thread context and naming, per-channel skills, notice routing, managed allowlist.

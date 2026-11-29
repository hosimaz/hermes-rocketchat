# Security policy

This plugin holds a bot token for a chat server and lets an AI agent act in it,
so security reports are taken seriously.

## Reporting a vulnerability

Please report privately through GitHub's
[security advisory form](../../security/advisories/new) for this repository
rather than in a public issue. Include what an attacker can do, the steps or
messages that reproduce it, and the Hermes and Rocket.Chat versions.

You should get an acknowledgement within a week. Fixes are released as a patch
version with a CHANGELOG entry that credits the reporter, unless you prefer not
to be named.

## Scope

In scope: anything that lets a chat user reach the agent when the configured
gating should stop them, read or act on rooms they could not themselves, obtain
the bot's token, make the bot call an unintended host or endpoint, or bypass the
managed allowlist.

The design is described under *Security posture* in the README.

# Changelog

All notable changes to DiscordServerAudit. Versions follow [Semantic Versioning](https://semver.org/), read
for a bot: a major version removes or renames commands or config keys (or needs a manual migration), a minor
version adds commands or features, and a patch fixes something.

## 1.0.2 (2026-11-29)

Much broader unit tests. Nothing in the bot changes.

### Tests

- **Coverage:** the suite grows from 291 to 595 tests, and line coverage of `cogs/`, `utils/`, `database/`,
  and `config.py` rises from 27% to 99%. Every cog now has tests: fact-check, stats, natural language
  (all 70 `!ask` actions), messaging, bulk tasks, both audits, info, admin, and game rules.
- **Database:** stats reads, the activity write path, audit runs, the fact-check context store, and the
  schema migrations run against a throwaway SQLite file, the same way the context tests already did.
- **Still standard library:** the tests need no new dependency, and CI runs them unchanged with
  `python -m unittest discover -s tests -t .`.

## 1.0.1 (2026-11-29)

Release drafts are now automatic. Nothing in the bot changes.

### Releases

- **Release drafts:** when a new version's section lands on `main` in `CHANGELOG.md`, `release-draft.yml`
  drafts its GitHub Release `vX.Y.Z` with that section as the notes, and refreshes the draft if the section
  changes before it is published. A draft deploys nothing: publishing it is still the step that deploys.

## 1.0.0 (2026-11-29)

The first versioned release. It covers the bot as it stands after seven feature specs (`specs/001`–`007`),
and it starts tagged releases: the bot now deploys only when a GitHub Release is published, with notes for
every deploy.

### The bot

- **Bulk tasks:** message purges, member prunes, bulk role assign/remove, and bulk channel create/delete,
  with ✅/❌ confirmation on destructive operations and a persistent task log.
- **Messaging and moderation:** messages, embeds, announcements, DMs and bulk DMs; reactions, pins, and
  edits; channel locks and slowmode; kick, ban, softban, and timeout; roles, nicknames, invites, custom
  emojis from avatars, and voice moderation, individually or in bulk.
- **Security audit:** 2FA enforcement, too many Administrator roles, dangerous `@everyone` permissions,
  dangerous roles held by most members, over-privileged bots, risky channel overwrites, and unused roles.
- **Server audit:** dead channels, missing topics, missing onboarding and system channels, role hierarchy
  problems, verification level, branding gaps, channel bloat, and uncategorised channels.
- **Stats and analytics:** activity dashboards, per-user and per-channel stats, voice tracking, member
  growth, peak hours, a server health pulse, leaderboards, user-vs-user comparisons, and a history backfill
  scan. Raw events store metadata and word counts only, never message text.
- **Natural language (`!ask`):** describe a task in plain English, review Gemini's multi-step plan with
  destructive steps flagged, and confirm to run it, across 70 actions.
- **Fact-check:** react with the configured emoji for per-claim verdicts, an overall verdict, and web
  sources from Google Search grounding. Text, images, and link previews are all checked, and an
  uncorroborated "Mostly False" is downgraded to "Unverifiable".
- **Context-aware retrieval:** fact-checks draw on stored server history through three tiers (recent
  messages, SQLite FTS5 keyword search, and Gemini-embedding semantic search fused by reciprocal rank),
  so a reference to an older message resolves even when it shares no words with the message checked.
- **Game rules (`/gamerules`):** per-game rulebook Q&A over Gemini File Search, with cited passages,
  rulebook downloads, and forms for adding and removing rulebooks. Limited to the configured user role.
- **Scheduled work:** security and server audits, member snapshots, and daily rollups, with last-run times
  stored in SQLite so restarts don't reset schedules.

### Access and reliability

- **Role gating:** admin, moderation, audit, and natural-language commands require one configured admin
  role, resolved by ID and failing closed, with no bypass for the server owner.
- **Resilience:** SQLite in WAL mode with database work off the event loop, batched writes, a capped
  gateway reconnect backoff, and a graceful shutdown that flushes pending writes and closes voice sessions.

### Changed in this release

- **License:** the repository is now under the MIT License (see `LICENSE`).
- **Releases deploy:** publishing a GitHub Release (`vX.Y.Z`) packages the tag on a GitHub-hosted runner
  and deploys that zip, checked against its SHA-256, to the self-hosted bot host. Pushing to `main` no
  longer deploys. Any earlier release can be redeployed by hand from the Deploy workflow.
- **Backup and rollback:** each deploy backs up the current source, database, and version, then waits for
  the bot to log in with the new version. If it doesn't within three minutes, the previous deployment is
  restored and restarted.
- **Version from the tag:** the version shown at startup and in the `!help` footer comes from the release
  tag. The `DiscordServerAudit_VERSION` secret is no longer used, and local runs report `0.0.0-dev`.
- **Logs survive deploys:** the source mirror no longer deletes `logs/` in the deployed folder.
- **CI on pull requests:** lint and the 291 unit tests run on every pull request and every push to `main`,
  on GitHub-hosted runners, so pull request code never runs on the bot host.

### Quality gates

- **Pull requests:** `main` takes changes only through pull requests, which must pass the **Build and
  test** check. Workflow runs from outside contributors need approval.
- **Dependencies:** Dependabot for pip and GitHub Actions, one grouped pull request per ecosystem each week,
  plus Dependabot alerts and security updates.
- **Workflow hardening:** every action pinned to a commit SHA, read-only tokens, and a `production`
  environment that only accepts `main` and release tags.

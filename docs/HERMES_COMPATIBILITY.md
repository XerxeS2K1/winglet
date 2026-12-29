# Hermes compatibility

Winglet is a Hermes plugin, and Hermes changes its inner workings between releases. This page says which
Hermes versions this fork is checked against and what stops working on an older one.

## What is checked

| Hermes | How it is checked | Result |
| --- | --- | --- |
| **v1.1.2** (pinned) | The `CI` workflow installs this exact release (`d8778557d325`) and runs the whole test suite on every push to `main` and `integration/dev-all`, and on every pull request. Run by hand on a local copy of it, one test file at a time: every file passes. Not yet run on GitHub Actions or live on the maintainer's server. | Passes locally |
| v0.23.0 | Was the `CI` pin until Hermes 1.1 support. Runs live on the maintainer's server. | Worked |
| v0.22.7 | Was the `CI` pin until 6 Nov 2026. | Worked |
| **`main`** (latest) | The `Hermes main check` workflow runs the same suite every Monday, and by hand. | Last hand run 6 Nov 2026: green |
| v0.22.5 | Ran live on the maintainer's server until the move to v0.22.7 (and then v0.23.0). | Worked |
| Older than v0.22.5 | Not tested. | See below |

The pinned version moves forward when a newer release has been tried. Look at `.github/workflows/ci.yml` for the commit it is on now.
The plugin declares `requires_hermes: ">=0.22.7"`.

## Version identities are separate

Do not collapse these into one "Winglet version". A report needs all of them:

| Identity | Current value (2026-11-08) | Where it lives |
| --- | --- | --- |
| Phone APK | 0.10.6 (owner-reported) | Installed app |
| Live server plugin | 0.10.5 (source inspected) | Loaded gateway plugin |
| Published 0.10.6 updater | Omits `--yes-deps` | Release tag |
| Repaired updater | Unreleased local branch | `fix/plugin-update-combined` |
| Browser-linking API | Merged locally, unreleased | Same branch |

See [SERVER_PLUGIN_UPDATE.md](SERVER_PLUGIN_UPDATE.md) and [APP_PLAN.md](APP_PLAN.md).

## What needs v0.22.5 or later

| Feature | What it needs | What you see on an older Hermes |
| --- | --- | --- |
| Bots asking each other (`ask_bot`) | Hermes's `tools.bot_live_delivery` | The tool is missing. The log says "ask_bot is off", and the bots screen says bots can't ask each other. |
| Messages from paired phones | The adapter answers Hermes's `reauthorize_native_roles` check | Messages can be refused as `permission_denied` (the fix is in this fork). |
| Approval cards in the inbox | Hermes's `_render_approval_sync` (older: `_approval_notify_sync`) | Both are handled. If neither is found, approvals fall back to typed `/approve`. |

## What turns itself off

Each of these is probed when the server starts. If the part of Hermes it needs is missing, the feature is
reported as off in `/api/info` (`features`), the app hides it, and nothing else breaks.

| Feature (`features` key) | Hermes part it looks for |
| --- | --- |
| `bots`, `bot_teamwork` | Several bot profiles served by one gateway (`profiles_to_serve`, `profiles.create`); `bot_live_delivery` for teamwork |
| `goals` | `hermes_cli.goals` |
| `checkpoints`, `checkpoint_restore` | `tools.checkpoint_manager` (and its `restore`) |
| `sessions` | Session listing and search on the gateway runner |
| Member tool limits | The step that caps a turn's tools. If it is missing, members' messages are refused rather than sent unlimited. |
| Voice | `speech.voice.mode` (before Hermes 1.1: `tools.voice_mode`) and `tools.tts_tool` |
| Routine history | `cron.executions` and Hermes's storage interface (`persistence_assembly`, `sessions.list_cron_job_runs(job_id, SessionWindow)`; before Hermes 1.1: `hermes_state.SessionDB`). On Hermes 1.1 a run is filed under a `local-*` session id and found through its scheduler admission (`cron:<job>:<execution>`); a test records one that way and checks it shows up. Hermes lists only a run's first session, so a run whose session was later compressed links to the first one. |
| Chat titles (a new chat takes the name Hermes gives its session) | The gateway session store's per-session storage handle (`_persistence_for_session_id`, then `sessions.get_title` and `get_title_source`); before Hermes 1.1: the session database's `get_session_title`. Hermes has no public read on the gateway session store, so the private handle stays; a test reads a title through Hermes's real `SessionStore`. If neither exists the chat simply keeps its own name. |

## Upgrading to Hermes 1.1 with rooms you already have

Hermes 1.1 keeps room history in its own store (a folder beside `rooms-runtime.sqlite` in the plugin data
folder). Rooms made before 1.1 have their messages only in the old `rooms-runtime.sqlite`, while
`rooms-meta.sqlite` still lists them. The first time Winglet starts on Hermes 1.1 it copies those messages across:

- **Nothing is deleted or changed.** `rooms-runtime.sqlite` is opened read-only, so going back to an older Hermes
  still works.
- **It runs once.** Each room gets a row in the `winglet_room_legacy_import` table of `rooms-meta.sqlite`
  (`done`, `present`, `absent`, or `failed`). `done`, `present` and `absent` are final. Running it again adds
  nothing; a room is copied whole or not at all.
- **If it fails** (for example the old file is damaged), the plugin still starts. The room stays in the list with
  `history_unavailable` set, opening it or sending to it answers 409 "could not be carried over yet", and the copy
  is tried again at the next start. Check the gateway log for "legacy import".
- To see where you are: `sqlite3 <plugin-data>/winglet/rooms-meta.sqlite 'select * from winglet_room_legacy_import'`.

## Hermes's own plugin check

`python scripts/check_hermes_validate.py` runs `hermes plugins validate plugin --json` (read-only, about a minute) and
fails when any of its checks fails or when Winglet uses more private Hermes code than `scripts/hermes_validate_baseline.json`
records (169 private imports and 12 private attributes on Hermes v1.1.2). Those uses are what broke on v1.1; lower the
baseline in the same change that removes one. It runs as a step of the `hermes` job in `ci.yml`. Run by hand against the scratch Hermes v1.1.2 environment (with
`HERMES_DISABLE_LAZY_INSTALLS=1` and an empty `HERMES_HOME`) it exits 0. It used to fail the "capability probe" check
because loading the plugin imported Hermes's server module, which replaces `sys.stdout`; the plugin no longer does that
while it loads.

## If something stops working after a Hermes update

1. Open the server log and look for lines starting `[winglet]`; they say what was turned off and why.
2. Check `.github/workflows/hermes-main.yml` results: if the weekly check is red, upstream Hermes changed
   something and this fork needs a fix.
3. Until then, stay on the last Hermes release the `CI` workflow is pinned to.

**Restarting on Hermes 0.23.** `hermes gateway stop` and `hermes gateway restart` now refuse while any chat is
running (from the Hermes v0.23.0 release notes). Let running chats finish first.

# CLI: swarm command

> Generated: 2026-12-08 | Base commit: 69d5906 | Token-lean codemap

Entry: `swarm = swarm.cli:main` (`pyproject.toml`), `python -m swarm` (`src/swarm/__main__.py`).

## Entry & Dispatch (`src/swarm/cli.py`)

| Stage | Symbol | Behavior |
|---|---|---|
| Tail split | `cli.py::split_tail_command` | Splits `-- CMD ARGS...` at the first `--` for `headroom tee` and `mutate` (`split_tee_command` alias) |
| Parser | `cli.py::build_parser` | Shared global flags (`--url`, `--room`, `--json`) via `parents=[shared]`, `allow_abbrev=False` |
| Default verb | `cli.py::main` | No subcommand -> `board` on TTY, else `rooms` |
| Worker guard | `cli.py::_worker_scope_error` | When `SWARM_AGENT` is set, enforces `--room`/`SWARM_ROOM` and identity match on `codex_rule.py::VERBS` |
| Room follow | `cli.py::_follow_move` | Follows `store.py::moved_to` redirects except for `ROOM_SCOPED_ADMIN` (`archive`, `clear`, `prune`) |
| Redis dispatch | `cli.py::DISPATCH` | Connects Redis (exit `3` on failure) and calls `cmd_<verb>(r, args)` |

## Command Groups

| Group | Verbs | Handler / Module |
|---|---|---|
| Messaging | `send`, `done`, `stop`, `poll`, `wait`, `tail`, `history`, `watch`, `thread`, `search`, `notes`, `inbox`, `prune` | `cli.py::cmd_*` |
| Membership | `join`, `agents`, `roster`, `state`, `title`, `verify`, `verdicts`, `usage` | `cli.py::cmd_*` + `session_model.py::sync_caller_session` |
| Rooms & logs | `rooms`, `room` (`roll`), `archive`, `unarchive`, `clear`, `logs`/`log`, `stats` | `cli.py::cmd_*` + `wakeups.py::count_room` |
| Spawning & lifecycle | `spawn`, `restart`, `worker` | `spawn.py::run_spawn`, `spawn.py::run_restart`, `worker.py::run_worker` |
| Review, panels & mutator | `panel-check`, `panel`, `lenses`, `verdicts`, `mutate` | `panel.py::cmd_panel_check`, `panel_cmd.py::cmd_panel`, `lenses.py::cmd_lenses`, `cli.py::cmd_verdicts`, `mutate.py::cmd_mutate` |
| Quotas & seats | `headroom` (`refresh`/`tee`/`detect`/`pick`), `local`, `rates`, `ratings`, `unblock` | `headroom.py::run`, `local.py::cmd_local`, `cli.py::cmd_rates`, `ratings_fetch.py::run`, `cli.py::cmd_unblock` |
| TUI & setup | `board`, `view`, `doctor`, `gc`, `init`, `selfupdate`/`self-update` | `board.py::run_board`, `cli.py::cmd_doctor`, `gc.py::run_gc`, `setup.py::run_init`, `selfupdate.py::run` |

## Direct-Dispatch Commands (bypass `DISPATCH`)

Handled in `cli.py::main` before Redis connect: `headroom tee`, `ratings`, `lenses`, `panel-check`, `panel`, `mutate`, `rates`, `doctor`, `unblock`, `logs`/`log`, `init`, `selfupdate`, `headroom`, `spawn`, `restart`, `worker`, `board`, `view`. `spawn.py::refuse_if_worker` blocks `spawn`/`restart`/`panel` (except `panel check`)/`mutate`/`stop`/`done` with exit `2` when `SWARM_AGENT` is set.

## Key CLI Contracts & Exit Codes

- `poll` / `wait`: `0` delivered, `10` none/timeout (`store.py::RC_NONE`), `11` shutdown (`store.py::RC_SHUTDOWN`).
- `verdicts`: `0` all expected non-retired verifiers `PASS`, `1` any `CHANGES_NEEDED`, `10` pending/`GONE`/empty.
- `spawn`: `3` already running, `4` inside macOS Seatbelt sandbox, `5` local-only refusal (`local.py::EXIT_REFUSED`), `2` validation error.
- `restart`: `4` inside macOS sandbox, `3` Redis unreachable, `1` non-`waiting` (without `--force`), wrong/stale PID, SIGTERM exit timeout, or unconfirmed respawn.
- `send`: caps `--body-file` at `cli.py::MAX_BODY_BYTES` (1 MiB), rejects symlinks escaping cwd and reserved worker kinds (`done`, `verdict` rules).
- `selfupdate`: `selfupdate.py::detect_install` resolves editable/git checkout vs VCS install, fast-forwards, and rebuilds via `selfupdate.py::rebuild_command`.
- `init`: `setup.py::run_init` writes starter config, optionally symlinks `skills/*` (`--link-skills`), or installs `codex_rule.py` allow rule (`--codex-rule`).

# Architecture: swarm

> Generated: 2026-12-08 | Base commit: 69d5906 | Token-lean codemap

Durable Redis Streams rooms, quota-aware multi-harness worker orchestration (`claude`, `codex`, `omp`, `agy`, local), cross-vendor verifier panels, and a Textual TUI board (`Python >=3.10`, entry `src/swarm/cli.py::main` / `python -m swarm`).

## Commands

| Purpose | Command |
|---|---|
| Run CLI / TUI | `swarm [--room R] <verb>` (`swarm` on TTY opens `board`) |
| Unit tests (no Redis) | `PYTHONPATH=src:tests:. python -m unittest tests/test_store.py tests/test_panel.py tests/test_worker_lenses.py` |
| Board & picker tests | `PYTHONPATH=src:tests:. python -m unittest tests/test_board_picker.py tests/test_board.py` |
| Spawn & restart E2E (needs local Redis) | `PYTHONPATH=src:tests:. python -m unittest tests/test_spawn_e2e.py tests/test_restart.py tests/test_cli_e2e.py` |
| Editable install | `pip install -e ".[dev]"` (`setuptools`, `src/swarm/`, package data `prompts/*.md`, `prompts/lenses/*.md`) |

## Where to Edit

| Task / Symptom | Start Here (`file::Symbol`) | Subsystem Map |
|---|---|---|
| Add or change a CLI verb / flag | `src/swarm/cli.py::build_parser`, `DISPATCH`, `main` | `cli.md` |
| Spawn, restart, seat locks, or sandbox guard | `src/swarm/spawn.py::run_spawn`, `run_restart`, `pick_and_join` | `routing.md` |
| Message delivery, `cc`, cursors, verdicts, roll, archive | `src/swarm/store.py::deliverable`, `collect_verdicts`, `roll_room`, `archive_room` | `store.md` |
| Worker turn loop, seat CLI args, auto-reload, failover | `src/swarm/worker.py::Worker.loop`, `launcher`, `attempt_failover` | `worker.md` |
| Fatal error classification & block cooldowns | `src/swarm/blocks.py::classify`, `record`, `find` | `worker.md` |
| Quota headroom scoring, `headroom tee`, live meters | `src/swarm/headroom.py::scores`, `run_tee`, `src/swarm/usage_live.py` | `routing.md` |
| Seat/model bands, vendor diversity, local-only modes | `src/swarm/config.py::choose`, `vendor_dock`, `src/swarm/local.py::pick_only` | `routing.md` |
| Verifier lenses, panel orchestration & mutator | `src/swarm/lenses.py::resolve_lens`, `src/swarm/panel.py::check_diff`, `src/swarm/panel_cmd.py::cmd_panel`, `src/swarm/mutate.py::run_mutations` | `routing.md` |
| TUI room picker, board panes, prompts, honeycomb hive | `src/swarm/board.py::SwarmApp`, `PickerScreen`, `BoardScreen`, `src/swarm/hive.py` | `board.md` |
| Self-update, init/skills linking, GC, Codex allow rule | `src/swarm/selfupdate.py::run`, `src/swarm/setup.py::run_init`, `src/swarm/gc.py::run_gc`, `src/swarm/build_cache.py::env_for_workspace`, `src/swarm/codex_rule.py` | `cli.md` |

## Codemaps Index

| File | Size | Read when... |
|---|---|---|
| `codemaps/cli.md` | 42 lines / 3.4 KB | Adding/modifying CLI verbs, flags, worker scoping, exit codes, `selfupdate`, `init` |
| `codemaps/store.md` | 39 lines / 4.0 KB | Touching Redis keys, Lua archive/clear scripts, cursors, verdicts, room roll, stalls |
| `codemaps/worker.md` | 43 lines / 3.7 KB | Changing worker turn loops, wake coalescing, seat launchers, blocks/failover, session sync |
| `codemaps/routing.md` | 38 lines / 3.8 KB | Editing `spawn`/`restart`, seat/vendor selection, headroom meters, local pools, lenses, `panel-check` |
| `codemaps/board.md` | 39 lines / 3.5 KB | Working on Textual TUI screens, picker prompts, preview pane, hive rendering, settings |

## System Flow

```
CLI (cli.py::main) ───► store.py ───► Redis (streams, cursors, members, presence, locks, archives)
  │                        ▲
  ├─► panel-check / lenses (panel.py, lenses.py — offline deterministic preflight)
  ├─► spawn / restart (spawn.py) ──► config.py + headroom.py + local.py (seat pick under locks)
  │        │
  │        └──► detached worker.py::Worker (one OS process per member, <state_dir>/<room>/<agent>.pid)
  │                 ├─ WakeCollector sleeps on Redis stream -> invokes seat CLI (claude/codex/omp/agy/cmd)
  │                 ├─ blocks.py classifies fatal errors -> failover via spawn.py::failover_pick_and_join
  │                 └─ promotes trailing VERDICT: lines from read-only seats to kind="verdict"
  └─► board / view (board.py::SwarmApp) ──reads──► store.py + worker logs (PickerScreen <-> BoardScreen)
```

## Invariants & Seams

- **macOS sandbox exit 4:** `spawn.py::refuse_if_sandboxed` exits `4` before joining or stopping anyone inside Seatbelt (children cannot drop Seatbelt).
- **Single-instance PID lock & readiness:** `worker.py::Worker.lock` owns `<state_dir>/<room>/<agent>.pid`; `SWARM_HANDOFF_READY` signals startup readiness for failover and `swarm restart`.
- **Fail-closed verifier quorum:** `store.py::collect_verdicts` expects every non-retired read-only verifier on the roster plus any declared `panel_state:<track>` expected lenses (preserved across `roll_room` and `panel clean`; evaluated at declared `head_sha` when `sha is None`).
- **Held verdicts on room roll:** `store.py::roll_room` copies latest verdicts with `cc=to` and `origin_id`/`origin_hops` so `collect_verdicts` preserves history without waking post-roll joiners.
- **Worker identity boundary:** `worker.py` exports `SWARM_AGENT`; `cli.py::_worker_scope_error` blocks cross-agent impersonation and reserved kinds.
- **Private member fields:** `store.py::PRIVATE_FIELDS` strips internal fields (`replay_floor`, `auto_seat`, `spawn_base`, `spawn_coordinator`, `SESSION_FIELDS`) from `list_roster` and board views.

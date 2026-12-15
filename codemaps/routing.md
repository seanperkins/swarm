# Routing, Spawning, Lenses & Preflight

> Generated: 2026-12-08 | Base commit: 69d5906 | Token-lean codemap

Sources: `src/swarm/spawn.py`, `src/swarm/config.py`, `src/swarm/headroom.py`, `src/swarm/usage_live.py`, `src/swarm/local.py`, `src/swarm/lenses.py`, `src/swarm/panel.py`, `src/swarm/panel_cmd.py`, `src/swarm/mutate.py`, `src/swarm/rates.py`, `src/swarm/ratings.py`.

## Spawn & Restart Flow (`src/swarm/spawn.py`)

| Entry / Helper | Behavior |
|---|---|
| `spawn.py::run_spawn` | Refuses sandbox (exit 4) & duplicate pid (exit 3) -> `_resolve_spawn_options` -> `pick_and_join` -> `post_brief` -> `start_worker` (detached `python -m swarm ... worker`) |
| `spawn.py::_resolve_spawn_options` | Resolves `--lens`, defaults/promotes `--role` (`verifier-lite` -> `verifier` when lens `min_role == "verifier"`), rejects writing roles with `--lens`, inherits `role`/`lens`/`lens_needs_tools`/`no_snapshot` on manual respawn |
| `spawn.py::pick_and_join` | Prefetches quota scores OUTSIDE locks -> acquires `k_spawn_lock(room)` + ordered `k_pool_lock(pool)` (`spawn_locks`) -> `pick_seat` -> `_write_lens_file` -> `join_or_rejoin` |
| `spawn.py::join_or_rejoin` | Joins or updates member hash (preserving cursor on rejoin); persists `effort`, `spawn_base`, `spawn_coordinator`, `auto_seat`, `lens`, `lens_needs_tools`, `no_snapshot` |
| `spawn.py::failover_pick_and_join` | Re-runs seat picking under locks with `preserve_stop=True` and stamps `failover_at` cooldown |
| `spawn.py::run_restart` | Refuses sandbox -> verifies member, pid file, `_verify_worker_pid` (with rolled-room support), `waiting` state (unless `--force`), seat & local-only validity -> SIGTERM + `_wait_for_exit` (15s default) -> `join_or_rejoin` (preserves `auto_seat` & `verified`) -> `launch_worker` with `SWARM_HANDOFF_READY` -> `_wait_for_restart_confirm` |

## Seat Selection & Vendor Diversity (`src/swarm/config.py`)

- `config.py::load`: reads `$SWARM_CONFIG` or `~/.config/swarm/config.yaml` (seats, models, roles, bands, penalties, local hours, headroom).
- `config.py::choose` / `choose_local`: filters seats by role band, `needs_tools` (`has_tools`), and blocks; honors ordered `lenses.<lens>.prefer` / `roles.<role>.prefer` seat/model priority lists (admitting preferred local seats even outside `local.roles`); ranks by `seat_rank` (headroom score, spread penalty, `vendor_dock` for cross-vendor diversity across `track_vendors`, `panel_vendors`, and `vendor_load`).
- `config.py::is_readonly_role` / `is_writer_member`: distinguishes verifiers (`writes: false`) from builders; `resolve_model` expands codex `*` wildcards.

## Headroom & Local Inference

| Module | Symbols | Purpose |
|---|---|---|
| `src/swarm/headroom.py` | `scores`, `readings`, `read_claude`, `read_codex`, `read_agy`, `refresh_clouds`, `run_tee`, `detect` | Computes projected unused % at reset per seat pool; caches Claude status-line JSON (`tee`), Codex rollout logs, and `agy -p /quota` |
| `src/swarm/usage_live.py` | Live usage probes | Invokes Claude `/usage` and Codex app-server when cached readings are stale |
| `src/swarm/local.py` | `status`, `pool_usage`, `get_mode`, `only_violation`, `pick_only`, `cmd_local` | Probes local OpenAI-compatible servers (with per-seat `probe_timeout`, default 2s), tracks shared pool slots across rooms, enforces room modes (`prefer`/`only`/`off`) |
| `src/swarm/rates.py`, `ratings.py`, `ratings_fetch.py` | `rates`, ratings loader/fetcher | Token pricing & Artificial Analysis quality index for band ranking |

## Verifier Lenses & Deterministic Preflight

| Module | Symbols | Purpose |
|---|---|---|
| `src/swarm/lenses.py` | `resolve_lens`, `list_lenses`, `cmd_lenses`, `Lens`, `LensError` | Loads 11 bundled (`prompts/lenses/*.md`, including `deslop` & `chaos`), user (`$SWARM_LENSES_DIR` / `~/.config/swarm/lenses`), or explicit-path lenses; parses frontmatter (`needs_tools`, `min_role`, `label`) via symlink-safe fd reads |
| `src/swarm/panel.py` | `check_diff`, `check_plan`, `cmd_panel_check`, `_select_diff_lenses`, `hardened_git` | Deterministic diff/plan preflight: merge-base diff + untracked files, tracked `120000`/`160000` symlink/gitlink fail-closed check, closed-vocab `slop_signals`/`chaos_signals`, signal+size gated lens selection (`min_code_lenses=2`) |
| `src/swarm/panel_cmd.py` | `cmd_panel`, `add_arguments`, `cleanup_room_panel_worktrees` | One-command gauntlet (`check`/`spawn`/`reverify`/`clean`): immutable per-SHA detached worktrees with two-hop symlink escape checks, roll-safe `panel_state:<track>`, unified pre-checked retargeting with auto-pruning of unused superseded worktrees, multi-repo `--all-repos` / `swarm done` cleanup, injection-safe briefs |
| `src/swarm/mutate.py` | `run_mutations`, `cmd_mutate`, `extract_candidates`, `OPERATOR_RE`, `ALLOWED_OPERATORS` | Zero-LLM diff-scoped mutator: `.py` `tokenize`+`ast.parse` & masked non-Python extraction, `O_NOFOLLOW` `ls-files` staging with clean-tree TOCTOU binding, pristine per-run scratch copies, per-file canary provenance, `killpg` timeout containment |

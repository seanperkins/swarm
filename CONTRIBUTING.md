# Contributing to thebees

## Keep embedded skills, prompts, and docs in sync

Whenever a feature is added, changed, or removed, update the embedded skills, worker/lens prompts, and reference docs in the **same commit or PR**. Coding agents read these files directly at runtime - stale skills cause coordinators and workers to miss flags, misuse commands, or break presence and wakeup rules.

Check every row that touches your change:

| Surface | Files to update |
|---|---|
| Coordinator workflow, spawning, `thebees restart`, watching/waiting, presence, verification, reaping, wakeups, room roll | `skills/thebees/SKILL.md` |
| Joining rooms, `thebees wait` / `poll` / `watch.sh`, addressing (`--to`, `--cc`, `--kind`), verdicts, notes, search | `skills/rooms/SKILL.md`, `skills/rooms/scripts/watch.sh` |
| Headroom meters, seat/model/role selection, local inference seats, rates/ratings, cost/compaction settings | `skills/headroom/SKILL.md` |
| Cross-engineer coordinator mesh (`thebees queens`), hub config, trust boundary | `skills/queens/SKILL.md`, `docs/queens.md` |
| Autonomous metric hillclimbing (`thebees climb`), evaluator/adapter contract, worker/referee/stretch prompts | `skills/climb/SKILL.md`, `src/thebees/prompts/climb_*.md`, `examples/climb-studio-adapter.sh` |
| Behavior expected of spawned headless workers and verifiers | `src/thebees/prompts/worker.md` |
| Built-in verifier lenses (`thebees lenses`, `thebees panel-check`, `--lens`) | `src/thebees/prompts/lenses/*.md`, `src/thebees/lenses.py`, `src/thebees/panel.py` |
| Reference docs & starter config | `docs/cli.md`, `docs/seats.md`, `docs/board.md`, `docs/setup.md`, `docs/queens.md`, `docs/architecture.md`, `examples/config.yaml`, `examples/global-rules.md` |
| Agent architecture maps (after structural changes) | `codemaps/architecture.md` and the matching `codemaps/<subsystem>.md` |

Notes:
- `thebees init --link-skills` symlinks `skills/*` directly into `~/.agents/skills/` (and agent skill dirs), so skill edits apply immediately once saved.
- `src/thebees/prompts/*.md` and `src/thebees/prompts/lenses/*.md` are bundled as package data (`pyproject.toml`), so reinstall (or use an editable install) after editing them or Python modules.

## Development & testing

Requires Python 3.10+ and a local Redis server for E2E tests (`./examples/start-redis.sh`).

```bash
# Editable install with dev dependencies (fakeredis[lua], pytest, pytest-xdist)
pip install -e ".[dev]"

# Full unit + Redis E2E suite, parallel (matches CI in .github/workflows/ci.yml)
THEBEES_TEST_REQUIRE_REDIS=1 THEBEES_TEST_URL=redis://127.0.0.1:6379/15 \
  PYTHONPATH=src:tests:. python -m pytest -n auto tests

# The stdlib entry point still works, serially
THEBEES_TEST_REQUIRE_REDIS=1 THEBEES_TEST_URL=redis://127.0.0.1:6379/15 \
  PYTHONPATH=src:tests:. python -m unittest discover -s tests -v

# Targeted tests (unit/fake-Redis classes run without a live Redis server)
PYTHONPATH=src:tests:. python -m unittest tests/test_config.py tests/test_blocks.py -v

# Pull latest commits and rebuild the installed `thebees` CLI
thebees selfupdate          # or: uv tool install --reinstall .
```

## Pull requests

- Add or update tests under `tests/` for every behavioral change (E2E against Redis when touching streams, locks, spawning, restarting, or room rolls).
- Keep `codemaps/` and `docs/` current when adding commands, modules, or Redis fields; put internal member hash keys in `store.PRIVATE_FIELDS`.
- Verify the relevant unit and Redis E2E tests pass before pushing; CI runs the full suite on Python 3.10 and 3.12 against `redis:7-alpine`.

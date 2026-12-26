<div align="center">

<img src="docs/icon.png" width="128" alt="Headroom icon">

# Headroom

**A tiny macOS menu bar app that shows 5-hour and 7-day usage across Claude Code, Codex, and Antigravity, and which subscription `thebees` says to spend next.**

![macOS 14+](https://img.shields.io/badge/macOS-14%2B-111?style=for-the-badge&logo=apple)
![Swift 6](https://img.shields.io/badge/Swift-6-f05138?style=for-the-badge&logo=swift&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/deps-0-2ea44f?style=for-the-badge)

<img src="docs/screenshot.png" width="580" alt="Headroom compact matrix panel with ring gauges, colored menu bar rings, and inline model speed telemetry">

</div>

## How it works

Headroom is a display. `thebees` reads the quotas, applies reserves and blocks, scores every seat, and picks the best account. The app runs one command and draws the answer.

```
 Headroom.app                          thebees (Python)
 ────────────                          ────────────────
 open / timer ─▶ thebees headroom --cloud-only --json            ─▶ cached readings
 ⌘R           ─▶ thebees headroom --cloud-only --refresh --json  ─▶ live zero-token reads
              ◀─ one JSON object, schema 1: accounts[], best, vendors[]
 draws rows, rings, and pills in the order thebees sent them
```

The app holds no parsing, grouping, sorting, or scoring logic. It used to carry its own parsers, and one `/usage` format change broke both copies (thebees #85 and STRML/headroom #5). Now a format change is fixed once, in `thebees`.

## Set up

1. Install `thebees` (see the [repository README](../../README.md)).
2. Run `thebees init` in a terminal. It writes `~/.config/thebees/config.yaml` with a seat for each harness it finds on your `PATH`.
3. Check the result with `thebees headroom --cloud-only`. Headroom shows the same accounts, in the same order.
4. Build and install the app with `scripts/install.sh`.

Headroom finds `thebees` on your login shell's `PATH`. It also reads `THEBEES_CONFIG`, `THEBEES_STATE_DIR`, `CLAUDE_CONFIG_DIR`, and `CODEX_HOME` from that shell, so the app sees what your terminal sees. If `thebees` lives somewhere else, set its path in **Settings**.

To change accounts, weights, or reserves, edit the `thebees` config: **Settings → Open thebees config…** opens it. Seat options are documented in [docs/seats.md](../../docs/seats.md).

## What you get

| | |
|---|---|
| **Compact matrix** | Aligned `SUBSCRIPTION`, `5-HOUR`, `7-DAY`, and `HEADROOM` columns with thin ring gauges and reset countdowns. Inactive 5-hour windows collapse to `—`. A window whose reset already passed shows `(rolled)`. |
| **Always-on menu bar modes** | Pick **Vendor Rings** (default, one ring per vendor), **2x2 Micro Rings**, **Single Concentric**, **Ring + Best %**, or two pinned accounts as rings or bars. Semantic colors or a monochrome template. |
| **State at a glance** | A row shows `reserve` when the account is inside its `reserve_pct`, `throttled` at a limit or under the floor, `failed` with the meter's error when a read failed, and a `blocked` badge when `thebees` will not pick it. |
| **Shared accounts** | Seats that share one account draw as one row. The tooltip lists each seat's score when they differ. |
| **Model speed (optional)** | When [`search-sessions`](https://github.com/STRML/search-sessions) is installed, shows per-model decode rate (`t/s`), `vs prev` delta, TTFT, and 14-day sparklines below the quota matrix. |
| **Click or press Return to copy** | Clicking a row copies that account's launch command. `⌘C` copies the best account's command. |
| **Keyboard** | `↑` / `↓` move between rows, `Return` copies the focused row, `⌘R` refreshes live, `Esc` closes. |

## When something is wrong

| Header shows | Cause | Fix |
|---|---|---|
| `thebees not found` | No `thebees` on the login shell's `PATH`, or the path in Settings is not executable | Install `thebees`, or set its path in Settings |
| `Update thebees` | The installed `thebees` predates `--cloud-only`, `--refresh`, or the `schema` key | `thebees selfupdate` |
| `Update Headroom` | `thebees` reports a schema newer than 1 | Rebuild the app from this directory |
| `thebees failed` plus a message | `thebees` exited non-zero, for example on a malformed `config.yaml` | Run `thebees headroom --cloud-only` in a terminal and fix what it reports |
| `thebees timed out` | No answer within 20 seconds | The last good reading stays on screen with an amber `Stale` chip and a growing age; press `⌘R` to retry |
| `Refresh in progress elsewhere` | `⌘R` found another process already refreshing that account | Headroom re-reads at 3 and 13 seconds and clears the banner once the reading advances |
| `Live refresh failed for <account>` | `⌘R` ran the account's live meter and it failed, so the numbers shown are the cached ones | Hover the row for the meter's error; the banner clears when a newer reading arrives |
| `Using fallback environment` (footer) | The login shell did not answer within 3 seconds, or exited non-zero | Nothing; the app used a standard `PATH` and retries the capture on the next refresh |

## Migrate from the standalone Headroom

Earlier builds discovered accounts on their own and read `~/.config/headroom/config.json`. That file is no longer read, and nothing is discovered automatically. Move each setting into `~/.config/thebees/config.yaml`.

| Standalone Headroom | `thebees` config |
|---|---|
| Auto-discovered `~/.claude-work` profile | A seat with `account: claude-work` (the directory name without the leading dot) |
| `seats.<id>.weeklyReservePct: 80` | `seats.<name>.reserve_pct: 80` |
| `seats.<id>.weight: 0.5` | `seats.<name>.weight: 0.5` |
| `dailyPacePct`, `floorPct` | `headroom: {daily_pct: 14, floor_pct: 5}` |
| `staleAfterSeconds` | `headroom: {refresh_minutes: 10}` |
| `subscriptions[]` with `configDir` or `binary` | A seat whose `launcher` sets `CLAUDE_CONFIG_DIR` or `CODEX_HOME`, or names the binary |
| `deferWhileUsable`, `vendorBonus`, `bonus`, `label`, `subtitle`, `disabled`, `hidden` | Removed. To hide an account, delete its seat. |

A second Claude account that keeps 80% of its week in reserve:

```yaml
seats:
  claude: {kind: claude}
  claude-work:
    kind: claude
    launcher: [env, CLAUDE_CONFIG_DIR=/Users/you/.claude-work, claude]
    account: claude-work
    reserve_pct: 80
    weight: 0.5
headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 10}
```

Run `thebees init` first if you have no config. Then add the seats that auto-discovery used to find. Menu bar pins for the two-account modes are keyed by the new account IDs, so pick them again in Settings.

## Model speed (optional, via `search-sessions`)

If [`search-sessions`](https://github.com/STRML/search-sessions) is in `~/.cargo/bin`, `~/.local/bin`, `/opt/homebrew/bin`, or `/usr/local/bin`, Headroom adds a **Model Speed** section under the quota matrix. When `search-sessions` is not installed (or has no speed samples), nothing changes.

| Behavior | Detail |
|---|---|
| Default view | Picks the top 6 models by recency-weighted daily pace (2-day half-life over each model's span since first seen), reserves one slot for the top newly appeared model (first seen within 3 days, `≥ 50` steps), and orders them fastest-first so brand-new models show up on day 1 without letting tiny probes crowd out daily drivers. |
| Expand & drill-down | Click `All N ▾` to see every model sorted by `Speed`, `Steps`, `Model`, or `TTFT`. Click any row for its last 7 active days (`R²` / `exact`, E2E ≥2k, TTFT, steps) and context-length TTFT buckets. |
| Refresh cadence | Paints cached telemetry via `search-sessions speed --no-sync --json` (~100 ms), then runs an incremental scan in the background on a 5-minute TTL (or on `⌘R`) without blocking quota reads. |

## Build from source

Requires macOS 14+ and Xcode 16+ (Swift 6). Run these from `apps/headroom-mac/`.

```bash
swift test                                        # client failure matrix, refresh coalescing, schema 1 contract
scripts/install.sh                                # build, sign, and install to ~/Applications/Headroom.app
~/Applications/Headroom.app/Contents/MacOS/Headroom --demo --open-panel   # fixed sample data, no thebees needed
build/Headroom.app/Contents/MacOS/Headroom --demo --open-panel            # the same, from the bundle install.sh built
scripts/release.sh 0.1.0                          # universal build, Developer ID signing, notarized zip
```

The contract test decodes `tests/fixtures/headroom-readings.json`, the same file the Python suite regenerates, so a drift on either side fails CI.

## License

MIT

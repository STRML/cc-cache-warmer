# harness-cache-warmer

A plugin for **Claude Code** and **Antigravity CLI (`agy`)** that keeps an idle session's prompt cache warm for a few cycles, then either compacts it (`/compact`) or writes a curated handoff and clears it (`/clear`) so the fresh session loads the handoff on `SessionStart`.

Formerly `STRML/cc-cache-warmer` (and supersedes `STRML/agy-auto-compact`).

When you leave a session idle past its cache TTL (1 hour on a Claude subscription, 5 minutes on an API key), your next message rewrites the whole context into the cache. On a long session that rewrite is the most expensive turn you send. This plugin sends a short keep-alive prompt before expiry so the next turn reads the cache instead of rewriting it. After `N` pings it either runs `/compact` or saves a curated handoff (using the procedure from [STRML/cc-clear-handoff](https://github.com/STRML/cc-clear-handoff)) and clears the session, so a session you return to later starts cheap instead of rewriting a huge stale context.

> **Requires [cmux](https://github.com/manaflow-ai/cmux), [herdr](https://herdr.dev), herdr-core (`hc`) or tmux 3.2+.** Hooks can't submit prompts or slash commands directly, so the plugin drives the session's own pane. `TERM_PROGRAM` picks the innermost multiplexer (`tmux`, `herdr`), `HC_TERMINAL_ID` picks `hc`, and `CMUX_SURFACE_ID` picks `cmux`. Claude Code must pass `CLAUDE_PID` to hooks (v2.1.214 or later); `agy` walks parent PIDs automatically.

## How it works

```text
you stop typing
      │
Stop hook ──▶ detach timer, wait 2 s for transcript flush
      │       check min_tokens (and cache TTL on Claude Code)
      ▼       sleep delay (Claude: TTL - 5 min; agy: 1800 s)
guards: process alive? session idle? no spinner? input box empty twice (1 s apart)?
      │
      ├─ pings < N ─────────────────▶ send keep-alive prompt ─▶ reply ─▶ Stop arms next
      ├─ pings = N, action=compact ─▶ send /compact ─▶ Stop sees done
      ├─ pings = N, action=handoff ─▶ 1. send idle handoff prompt (no modal)
      │                               2. on next Stop, verify sentinel on disk ─▶ send /clear
      │                               3. restore pre-clear session title
      │                                  Claude: SessionStart loads on /clear
      │                                  agy: send read-only recap prompt so SessionStart loads & waits
      └─ pings > N ─────────────────▶ nothing, until you send a message
```

- **Safe typing:** Enter submits the whole input box, so the plugin presses Enter only while the box reads back its exact text alone (handling line wraps and slash-command autocomplete). If you start typing before Enter lands, it aborts and leaves the text unsent.
- **No unattended work after handoff:** In `handoff` mode, the plugin verifies the handoff file and sentinel exist on disk, then types `/clear`. On Claude Code, `SessionStart` loads the handoff immediately on `/clear`, and returns the pre-clear session title (`custom-title` / `ai-title`, falling back to the handoff topic) as `sessionTitle`, so nothing is typed after `/clear` (needs a Claude Code that applies SessionStart `sessionTitle`; verified on 2.1.339). On `agy`, `SessionStart` only runs on the first user message in a fresh session, so after `/clear` settles the plugin sends a read-only recap prompt that loads the handoff, displays a 1-line recap, and waits without running tools or starting `Next steps`. Once that recap turn ends, the new session restores the pre-clear title (`annotations/<id>.pbtxt` / `conversation_summaries.db`, falling back to the handoff topic) with `/rename`; any prompt you send first cancels it. It never auto-submits `Resume from <path>` while you are away - when you come back, the handoff is already loaded and waiting.
- **No collision with `cc-clear-handoff`:** The handoff procedure is vendored at `vendor/cc-clear-handoff/commands/clear-handoff.md` (no git submodules, no duplicate `/clear-handoff` slash command, no interactive `register.ts` modal). `hooks/handoff-load.py` claims `~/.claude/tmp/pending-handoffs/*.path` via atomic `os.rename`, so having both `cc-clear-handoff` and `harness-cache-warmer` installed never double-injects.
- **Quiet notifications on cmux:** After each keep-alive, `/compact`, or handoff turn, the plugin dismisses cmux notifications on its pane created since the send, leaving earlier unread notifications alone.
- **agy-aware guards:** On `agy`, subagents, swarm workers, and waiting swarm coordinators are skipped automatically, and `CHECKPOINT` records reset measured context size to `0`.

## Install

### Claude Code

```sh
claude plugin marketplace add STRML/harness-cache-warmer
claude plugin install harness-cache-warmer@harness-cache-warmer
```

Migrating from `cc-cache-warmer`: uninstall the old plugin first (`claude plugin uninstall cc-cache-warmer@cc-cache-warmer`).

### Antigravity CLI (`agy`)

Install as a native `agy` plugin:

```sh
agy plugin install https://github.com/STRML/harness-cache-warmer
```

Or link a local clone into `~/.gemini/config/plugins/harness-cache-warmer`:

```sh
git clone https://github.com/STRML/harness-cache-warmer.git
mkdir -p ~/.gemini/config/plugins
ln -s "$PWD/harness-cache-warmer" ~/.gemini/config/plugins/harness-cache-warmer
```

Migrating from `agy-auto-compact`: remove the `"auto-compact"` block from `~/.gemini/config/hooks.json` and delete `~/.local/bin/agy-auto-compact`.

## Config

Edit `~/.config/harness-cache-warmer/config.json` (or point `HARNESS_CACHE_WARMER_CONFIG` at another path). The config is re-read when each timer fires, so toggling `compact` vs `handoff` takes effect without restarting open sessions.

```json
{
  "action": "handoff",
  "claude": {
    "pings": 3,
    "min_tokens": 50000
  },
  "agy": {
    "pings": 0,
    "min_tokens": 200000,
    "delay": 1800
  }
}
```

| Key | Default (`claude`) | Default (`agy`) | Meaning |
|---|---|---|---|
| `action` | `"compact"` | `"compact"` | End-of-cycle action: `"compact"` or `"handoff"`. |
| `disabled` | `false` | `false` | Set `true` to disable without uninstalling. |
| `pings` | `3` | `0` | Keep-alive pings before the end-of-cycle action. |
| `min_tokens` | `50000` | `200000` | Minimum context size worth warming/compacting. |
| `delay` | `null` (TTL - 5 min) | `1800` | Seconds to wait before firing. |

Environment variables override the config file (useful for one-off sessions or tests):

- `HARNESS_CACHE_WARMER_ACTION` (`compact` | `handoff`)
- `HARNESS_CACHE_WARMER_PINGS`
- `HARNESS_CACHE_WARMER_MIN_TOKENS`
- `HARNESS_CACHE_WARMER_DELAY`
- `HARNESS_CACHE_WARMER_DISABLED` (`1` | `0`)
- `HARNESS_CACHE_WARMER_DATA` (state & `warmer.log` directory)
- `HARNESS_CACHE_WARMER_CONFIG` (path to `config.json`)
- `HARNESS_CACHE_WARMER_HC_HOLD` (seconds before dropping a held `hc send`, default `5`; `CC_CACHE_WARMER_HC_HOLD` also works)

Legacy `CC_CACHE_WARMER_*` and `AGY_AUTO_COMPACT_*` environment variables still work as per-harness overrides.

## What it saves

A keep-alive costs one cache read. The turn it saves costs a full 1h cache write. Prices below are Anthropic's API rates for a 180k-token context:

| | Claude Opus 5.5 | Claude Sonnet 5 |
|---|---:|---:|
| Base input | $4.00/MTok | $2.00/MTok |
| 1h cache write (2x) | $8.00/MTok | $4.00/MTok |
| Cache read | $0.20/MTok (0.05x) | $0.20/MTok (0.1x) |
| **Cold resume** (rewrite 180k) | **$1.44** | **$0.72** |
| One keep-alive (read 180k, plus a short reply) | ~$0.04 | ~$0.04 |
| Warm resume (read 180k) | $0.036 | $0.036 |

## When it does nothing

Each skip is logged to `warmer.log` in the plugin's data directory (`~/.claude/plugins/data/<plugin-id>/` on Claude Code, `$PLUGIN_DATA` or `~/.cache/harness-cache-warmer/` on `agy`).

| Log line | Cause |
|---|---|
| `skip: no supported terminal` | Not inside cmux, herdr, hc or tmux. |
| `skip: no CLAUDE_PID` / `skip: no agy pid` | Could not locate the owning harness process. |
| `skip: claude exited` / `skip: agy exited` | The owning process exited before the timer fired. |
| `skip: no cache info` | Claude transcript has no cache write. |
| `skip: no transcript` | `agy` transcript file does not exist yet. |
| `skip: small context` | Context is below `min_tokens`. |
| `skip: session active` | A message, reply, or `CHECKPOINT` landed after the timer armed. |
| `skip: agent busy` | Spinner detected immediately above the input box. |
| `skip: draft in input` | Text is sitting in the input box. |
| `skip: cannot read screen` | Pane read failed, tmux is in copy mode, or no prompt box is visible. |
| `skip: handoff not armed` | Handoff turn ended without a fresh sentinel + non-empty handoff file on disk, so `/clear` was not sent. |
| `skip: done` | End-of-cycle action already ran; your next message restarts the cycle. |
| `abort: input changed, ping left unsent` | Input box held more than our text after typing; Enter was not pressed. |
| `quiet: none` | No cmux notification showed up within 10 s. |

## Syncing vendored handoff procedure

`vendor/cc-clear-handoff/commands/clear-handoff.md` is vendored from [STRML/cc-clear-handoff](https://github.com/STRML/cc-clear-handoff) (pinned in `vendor/cc-clear-handoff/UPSTREAM`). To refresh it:

```sh
./scripts/sync-handoff.sh [path-to-cc-clear-handoff]
```

## Tests

```sh
python3 -m unittest discover -s tests -v
./tests/e2e.sh
```

Unit tests cover config precedence, `agy` transcript/box/subagent/swarm parsing, and the dual-harness `SessionStart` loader (`hooks/handoff-load.py`). `tests/e2e.sh` runs one end-to-end scenario per failure-matrix row in [docs/PLAN.md](docs/PLAN.md) against fake `cmux`, `herdr`, `hc`, and `tmux` binaries.

## License

MIT

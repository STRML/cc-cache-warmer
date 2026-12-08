# Plan: harness-cache-warmer

Keep an idle Claude Code or Antigravity (`agy`) session's prompt cache warm for a few cycles, then either compact it (`/compact`) or write a curated handoff and clear it (`/clear`). Requires `cmux`, `herdr`, `hc` or `tmux`: the plugin drives the session's own pane.

## Flow

```text
Stop hook ──▶ kill old timer
              ├─ handoff_pending exists? ──▶ spawn clear-handoff worker:
              │                              wait 2 s, verify fresh sentinel + non-empty handoff,
              │                              read pre-clear session title,
              │                              guards pass? ─▶ type /clear
              │                                (Claude: SessionStart loads it and returns sessionTitle;
              │                                 agy: recap prompt ─▶ recap Stop ─▶ /rename <title>)
              └─ otherwise ──▶ spawn timer:
                               wait 2 s for transcript flush, check min_tokens (+ TTL on Claude),
                               sleep(delay) ─▶ guards pass? ─▶ re-read config:
                                 pings < N                  ─▶ send warm prompt, pings++
                                 pings = N, action=compact  ─▶ send /compact, pings++
                                 pings = N, action=handoff  ─▶ mark handoff_pending, send handoff prompt, pings++
                                 pings > N                  ─▶ skip: done

UserPromptSubmit (Claude) / PreInvocation (agy)
          ──▶ ours? keep count & handoff_pending, mark quiet
              else? kill timer, drop handoff_pending, reset count to 0

SessionEnd ──▶ kill timer, drop session state
SessionStart ──▶ hooks/handoff-load.py atomically claims ~/.claude/tmp/pending-handoffs/*.path
                 and injects the handoff (Claude additionalContext or agy injectSteps)
```

## Decisions

- **Single Python 3 stdlib engine (`bin/harness-cache-warmer`):** unifies the original Bash `cc-cache-warmer` and Python `agy-auto-compact`, dropping `jq` and sharing terminal muxing, input-box parsing, spinner checks, double-Enter slash-command fallback, and cmux notification quieting across both harnesses. `bin/cache-warmer` stays as a thin `exec` shim for back-compat.
- **Dual-harness native packaging:** `.claude-plugin/` + `hooks/hooks.json` for Claude Code; root `plugin.json` + `hooks.json` for Antigravity (`agy`).
- **Config file + env overrides:** `~/.config/harness-cache-warmer/config.json` (or `$HARNESS_CACHE_WARMER_CONFIG`), re-read when timers fire so flipping `action: "compact" | "handoff"` takes effect on running sessions. Precedence: `HARNESS_CACHE_WARMER_*` env > legacy `CC_CACHE_WARMER_*` / `AGY_AUTO_COMPACT_*` env > `config[harness]` > `config` top-level > harness defaults.
- **Vendored handoff without submodule traps or plugin collisions:** `vendor/cc-clear-handoff/commands/clear-handoff.md` is tracked directly (refreshed via `scripts/sync-handoff.sh`). No duplicate `/clear-handoff` slash command and no `register.ts` interactive modal. `hooks/handoff-load.py` uses atomic `os.rename` to claim sentinels so it coexists cleanly with an installed `cc-clear-handoff` plugin.
- **Safe auto-clear on idle handoff:** after the handoff turn finishes, `Stop` verifies a fresh (`mtime >= armed_since - 1s`) sentinel pointing to a non-empty file before typing `/clear`. It never auto-submits `Resume from <path>` while idle.
- **Session title preservation across `/clear`:** before typing `/clear`, the worker reads the pre-clear session title (`annotations/<id>.pbtxt` with read-only `conversation_summaries.db` fallback on `agy`; latest `custom-title` then `ai-title` in the transcript JSONL on Claude Code), ignores generic or previously poisoned `Cache-Warmer Handoff...` titles (falling back to the handoff's `# Handoff — <topic>` H1), and restores it without typing into a session it does not own. Claude Code: the title rides beside the sentinel and `handoff-load.py` returns it as SessionStart `sessionTitle`. `agy` hooks cannot set a title, so the new session types `/rename <title>` itself after its recap turn ends, as a normal timer that a real prompt cancels (an agy `/rename` set before a model turn survives the auto-titler, verified 2026-12-08). `RULE_RE` also matches Claude Code's titled top border (`──── Title ─`) so renamed sessions remain readable.
- **Terminal selection:** `TERM_PROGRAM` names `tmux` or `herdr`, else `HC_TERMINAL_ID` selects `hc`, else `CMUX_SURFACE_ID` selects `cmux`.
- **Input-box verification:** walks horizontal-rule pairs bottom-up, matches `❯` (Claude) or `>` (`agy`), rejects screens with a braille spinner in the 4 lines above the box, requires empty box twice across `SETTLE` (1 s), and verifies exact wrapped read-back before Enter (`hc send` pastes and submits in one call).
- **agy filtering:** skips subagents (`parentConversationId`, `rootConversationId != conversationId`, worktree path, non-user transcript head, swarm worker roster), waiting swarm coordinators, `USER_CANCELED`/`ERROR`, and `fullyIdle: false`. `CHECKPOINT` resets measured `context_tokens` to `0`. `handoff-load.py` skips `agy` subagents/swarm workers so they never steal the parent's sentinel.

## Failure matrix

| # | state or input | what the operation does | how it can fail | what the caller is told |
|---|---|---|---|---|
| 1 | Stop, cmux pane, 1h cache, big context | arms timer at 3300 s | spawn blocks the hook | log `armed ttl=3600 delay=3300`; hook exits 0 fast |
| 2 | Stop, 5m cache | arms timer at 240 s | wrong TTL picked | log `armed ttl=300 delay=240` |
| 3 | Stop, not in cmux, herdr, hc or tmux | nothing | | log `skip: no supported terminal` |
| 4 | Stop, no cache fields in transcript | nothing | | log `skip: no cache info` |
| 5 | Stop, context < min tokens | nothing | | log `skip: small context` |
| 6 | Stop twice (re-arm) | kills first timer, arms second | two timers both fire | exactly one send |
| 7 | timer fires, idle, empty input box, pings 0..N-1 | sends warm prompt, pings++ | cmux send fails | log `warm n/N` or `error: send failed` |
| 8 | timer fires, pings = N, action=compact | sends `/compact`, pings++ | | log `compact` |
| 9 | Stop after compact (pings > N) | nothing | loop re-arms forever | log `skip: done` |
| 10 | UserPromptSubmit, user text | resets pings, kills timer | stale timer fires on active session | no send |
| 11 | UserPromptSubmit, text equals `pending` | keeps pings, clears `pending` | counter reset by own ping, warms forever | pings survive |
| 12 | timer fires, a `user` or `assistant` record written after arm | nothing | fires mid-turn | log `skip: session active` |
| 13 | timer fires, draft in input box | nothing | clobbers draft | log `skip: draft in input` |
| 14 | timer fires, `read-screen` fails | nothing | types blind | log `skip: cannot read screen` |
| 15 | SessionEnd | kills timer, removes state dir | orphan timer types into a dead pane | no send |
| 16 | hook stdin is not JSON / missing fields | nothing | hook error shown to user | exits 0, log `error: bad input` |
| 17 | Stop fires before the turn's usage line reaches the transcript | timer waits 2 s, then reads TTL | reads previous turn, or nothing | arms normally |
| 18 | UserPromptSubmit on the first prompt, transcript not created yet | resets count | rejected as bad input | no error |
| 19 | Claude Code appends `away_summary` or metadata while idle | fires normally | every timer skips as `session active` | log `warm n/N` |
| 20 | Stop after our own ping, cmux posts notification | dismisses it | ping leaves unread marker every 55 min | log `quiet: dismissed 1` |
| 21 | same, and an older notification or other-surface one exists | dismisses only >= `sent_at` on this surface | wipes unread notification | older/other kept |
| 22 | Stop after your own prompt | nothing | dismisses your real notification | no `list-notifications` call |
| 23 | Stop after our own ping, no notification arrives within 10 s | gives up | loops forever | log `quiet: none` |
| 24 | you start typing between the two input-box reads | nothing | ping typed into draft | log `skip: draft in input` |
| 25 | you type while the ping is typed | types, no Enter, clears `pending` | Enter submits mixed text | log `abort: input changed` |
| 26 | Claude Code killed without SessionEnd | nothing | ping typed into shell | log `skip: claude exited` |
| 27 | herdr pane | `herdr pane send-text`, `send-keys enter` | | log `warm 1/3` |
| 28 | tmux pane | `tmux send-keys -l`, `send-keys Enter` | | log `warm 1/3` |
| 29 | tmux inside herdr inside cmux | types into tmux | keys land in outer pane | no herdr or cmux call |
| 30 | herdr inside cmux | types into herdr | keys land in cmux surface | no cmux call |
| 31 | log past 1 MB | rotates to `warmer.log.1` | log grows forever | new log under 1 KB |
| 32 | `CLAUDE_PID` names no live process at arm time | nothing | empty start time matches empty | log `skip: claude exited` |
| 33 | you send a message during the settle wait | prompt hook kills timer | ping typed into active turn | no send |
| 34 | Claude Code exits during the settle wait | rechecks process, sends nothing | ping typed into shell | log `skip: claude exited` |
| 35 | you type `❯` while the ping is typed | only leading marker ignored | Enter submits `❯` glued to ping | log `abort: input changed` |
| 36 | tmux pane in copy mode | reads fail, guard skips | ping drives copy-mode bindings | log `skip: cannot read screen` |
| 37 | you type a space into the ping | box mismatches, Enter unpressed | Enter submits broken text | log `abort: input changed` |
| 38 | narrow pane wraps ping at spaces over indented lines | matches line-by-line | wrapped ping never sends | log `warm 1/3` |
| 39 | you type a space beside an existing space in the ping | box mismatches | Enter submits doubled space | log `abort: input changed` |
| 40 | narrow pane splits a word across lines | matches without extra space | mid-word wrapped ping never sends | log `warm 1/3` |
| 41 | herdr-core (`hc`) terminal | `hc read` + single-call `hc send` | `skip: no supported terminal` | log `warm 1/3` |
| 42 | `hc` inside cmux | types into `hc` | keys land in cmux surface | no cmux call |
| 43 | `hc` terminal with a draft in the box | nothing | the ping is pasted into your draft | log `skip: draft in input` |
| 44 | `action=handoff` (config.json) on Claude Code, handoff turn arms sentinel | sends handoff prompt, verifies sentinel on Stop, types `/clear` | hangs on modal or never clears | log `handoff` then `handoff: cleared` |
| 45 | `action=handoff`, handoff turn fails to arm sentinel | does not type `/clear` | clears session and loses context | log `skip: handoff not armed`, no `/clear` |
| 46 | `action=handoff`, user sends real message mid-handoff | cancels `handoff_pending`, resets count | clears active user turn | no `/clear` |
| 47 | `agy` Stop with >= 200k tokens, `pings=0`, `action=compact` | types `/compact` into `>` box | `agy` box not parsed | log `compact`, outputs `{}` |
| 48 | `agy` Stop with `action=handoff`, multi-step handoff turn arms sentinel | keeps `handoff_pending` across tool-call `PreInvocation`s, verifies sentinel on Stop, types `/clear`, sends read-only recap prompt so `SessionStart` emits non-acting `injectSteps` | `PreInvocation` #2 drops `handoff_pending` or session sits un-cleared / blank | log `handoff: cleared` + `handoff: loaded recap`, non-acting `injectSteps` emitted |
| 49 | `agy` screen shows braille spinner above input box | skips | types into busy turn | log `skip: agent busy` |
| 50 | `agy` transcript ends with `CHECKPOINT` | context tokens = 0, skips | re-compacts already-compacted session | log `skip: small context` |
| 51 | `agy` subagent or swarm worker | skips silently | subagent types into parent pane or steals sentinel | no send, no log |
| 52 | live config toggle from `compact` to `handoff` while timer sleeps | re-reads `config.json` at fire time, runs handoff | requires restarting sessions | log `handoff` |
| 53 | `hc send` held on a draft, then you send a prompt | prompt kills timer, whose TERM handler kills the held `hc send` | ping lands in your active turn and resets count | no send |
| 54 | `hc send` held longer than `HC_HOLD` (5 s) | kills `hc send`, drops ping | held send submits into a later turn | log `abort: hc send held` |
| 55 | Claude Code handoff on a titled session (`custom-title` / `ai-title`) | the title goes into `<sentinel>.title` beside the sentinel; `handoff-load.py` claims it with the sentinel and returns `sessionTitle` from SessionStart (source `clear`) | anything typed after `/clear`; a title from another handoff | SessionStart stdout `sessionTitle` |
| 56 | `agy` handoff on a titled session (`annotations/<id>.pbtxt` / `conversation_summaries.db`) | the recap loads first; the recap's PreInvocation moves the stashed title (same agy process only) to the new session's `rename_pending`; the recap Stop arms a same-session timer that types `/rename <title>` | rename before the recap; `pending` left behind (agy `/rename` fires no hook) | log `handoff: loaded recap` then `<new sid> handoff: renamed (<title>)` |
| 57 | user adds a line like `──── text ─` below the plugin's text in the box | titled lines count only as a top edge, so the box is unreadable and nothing is sent | Enter submits the user's extra line with the command | no send |
| 58 | user prompts in the new `agy` session before the rename fires | the real-prompt path in `on_agy_pre_invocation` calls `kill_timers` and removes `rename_pending` | `/rename` typed into the user's turn | no `/rename` send |
| 59 | `agy` recap not sent after `/clear` | the title stash is removed with it | a later recap picks up a stale title | stash file absent |
| 60 | second Enter after a slash-command autocomplete fails | reports failure (post-clear: no `renamed` log; `deliver_text`: rolls back pending state) | logged as sent while the command sits in the box | log `error: send failed` |
| 61 | pre-clear title about the warmer itself ("Cache Warmer Handoff bug fix", "[cache-warmer] ping bug fix") or longer than 120 chars | restored unchanged; only "Cache-Warmer Handoff Recap" counts as poisoned | replaced by the handoff topic or cut short | restored title equals the original |
| 62 | a line inside the box looks like a titled border, with a prompt-prefixed line after it | the box reads as unknown and nothing is sent | the read-back matches only the last part and Enter submits the rest | no send |
| 63 | a full-width rule inside a draft, with more draft below it (including text that starts with `●`) | only agy's exact background-bar shape (`  ● [hh:mm:ss] ...`) may sit between rules below the box; anything else makes it unreadable and nothing is sent | Enter submits the hidden rest of the draft | no send |
| 64 | title with wide or joined emoji (`🚀`, `👩‍💻`, `❤️`) on the titled top border | the bottom edge must be a plain rule as wide as the widest plain rule on screen; a titled top edge is not measured | every renamed session reads as no box | box parsed |
| 65 | title sidecar or recap stash cannot be written | the title is lost, the `/clear` and the recap still go out | an optional title blocks the handoff | handoff proceeds |
| 66 | `/clear` not sent after the sidecar was written | sidecar removed | a later startup in the same cwd takes the title | no sidecar |
| 67 | sentinel re-armed at the same path while a hook claims the old one | sidecars are named by sentinel mtime (ns), so each hook only reads its own | a title crosses to another handoff | unit |
| 68 | recap title stash older than 1 h | dropped | an old title applied to a later recap | unit |
| 69 | plugin disabled while a rename is armed | the rename worker rereads config and stops | `/rename` typed after disabling | unit |
| 70 | screen unreadable after the first Enter on agy `/rename` (no hook acknowledges it) | reported unsent, pending rolled back; `/clear` and `/compact` keep counting as sent so the recap still follows | logged as renamed while the command sits in the box, or a skipped recap | log `error: cannot confirm send` |
| 71 | title with a non-breaking space | read-back compares with the same normalization as the screen, so the rename is sent | the rename never matches and is dropped | unit |

# Redesign: preserve the session title across an idle /clear

Branch: `fix/preserve-session-title-across-clear`. Review gate rounds 1-4 blocked; this plan replaces
the post-clear rename worker.

## Picture

```
before (rounds 1-4)
  old-session worker ─▶ /clear ─▶ [wait] ─▶ /rename T ─▶ [wait] ─▶ agy recap
        └── types into a session it does not own; needs pane claims to be cancelled

after
  Claude: old worker writes <sentinel>.title ─▶ /clear ─▶ SessionStart hook
          (handoff-load.py) returns hookSpecificOutput.sessionTitle = T     no typing
  agy:    old worker writes _recap_title/<pane> ─▶ /clear ─▶ recap (as on main)
          recap PreInvocation (new sid) moves it to <new sdir>/rename_pending
          recap Stop (new sid) arms a same-session timer ─▶ deliver_text("/rename T")
          any real prompt in the new session ─▶ kill_timers (existing gen + SIGTERM)
```

## Findings by the mistake behind them

| Group | Findings (rounds) | Mistake | Step that would have caught it in round 1 | Design change |
|---|---|---|---|---|
| A | C2 cancellation across a session transition (1-4), C8 own submission cancelled (3-4), P2 non-atomic claim (4), P2 reused PID (3) | A worker kept typing into a session it did not own after `/clear` changed the session id. The only shared identity was the pane, and every claim scheme had a new race | Writing down the trust boundary: hooks only cancel work in their own session dir | No cross-session typing. Claude: the title is set by the new session's SessionStart hook (`sessionTitle`, verified on Claude Code 2.1.339, transcript gets `custom-title`). agy: the rename runs as a same-session timer in the new session, cancelled by the existing `kill_timers` path. Claims, `cancel_post_clear_workers` and `agy_prompt_text` are deleted |
| B | C3 optional rename blocks the agy recap (1-3) | The optional step ran before the required one in the same worker | Ordering review: required step first | The recap runs exactly as on main; the rename happens after the recap turn ends, in a separate worker, so it cannot block the recap |
| C | C1 titled border parsed as a box edge (1-3) | Assumed the TUI border shape instead of failing closed | Reading real pane captures | Done in round 4: one candidate box, any mismatch returns None (fixed per round-4 report) |
| D | C5 poisoned-title filter too broad (1-3) | Guessed title shapes without querying the data | Querying conversation_summaries first | Done: matches only `Cache-Warmer Handoff Recap`, the one shape in the data (fixed per round-4 report) |
| E | second-Enter reported as success (1), title truncation (1), deadline vs settle (2) | Unchecked return value; an arbitrary cap; a time window as cancellation | Return-value sweep | Fixed in rounds 2-3; the deadline is gone with group A |

## Verified facts (2026-12-08)

- Claude Code 2.1.339 applies `hookSpecificOutput.sessionTitle` from SessionStart on source `startup` and `clear` (tmux run: the post-`/clear` transcript holds `customTitle` from the hook).
- agy `/rename T` is a local command: one Enter prints `Conversation renamed to: T`, writes `annotations/<id>.pbtxt`, adds no transcript step and starts no model turn, so no PreInvocation clears `pending`. The title survived a later model turn (auto-titler) in both the annotation and `conversation_summaries`.
- agy hook output has only `injectSteps`; no title field.

## Review folded in (fable-review, 2026-12-08)

- The agy recap itself is still typed by the old worker, as on main. Pre-existing, out of scope for this branch; the branch adds no new cross-session typing.
- Rename arming mirrors `handoff_pending`: `on_stop` checks `rename_pending` before the `disabled`/`done` early returns and does not read `own_turn`. A repeat Stop re-arms.
- `rename_pending` is unlinked beside `handoff_pending` on a real prompt (the worker has no SIGTERM cleanup).
- After `/rename` is sent, the worker clears `pending` and `sent_at` under the lock when gen still matches, since no hook will.
- `.title` sidecar holds the handoff path and title as JSON; the hook claims it by rename right after claiming the sentinel and before any early exit, and applies it only when the handoff path matches. Step 1 always writes or unlinks it, so a stale one never survives.
- `_recap_title/<pane>` holds `{owner_start, title}`, is written just before the recap is typed and unlinked when the recap is not sent; the recap branch applies it only when the agy owner start matches. No TTL.
- The run_timer/clear-handoff preamble (flush sleep, gen check, idle wait) is extracted once and shared by the rename worker.
- Claude Code older than `sessionTitle` support ignores unknown fields; README gains the minimum version for title preservation.

## Build steps

1. `run_clear_handoff`: before `/clear`, Claude writes `sanitize_session_title(title)` to `<sentinel>.title` (atomic tmp + rename); agy writes it to `<data>/_recap_title/<pane key>`. Delete `post_claim`.
2. `hooks/handoff-load.py`: after `claim_sentinel`, claim `<sentinel>.title` by rename (same as the sentinel), read it, remove it. Claude: add `sessionTitle` to `hookSpecificOutput` when non-empty and usable. agy: ignore (agy has no title output field).
3. `on_agy_pre_invocation` recap branch (exact `HANDOFF_RECAP_PROMPT` only): move `_recap_title/<pane>` (from `detect_terminal`) to `sdir/rename_pending` if younger than 1 h; otherwise remove it.
4. `on_stop` agy: read `own_turn` before it is unlinked. When it equals the recap prompt and `rename_pending` exists, `kill_timers`, spawn `rename` worker, touch its timer marker.
5. New `run_rename` worker: flush sleep, gen check, settle-and-empty-box check, then `deliver_text(..., "/rename T", None, my_gen=gen)`; unlink `rename_pending` under the lock on any outcome. A real prompt cancels it through `kill_timers`; `deliver_text` already gates on gen.
6. Delete `deliver_claude_rename_after_clear`, the rename part of `deliver_agy_recap_after_clear` (back to main's recap-only body), `claim_post_clear`, `cancel_post_clear_workers`, `agy_prompt_text`, `_flush_own_text`, `_box_holds` if unused, and the hook wiring in `main`.
7. Tests: unit tests for 1-5; e2e rows 55 (Claude: SessionStart output carries `sessionTitle`, no `/rename` typed), 56 (agy: recap, then `/rename` only after the recap Stop), 58 (agy: a user prompt in the new session before the rename timer fires leaves no `/rename`), 59 (rename failure never touches the recap).
8. Real surface: Claude Code 2.1.339 applies a SessionStart `sessionTitle` on source `clear` too (verified 2026-12-08 in tmux: `/clear` wrote `customTitle` from the hook into the new session's transcript). Repeat once with the plugin installed after the rebuild.

## Failure matrix

| # | Trigger | Expected | Must not happen | Evidence |
|---|---|---|---|---|
| 1 | Claude handoff with a custom title | SessionStart (clear) returns `sessionTitle`; transcript gets `custom-title` | anything typed after `/clear` | e2e 55, hook stdout |
| 2 | Claude user types before SessionStart | nothing; the hook only sets the title | title written to another session | no worker exists |
| 3 | two sentinels / concurrent hooks | `.title` claimed by rename with the sentinel, at most once | title applied twice or to the wrong cwd | unit |
| 4 | agy recap turn ends with rename_pending | same-session timer types `/rename T` | rename before the recap | e2e 56 |
| 5 | agy user prompts before the rename fires | `kill_timers` cancels; `rename_pending` removed | `/rename` typed into the user's turn | e2e 58 |
| 6 | agy rename typing fails | log, drop `rename_pending`; recap already done | retries forever, recap blocked | unit, e2e 59 |
| 7 | stale `_recap_title` older than 1 h | removed, unused | an old title applied to an unrelated recap | unit |
| 8 | user's own draft in the box when the rename timer fires | `skip: draft in input`, no send | draft submitted | existing deliver_text guards |
| 9 | poisoned or empty title | no `.title` written | `Cache-Warmer Handoff Recap` restored | unit |

# Redesign: Atomic Session Generation & Held `hc send` Lifecycle

## Blocking findings from rounds 1–4

All 8 blocking findings across rounds 1–4 reduce to three root causes:

| Group | Rounds & Findings | Underlying mistake |
|---|---|---|
| **A. Subprocess lifecycle** | R1#1 (handler after `Popen`), R1#2 (completed send treated as cancelled), R1-P2#1 (leader-only wait), R1-P2#2 (`inf` hold timeout) | Process-group lifetime, signal handler installation, exit-code inspection, and timeout bounds were split across ad-hoc checks. |
| **B. State ownership & concurrency** | R1#3 (rollback clobbers user reset), R1#4 / R2#1 / R3#1 (cancelled or failed worker deletes replacement state), R2#2 (completed worker clobbers prompt reset), R4#1 (own prompt hook invalidates in-flight `hc` send before `pings` commits) | State transitions checked separate files (`timer.<pid>`, `pings`, `send_owner`) without a single monotonic ownership epoch, and conflated *own prompt consumption* with *cancellation*. |
| **C. Test coverage** | R1#5 (row 53 could pass without starting `hc send`) | Cancellation test asserted absence of side effects without proving `hc send` actually started. |

## Design changes

### 1. External state lock (`<data_dir>/.session.lock`) + non-colliding UUID generation (`<sdir>/gen`)

All session state transitions run under an exclusive `fcntl.flock` on `<sdir.parent>/.session.lock` (never held across `sleep`, `hc_submit`, `type_text`, or `press_enter`):

- **Single lock file outside `sdir`:** `.session.lock` lives in `data_dir(harness)` and is never deleted by `SessionEnd` (no unlinked-inode race, no per-session lock file accumulation). `session_lock(sdir)` never calls `sdir.mkdir()` and fails closed (raises `OSError`) if lock acquisition fails.
- **Non-colliding UUID `gen`:** `<sdir>/gen` stores a fresh `uuid.uuid4().hex` token (failing closed on write error), so even across `SessionEnd` and wall-clock adjustments a recreated session can never collide with an old worker's `my_gen`.
- **Who increments `gen`:** ONLY `kill_timers(sdir)` (always called unconditionally under `session_lock`, even when no `timer.*` file exists — invoked by `on_stop` re-arm, real user prompts in `on_claude_prompt` / `on_agy_pre_invocation`, and `on_session_end`).
- **Who NEVER increments `gen`:** our own matching prompt hook (`prompt == pending` in `on_claude_prompt`, `is_own_pending` in `on_agy_pre_invocation`).
- **Eager `pending_pings` commit on own prompt:** Alongside `pending`, `deliver_text` writes `pending_pings = str(next_pings)` (when `next_pings is not None`). When our own prompt hook consumes `pending`, it atomically commits `pings = pending_pings` and unlinks `pending_pings` without bumping `gen`. That ensures even if our own turn finishes and fires `on_stop` *before* `hc_submit` returns, `on_stop` already sees the updated `pings` count.
- **Worker ownership rule:**
  1. `on_stop` holds `session_lock` while calling `kill_timers(sdir)`, spawning the worker, and touching `timer.<tpid>`. Workers check `still_current(sdir)` and read `my_gen = read_gen(sdir)` under `session_lock`, eliminating startup races when `FLUSH=0`.
  2. Before any unlocked terminal I/O (`hc_submit`, `type_text`, `press_enter`), the worker holds `session_lock`, verifies `sdir.is_dir()` and `still_current(sdir)` and `read_gen(sdir) == my_gen`, and writes `pending`, `pending_pings` (if `next_pings is not None`), `sent_at`, and optional `handoff_pending`.
  3. After unlocked I/O finishes, the worker re-acquires `session_lock` and checks `sdir.is_dir() and read_gen(sdir) == my_gen`:
     - If false: a real prompt, `SessionEnd`, or newer timer superseded this worker. Touch **zero** shared files and exit.
     - For `hc`:
       - On `"ok"`: if `pending_pings` still exists (own prompt hook hasn't committed yet), commit `pings = next_pings` and unlink `pending_pings`; unlink `timer.<pid>`; return `True`.
       - On `"held"` / `"error"` / `"cancelled"`: unlink `pending`, `pending_pings`, `sent_at`, `handoff_pending` (if ours) **only if `(sdir / "pending").exists()`** (so if our own prompt hook already consumed `pending`, we never undo committed state); unlink `timer.<pid>`; return `False`.
     - For non-`hc`:
       - `_cleanup_owned()` (on `type_text` / `session_idle` / read-back abort) runs under `session_lock`, gated on `sdir.is_dir() and read_gen(sdir) == my_gen and (sdir / "pending").exists()`.
       - Before `press_enter`: under `session_lock` with `sdir.is_dir() and still_current(sdir) and read_gen(sdir) == my_gen`, commit `pings = next_pings`, unlink `pending_pings`, and unlink `timer.<pid>`.
       - On `press_enter` failure: under `session_lock`, roll back `pings = prev_pings` and unlink `pending`/`sent_at`/`handoff_pending` **only if `sdir.is_dir() and read_gen(sdir) == my_gen and (sdir / "pending").exists()`**.
       - On slash-command second Enter: check `sdir.is_dir() and read_gen(sdir) == my_gen and (sdir / "pending").exists()` under `session_lock`.
  4. In `run_clear_handoff`, every `unlink_quiet(handoff_pending)` runs under `session_lock` gated on `sdir.is_dir() and read_gen(sdir) == my_gen`.

This removes `<sdir>/send_owner` completely and rules out every Group B race by construction.

### 2. Process-group `hc_submit` with pre-installed `SIGTERM` handler

- Validate `HC_HOLD` with `math.isfinite(val) and val > 0` (fallback `5.0`).
- Install the `SIGTERM` handler **before** `subprocess.Popen(..., start_new_session=True)`.
- `_terminate_proc(proc)` signals the entire process group (`os.killpg(pgid, SIGTERM)`), waits until both `proc.poll() is not None` and `os.killpg(pgid, 0)` raises `ProcessLookupError` (up to `0.3s`), then escalates to `SIGKILL` on the process group.
- The wait loop tracks the entire process group (`_pgroup_done(proc)`), and `hc_submit` only reports `"ok"` when the process group had already exited with `returncode == 0` *before* `hc_submit` sent `SIGTERM` (a held `hc` that traps `SIGTERM` and exits `0` is still `"held"` / `"cancelled"`).

### 3. Non-vacuous E2E + deterministic concurrency unit tests

- E2E rows 53–54 record fake `hc send`'s PID in `FAKE_HC_STARTED` (`$T/hc-started`) before sleeping, and verify via `pid_dead` that both `os.kill(pid, 0)` and `os.killpg(pid, 0)` raise `ProcessLookupError` (`ESRCH`).
- Unit tests in `tests/test_unit.py` directly exercise:
  1. Own `UserPromptSubmit` (and even a fast `Stop`) running *while* `hc_submit` is still in flight → `pending_pings` commits `pings` cleanly, `hc_submit` returning `"ok"` does not double-count or lose the increment.
  2. Real user prompt running *while* `hc_submit` is held → `gen` bumped + `pings` reset to `0` → cancelled worker touches zero shared files.
  3. Real prompt + replacement worker starting while old non-`hc` `press_enter` fails → `gen` bumped → old rollback leaves replacement's `pings`, `pending`, `sent_at`, and `handoff_pending` untouched.
  4. `SessionEnd` removing `sdir` while a worker finishes → worker acquiring `<sdir>.lock` sees `not sdir.is_dir()` and does not recreate `sdir`.

## Failure matrix

| Scenario | Interleaving | `gen` before → after | Result |
|---|---|---|---|
| `hc send` succeeds, own `UserPromptSubmit` fires before `hc_submit` returns | hook commits `pending_pings → pings`, consumes `pending` (no `gen` bump) | `g → g` | `pings` incremented once, `quiet` armed |
| `hc send` succeeds, own prompt + fast `Stop` both fire before `hc_submit` returns | hook already committed `pings`; `on_stop` sees updated `pings` and bumps `gen`; worker sees `gen != my_gen` and exits | `g → g+1` | `pings` accurate, `/compact` does not re-arm |
| `hc send` held, real user prompt fires | hook bumps `gen`, kills timer, resets `pings=0` | `g → g+1` | `hc` group killed, worker touches zero state |
| `hc send` held past `HC_HOLD` (not consumed) | deadline hits, `_terminate_proc` kills group (`rc != 0`) | `g → g` | `pending`/`pending_pings`/`sent_at`/`handoff_pending` cleaned, `abort: hc send held` logged |
| `hc send` exits `0` right at deadline or `SIGTERM` | `_terminate_proc` sees `rc == 0` | `g → g` (or `g+1` if user prompt) | commits if `gen == g`; no clobber if `gen != g` |
| `SIGTERM` arrives before `Popen` completes | `_on_term` sets `term_received=True` | `g → g+1` | never spawns (or immediately kills group), touches zero state |
| Non-`hc` `press_enter` fails after replacement worker starts | replacement bumped `gen` via `kill_timers` | `g → g+1` | old worker skips rollback; replacement state intact |
| Non-`hc` `press_enter` fails with no intervening prompt | `gen` unchanged, `pending` still present | `g → g` | `pings` rolled back, `pending`/`sent_at`/`handoff_pending` cleaned |
| `SessionEnd` removes `sdir` while worker runs | `on_session_end` holds `<sdir>.lock` and deletes `sdir` | `sdir` gone (new session gets `time_ns`) | worker sees `not sdir.is_dir()`, never recreates `sdir` |
| `HARNESS_CACHE_WARMER_HC_HOLD=inf` or `nan` | `math.isfinite` rejects | n/a | falls back to `5.0` s |

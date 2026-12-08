#!/usr/bin/env bash
# shellcheck disable=SC2317,SC2329,SC2016 # helpers run indirectly through check "$@" (older shellcheck calls it SC2317); eval conditions expand when checked
# E2E tests for bin/harness-cache-warmer. One scenario per failure-matrix row in docs/PLAN.md.
# Fake cmux, herdr, hc and tmux on PATH record every call. Artifact: tests/out/results.txt.
set -uo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
WARMER="$ROOT/bin/harness-cache-warmer"
LOADER="$ROOT/hooks/handoff-load.py"
OUT="$ROOT/tests/out"
rm -rf "$OUT" && mkdir -p "$OUT"
RESULTS="$OUT/results.txt"
: >"$RESULTS"
FAILS=0
SLEEP=2 # timer sleep seconds used by every armed timer
FLUSH=2 # timer waits this long for the transcript before reading it
SETTLE=1 # timer reads the input box twice, this far apart

# Fake cmux, herdr, hc and tmux: one script under four names. It draws Claude
# Code's (`❯ `) or agy's (`> `) input box from $FAKE_BOX. Typed text lands in
# the box, Enter clears it. cmux calls are logged bare, others with tool name.
FAKE="$OUT/fake-terminal"
cat >"$FAKE" <<'EOF'
#!/usr/bin/env bash
name=$(basename "$0")
[ "$1" = --json ] && shift
op=call text=
case $name in
  cmux) case $1 in
      read-screen) op=read ;;
      list-notifications) cat "$FAKE_NOTES"; exit 0 ;;
      send) op=type text=$4 ;;
      send-key) op=enter ;;
    esac ;;
  herdr) case $2 in
      read) op=read; [ "$4 $5" = "--source detection" ] || FAKE_SCREEN_FAIL=1 ;; # visible follows the scrollback viewport
      send-text) op=type text=$4 ;;
      send-keys) op=enter ;;
    esac ;;
  hc) case $1 in
      read) op=read ;;
      send) op=send; [ -z "${FAKE_HC_STARTED:-}" ] || printf '%s\n' "$$" >"$FAKE_HC_STARTED"; [ -z "${FAKE_HC_HOLD:-}" ] || sleep "$FAKE_HC_HOLD" ;; # paste and Enter in one call; FAKE_HC_HOLD: held on a draft
    esac ;;
  tmux) case $1:$4 in
      display-message:*) echo "${FAKE_TMUX_MODE:-0}"; exit 0 ;;
      capture-pane:*) op=read ;;
      send-keys:-l) op=type text=$5 ;;
      send-keys:Enter) op=enter ;;
    esac ;;
esac
case $op in
  read)
    [ -n "${FAKE_SCREEN_FAIL:-}" ] && exit 1
    n=$(($(cat "$FAKE_READS" 2>/dev/null || echo 0) + 1))
    echo "$n" >"$FAKE_READS"
    [ "$n" = "${FAKE_TYPE_ON_READ:-}" ] && printf h >>"$FAKE_BOX"
    rule=────────────────────────────────
    box=$(cat "$FAKE_BOX")
    case ${FAKE_WRAP:-} in
      word) box=$(printf '%s' "$box" | fold -s -w 30 | sed -e 's/ $//' -e '2,$s/^/  /') ;;
      hard) box=$(printf '%s' "$box" | fold -w 30 | sed '2,$s/^/  /') ;;
    esac
    prefix=${FAKE_PROMPT_PREFIX:-'❯ '}
    header=${FAKE_HEADER:-'  ⎿  done'}
    printf '%s\n\n%s\n%s%s\n%s\n  status line\n' "$header" "$rule" "$prefix" "$box" "$rule"
    exit 0 ;;
  type)
    [ -n "${FAKE_USER_SPACE:-}" ] && text="${text:0:FAKE_USER_SPACE} ${text:FAKE_USER_SPACE}"
    printf '%s%s' "$text" "${FAKE_USER_TYPES:-}" >>"$FAKE_BOX" ;;
  enter) : >"$FAKE_BOX" ;;
  send) : >"$FAKE_BOX" ;;
esac
[ "$name" = cmux ] && name= || name="$name "
printf '%s%s\n' "$name" "$*" >>"$FAKE_LOG"
EOF
chmod +x "$FAKE"

# Each scenario's stand-in for the owning harness process, killed on exit.
OWNERS=()
trap 'kill "${OWNERS[@]}" 2>/dev/null' EXIT

# setup NAME: fresh home, data dir, config path, fake terminals, empty input box, inside cmux.
setup() {
  T="$OUT/$1"
  mkdir -p "$T/bin" "$T/data" "$T/home" "$T/proj"
  export HOME="$T/home"
  export CLAUDE_PLUGIN_DATA="$T/data"
  export HARNESS_CACHE_WARMER_CONFIG="$T/config.json"
  export FAKE_LOG="$T/calls.log" FAKE_BOX="$T/box.txt" FAKE_READS="$T/reads"
  unset TERM_PROGRAM TMUX TMUX_PANE HERDR_ENV HERDR_PANE_ID HC_TERMINAL_ID
  unset CMUX_BUNDLED_CLI_PATH CMUX_SOCKET_PATH HARNESS_CACHE_WARMER_CMUX_BIN AGY_AUTO_COMPACT_CMUX_BIN
  unset HARNESS_CACHE_WARMER_ACTION HARNESS_CACHE_WARMER_PINGS HARNESS_CACHE_WARMER_MIN_TOKENS
  unset HARNESS_CACHE_WARMER_DELAY HARNESS_CACHE_WARMER_DISABLED HARNESS_CACHE_WARMER_DATA HARNESS_CACHE_WARMER_HC_HOLD
  unset CC_CACHE_WARMER_ACTION CC_CACHE_WARMER_PINGS CC_CACHE_WARMER_MIN_TOKENS CC_CACHE_WARMER_DISABLED CC_CACHE_WARMER_HC_HOLD
  unset AGY_AUTO_COMPACT_ACTION AGY_AUTO_COMPACT_PINGS AGY_AUTO_COMPACT_MIN_TOKENS AGY_AUTO_COMPACT_DELAY AGY_AUTO_COMPACT_DISABLED AGY_AUTO_COMPACT_DATA AGY_PID
  unset FAKE_SCREEN_FAIL FAKE_TYPE_ON_READ FAKE_USER_TYPES FAKE_TMUX_MODE FAKE_USER_SPACE FAKE_WRAP FAKE_PROMPT_PREFIX FAKE_HEADER FAKE_HC_HOLD FAKE_HC_STARTED
  export CMUX_SURFACE_ID="SURF-1"
  export CC_CACHE_WARMER_DELAY=$SLEEP
  export FAKE_NOTES="$T/notes.json"
  : >"$FAKE_LOG"
  : >"$FAKE_BOX"
  echo '[]' >"$FAKE_NOTES"
  for t in cmux herdr hc tmux; do ln -sf "$FAKE" "$T/bin/$t"; done
  export PATH="$T/bin:$BASE_PATH"
  sleep 600 &
  CLAUDE_PID=$!
  OWNERS+=("$CLAUDE_PID")
  export CLAUDE_PID
  TR="$T/transcript.jsonl"
  PROJ="$T/proj"
}
BASE_PATH=$PATH

# transcript TTL TOKENS: one Claude Code assistant entry with a cache write of that TTL.
transcript() {
  local h=0 m=0
  [ "$1" = 1h ] && h=500
  [ "$1" = 5m ] && m=500
  printf '{"type":"assistant","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":%d,"cache_creation_input_tokens":500,"cache_creation":{"ephemeral_1h_input_tokens":%d,"ephemeral_5m_input_tokens":%d}}}}\n' \
    "$2" "$h" "$m" >"$TR"
}

# agy_transcript TOKENS [CHECKPOINT]: write an agy transcript.
agy_transcript() {
  local now
  now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  {
    printf '{"step_index":1,"source":"USER_EXPLICIT","type":"USER_INPUT","created_at":"%s","content":"<USER_REQUEST>\\nhi\\n</USER_REQUEST>"}\n' "$now"
    printf '{"step_index":2,"source":"MODEL","type":"PLANNER_RESPONSE","created_at":"%s","input_tokens":1000,"cache_read_tokens":%d}\n' "$now" "$1"
    if [ "${2:-}" = checkpoint ]; then
      printf '{"step_index":3,"source":"SYSTEM","type":"CHECKPOINT","created_at":"%s","input_tokens":1000,"cache_read_tokens":%d}\n' "$now" "$1"
    fi
  } >"$TR"
}

arm_handoff_sentinel() {
  local dir=$1
  mkdir -p "$dir/.tmp" "$HOME/.claude/tmp/pending-handoffs"
  local hf="$dir/.tmp/idle-work-20261207.md"
  printf '# Handoff — idle work\n\n**Resume this work.**\n\n## Next steps\n1. finish it\n' >"$hf"
  local enc
  enc=$(python3 -c 'import os,re,sys; print(re.sub(r"[/.]","-",os.path.realpath(sys.argv[1])).strip("-"))' "$dir")
  printf '%s' "$hf" >"$HOME/.claude/tmp/pending-handoffs/$enc.path"
}

hook() { # hook EVENT [PROMPT]
  python3 -c 'import json,sys; print(json.dumps({"session_id":"S1","transcript_path":sys.argv[1],"hook_event_name":sys.argv[2],"prompt":sys.argv[3],"cwd":sys.argv[4]}))' \
    "$TR" "$1" "${2:-}" "$PROJ" |
    "$WARMER" --harness claude "$1"
}

agy_hook() { # agy_hook EVENT [EXTRA_JSON]
  python3 -c '
import json, sys
d = {"conversationId":"A1","transcriptPath":sys.argv[1],"hookEventName":sys.argv[2],"cwd":sys.argv[3]}
if sys.argv[4]:
    d.update(json.loads(sys.argv[4]))
print(json.dumps(d))
' "$TR" "$1" "$PROJ" "${2:-}" |
    "$WARMER" --harness agy "$1"
}

log() { cat "$CLAUDE_PLUGIN_DATA/warmer.log" 2>/dev/null; }
sends() { grep -cE '^(send|herdr pane send-text|hc send|tmux send-keys -t [^ ]+ -l) ' "$FAKE_LOG" || true; }
enters() { grep -cE '^(send-key|herdr pane send-keys|hc send|tmux send-keys -t [^ ]+ Enter)' "$FAKE_LOG" || true; }
wait_arm() { sleep $((FLUSH + 1)); }
wait_fire() { sleep $((FLUSH + SLEEP + SETTLE + 2)); }

check() { # check ROW DESC CONDITION...
  local row=$1 desc=$2; shift 2
  if "$@"; then
    echo "PASS row $row: $desc" | tee -a "$RESULTS"
  else
    echo "FAIL row $row: $desc" | tee -a "$RESULTS"
    { echo "--- log"; log; echo "--- calls"; cat "$FAKE_LOG"; } | sed 's/^/    /' | tee -a "$RESULTS"
    FAILS=$((FAILS + 1))
  fi
}
has_log() { log | grep -q -- "$1"; }
no_sends() { [ "$(sends)" -eq 0 ]; }
pid_dead() {
  python3 -c '
import os, sys
pid = int(open(sys.argv[1], encoding="utf-8").read().strip())
for fn in (os.kill, os.killpg):
    try:
        fn(pid, 0)
        sys.exit(1)
    except ProcessLookupError:
        pass
    except PermissionError:
        sys.exit(1)
' "$1" 2>/dev/null
}

# Row 1: 1h cache arms at 3300 s, and the hook returns fast.
setup r1; transcript 1h 200000
start=$(date +%s); hook Stop; took=$(($(date +%s) - start))
wait_arm
check 1 "1h cache arms delay=3300, hook returns fast" \
  bash -c "grep -q 'armed ttl=3600 delay=3300' '$CLAUDE_PLUGIN_DATA/warmer.log' && [ $took -le 1 ]"
wait_fire

# Row 2: 5m cache arms at 240 s.
setup r2; transcript 5m 200000; hook Stop; wait_arm
check 2 "5m cache arms delay=240" has_log 'armed ttl=300 delay=240'
wait_fire

# Row 3: outside cmux, herdr, hc and tmux, nothing arms.
setup r3; transcript 1h 200000; unset CMUX_SURFACE_ID; hook Stop
check 3 "no supported terminal skips" has_log 'skip: no supported terminal'

# Row 4: transcript without cache fields.
setup r4; echo '{"type":"assistant","message":{"usage":{"input_tokens":90000}}}' >"$TR"; hook Stop; wait_arm
check 4 "no cache info skips" has_log 'skip: no cache info'

# Row 5: small context.
setup r5; transcript 1h 1000; hook Stop; wait_arm
check 5 "small context skips" has_log 'skip: small context'

# Row 6: re-arm replaces the first timer.
setup r6; transcript 1h 200000; hook Stop; sleep 1; hook Stop; wait_fire
check 6 "two Stops give exactly one send" bash -c "[ \$(grep -c '^send ' '$FAKE_LOG') -eq 1 ]"

# Row 7: idle fire sends a warm prompt and Enter.
setup r7; transcript 1h 200000; hook Stop; wait_fire
check 7 "fire sends warm prompt + enter" \
  bash -c "grep -q '^send --surface SURF-1 .*cache-warmer' '$FAKE_LOG' && grep -q '^send-key --surface SURF-1 enter' '$FAKE_LOG' && grep -q 'warm 1/3' '$CLAUDE_PLUGIN_DATA/warmer.log'"

# Rows 8, 9, 11: full compact cycle.
setup r8; export CC_CACHE_WARMER_PINGS=2; transcript 1h 200000
hook Stop
for _ in 1 2 3; do
  wait_fire
  sent=$(cat "$CLAUDE_PLUGIN_DATA/S1/pending" 2>/dev/null) || sent=""
  [ -n "$sent" ] && hook UserPromptSubmit "$sent"
  transcript 1h 200000
  hook Stop
done
wait_fire
check 11 "own prompts do not reset the count" has_log 'warm 2/2'
check 8 "ping N+1 sends /compact" bash -c "grep -q '^send --surface SURF-1 /compact' '$FAKE_LOG' && grep -q 'compact' '$CLAUDE_PLUGIN_DATA/warmer.log'"
check 9 "after compact, Stop does not re-arm" \
  bash -c "[ \$(grep -c '^send ' '$FAKE_LOG') -eq 3 ] && grep -q 'skip: done' '$CLAUDE_PLUGIN_DATA/warmer.log'"

# Row 10: a user prompt kills the timer and resets the count.
setup r10; transcript 1h 200000; hook Stop; hook UserPromptSubmit "real question"; wait_fire
check 10 "user prompt cancels the timer" no_sends

# Row 12: a conversation record lands after arm.
setup r12; transcript 1h 200000; hook Stop; sleep $((FLUSH + 1))
printf '{"type":"assistant","timestamp":"%s","message":{"usage":{}}}\n' "$(date -u +%Y-%m-%dT%H:%M:%S.000Z)" >>"$TR"; wait_fire
check 12 "activity after arm skips" bash -c "[ \$(grep -c '^send ' '$FAKE_LOG') -eq 0 ] && grep -q 'skip: session active' '$CLAUDE_PLUGIN_DATA/warmer.log'"

# Row 19: Claude Code's idle recap (away_summary) and metadata land after arm.
setup r19; transcript 1h 200000; hook Stop; sleep $((FLUSH + 1))
printf '{"type":"system","subtype":"away_summary","timestamp":"%s"}\n{"type":"ai-title","aiTitle":"x"}\n' "$(date -u +%Y-%m-%dT%H:%M:%S.000Z)" >>"$TR"; wait_fire
check 19 "idle recap after arm still fires" has_log 'warm 1/3'

# Row 13: draft in the input box.
setup r13; transcript 1h 200000; printf 'half a thought' >"$FAKE_BOX"; hook Stop; wait_fire
check 13 "draft in input skips" bash -c "[ \$(grep -c '^send ' '$FAKE_LOG') -eq 0 ] && grep -q 'skip: draft in input' '$CLAUDE_PLUGIN_DATA/warmer.log'"

# Row 14: read-screen fails.
setup r14; transcript 1h 200000; export FAKE_SCREEN_FAIL=1; hook Stop; wait_fire
check 14 "unreadable screen skips" bash -c "[ \$(grep -c '^send ' '$FAKE_LOG') -eq 0 ] && grep -q 'skip: cannot read screen' '$CLAUDE_PLUGIN_DATA/warmer.log'"

# Row 15: SessionEnd kills the timer and drops state.
setup r15; transcript 1h 200000; hook Stop; hook SessionEnd; wait_fire
check 15 "SessionEnd cancels and cleans" bash -c "[ \$(grep -c '^send ' '$FAKE_LOG') -eq 0 ] && [ ! -d '$CLAUDE_PLUGIN_DATA/S1' ]"

# Row 16: garbage stdin.
setup r16; echo 'not json' | "$WARMER" --harness claude Stop; rc=$?
check 16 "bad input exits 0 and logs" bash -c "[ $rc -eq 0 ] && grep -q 'error: bad input' '$CLAUDE_PLUGIN_DATA/warmer.log'"

# Row 17: the usage line lands after the Stop hook starts (flush race).
setup r17; transcript 1h 1000; hook Stop; transcript 1h 200000; wait_fire
check 17 "usage written after Stop still arms and fires" has_log 'warm 1/3'

# Row 18: first prompt, before the transcript file exists.
setup r18; hook UserPromptSubmit "first prompt"
check 18 "prompt with no transcript yet is accepted" bash -c "! grep -q error '$CLAUDE_PLUGIN_DATA/warmer.log' 2>/dev/null && [ \$(cat '$CLAUDE_PLUGIN_DATA/S1/pings') -eq 0 ]"

note() { python3 -c 'import json,sys; print(json.dumps({"id":sys.argv[1],"surface_id":sys.argv[2],"created_at":sys.argv[3],"body":"ok","is_read":False}))' "$1" "$2" "$3"; }
now_utc() { date -u +%FT%TZ; }

ping_turn() {
  transcript 1h 200000; hook Stop; wait_fire
  hook UserPromptSubmit "$(cat "$CLAUDE_PLUGIN_DATA/S1/pending")"
}

# Row 20: cmux's notification for our own ping's turn is dismissed.
setup r20; ping_turn
printf '[%s]\n' "$(note N-PING SURF-1 "$(now_utc)")" >"$FAKE_NOTES"; hook Stop; sleep 2
check 20 "own ping's notification dismissed" \
  bash -c "grep -q '^dismiss-notification --id N-PING' '$FAKE_LOG' && grep -q 'quiet: dismissed 1' '$CLAUDE_PLUGIN_DATA/warmer.log'"

# Row 21: older notification and other-surface notification stay.
setup r21; ping_turn
printf '[%s,%s,%s]\n' \
  "$(note N-OLD SURF-1 2020-01-01T00:00:00Z)" \
  "$(note N-OTHER SURF-2 "$(now_utc)")" \
  "$(note N-PING SURF-1 "$(now_utc)")" >"$FAKE_NOTES"
hook Stop; sleep 2
check 21 "only notifications since the send are dismissed" \
  bash -c "grep -q 'dismiss-notification --id N-PING' '$FAKE_LOG' && ! grep -qE 'N-OLD|N-OTHER' '$FAKE_LOG'"

# Row 22: Stop after user's own prompt leaves notifications alone.
setup r22; transcript 1h 200000; hook UserPromptSubmit "real question"
printf '[%s]\n' "$(note N-REAL SURF-1 "$(now_utc)")" >"$FAKE_NOTES"; hook Stop; sleep 2
check 22 "user turn is not quieted" bash -c "! grep -q 'notification' '$FAKE_LOG'"

# Row 23: no notification ever shows up.
setup r23; ping_turn; hook Stop; sleep 12
check 23 "gives up when nothing arrives" has_log 'quiet: none'

# Row 24: typing between the two input-box reads.
setup r24; transcript 1h 200000; export FAKE_TYPE_ON_READ=2; hook Stop; wait_fire
check 24 "typing during the settle wait skips" eval 'no_sends && has_log "skip: draft in input"'

# Row 25: typing while the ping is typed.
setup r25; transcript 1h 200000; export FAKE_USER_TYPES=h; hook Stop
for _ in $(seq 30); do has_log abort && break; sleep 1; done
check 25 "a mixed input box is never submitted" \
  eval '[ "$(sends)" -eq 1 ] && [ "$(enters)" -eq 0 ] && has_log "abort: input changed" && [ ! -f "$CLAUDE_PLUGIN_DATA/S1/pending" ]'

# Row 26: Claude Code died without SessionEnd.
setup r26; transcript 1h 200000; hook Stop; wait_arm; kill "$CLAUDE_PID"; wait_fire
check 26 "dead Claude Code process skips" eval 'no_sends && has_log "skip: claude exited"'

# Row 32: CLAUDE_PID names no process at arm time.
setup r32; transcript 1h 200000; kill "$CLAUDE_PID"; sleep 0.2; hook Stop; wait_fire
check 32 "unknown Claude Code start time skips" eval 'no_sends && has_log "skip: claude exited"'

# Row 33: prompt during settle wait cancels timer.
setup r33; transcript 1h 200000; hook Stop; sleep $((FLUSH + SLEEP)).5; hook UserPromptSubmit "real question"; wait_fire
check 33 "prompt during the settle wait cancels the timer" no_sends

# Row 34: Claude Code exits during settle wait.
setup r34; transcript 1h 200000; hook Stop; sleep $((FLUSH + SLEEP)).5; kill "$CLAUDE_PID"; wait_fire
check 34 "Claude Code exit during the settle wait skips" eval 'no_sends && has_log "skip: claude exited"'

# Row 35: typing a prompt marker while the ping is typed.
setup r35; transcript 1h 200000; export FAKE_USER_TYPES=❯; hook Stop
for _ in $(seq 30); do has_log abort && break; sleep 1; done
check 35 "a typed prompt marker is never submitted" eval '[ "$(enters)" -eq 0 ] && has_log "abort: input changed"'

# Row 36: tmux pane in copy mode.
setup r36; transcript 1h 200000; unset CMUX_SURFACE_ID; export TERM_PROGRAM=tmux TMUX_PANE=%3 FAKE_TMUX_MODE=1; hook Stop; wait_fire
check 36 "tmux copy mode skips" eval 'no_sends && has_log "skip: cannot read screen"'

# Row 37: typing a space into the ping.
setup r37; transcript 1h 200000; export FAKE_USER_SPACE=4; hook Stop
for _ in $(seq 30); do has_log abort && break; sleep 1; done
check 37 "a space typed into the ping is never submitted" eval '[ "$(enters)" -eq 0 ] && has_log "abort: input changed"'

# Row 38: narrow pane word-wraps the ping.
setup r38; transcript 1h 200000; export FAKE_WRAP=word; hook Stop; wait_fire
check 38 "a wrapped ping still sends" eval '[ "$(sends)" -eq 1 ] && [ "$(enters)" -eq 1 ] && has_log "warm 1/3"'

# Row 39: doubled space beside an existing space in the ping.
setup r39; transcript 1h 200000; export FAKE_USER_SPACE=14; hook Stop
for _ in $(seq 30); do has_log abort && break; sleep 1; done
check 39 "a doubled space in the ping is never submitted" eval '[ "$(enters)" -eq 0 ] && has_log "abort: input changed"'

# Row 40: narrow pane splits a word across lines.
setup r40; transcript 1h 200000; export FAKE_WRAP=hard; hook Stop; wait_fire
check 40 "a ping wrapped mid-word still sends" eval '[ "$(sends)" -eq 1 ] && [ "$(enters)" -eq 1 ] && has_log "warm 1/3"'

# Rows 27-30: innermost terminal gets the keys.
setup r27; transcript 1h 200000; unset CMUX_SURFACE_ID; export TERM_PROGRAM=herdr HERDR_PANE_ID=w0:p1; hook Stop; wait_fire
check 27 "herdr pane, read from the detection source" eval "grep -q '^herdr pane send-text w0:p1 .*cache-warmer' '$FAKE_LOG' && grep -q '^herdr pane send-keys w0:p1 enter' '$FAKE_LOG' && has_log 'warm 1/3'"

setup r28; transcript 1h 200000; unset CMUX_SURFACE_ID; export TERM_PROGRAM=tmux TMUX_PANE=%3; hook Stop; wait_fire
check 28 "tmux pane" eval "grep -q '^tmux send-keys -t %3 -l .*cache-warmer' '$FAKE_LOG' && grep -q '^tmux send-keys -t %3 Enter' '$FAKE_LOG' && has_log 'warm 1/3'"

setup r29; transcript 1h 200000; export TERM_PROGRAM=tmux TMUX_PANE=%3 HERDR_PANE_ID=w0:p1; hook Stop; wait_fire
check 29 "tmux inside herdr inside cmux types into tmux" eval "[ \"\$(sends)\" -eq 1 ] && ! grep -qE '^(herdr|send )' '$FAKE_LOG'"

setup r30; transcript 1h 200000; export TERM_PROGRAM=herdr HERDR_PANE_ID=w0:p1; hook Stop; wait_fire
check 30 "herdr inside cmux types into herdr" eval "[ \"\$(sends)\" -eq 1 ] && ! grep -q '^send ' '$FAKE_LOG'"

# Rows 41-43: herdr-core (hc) terminals.
setup r41; transcript 1h 200000; unset CMUX_SURFACE_ID; export HC_TERMINAL_ID=t7; hook Stop; wait_fire
check 41 "hc terminal, pasted and submitted in one call" eval "grep -q '^hc send t7 .*cache-warmer' '$FAKE_LOG' && [ \"\$(sends)\" -eq 1 ] && has_log 'warm 1/3'"

setup r42; transcript 1h 200000; export HC_TERMINAL_ID=t7; hook Stop; wait_fire
check 42 "hc inside cmux types into hc" eval "grep -q '^hc send t7 ' '$FAKE_LOG' && [ \"\$(sends)\" -eq 1 ] && ! grep -qE '^(send|read-screen) ' '$FAKE_LOG'"

setup r43; transcript 1h 200000; unset CMUX_SURFACE_ID; export HC_TERMINAL_ID=t7; printf draft >"$FAKE_BOX"; hook Stop; wait_fire
check 43 "hc terminal with a draft is left alone" eval 'no_sends && has_log "skip: draft in input"'

# Row 31: log rotates past 1 MB.
setup r31; head -c 1100000 /dev/zero | tr '\0' x >"$CLAUDE_PLUGIN_DATA/warmer.log"; unset CMUX_SURFACE_ID; hook Stop
check 31 "log rotates past 1 MB" eval '[ "$(wc -c <"$CLAUDE_PLUGIN_DATA/warmer.log")" -lt 1000 ] && [ -f "$CLAUDE_PLUGIN_DATA/warmer.log.1" ]'

# Row 44: action=handoff via config.json -> sends handoff prompt -> sentinel armed -> Stop triggers /clear -> SessionStart loads handoff.
setup r44
printf '{"action":"handoff","pings":0}\n' >"$HARNESS_CACHE_WARMER_CONFIG"
transcript 1h 200000
hook Stop; wait_fire
sent=$(cat "$CLAUDE_PLUGIN_DATA/S1/pending" 2>/dev/null) || sent=""
[ -n "$sent" ] && hook UserPromptSubmit "$sent"
arm_handoff_sentinel "$PROJ"
hook Stop; sleep $((FLUSH + SETTLE + 3))
printf '{"source":"clear","cwd":"%s"}\n' "$PROJ" | python3 "$LOADER" --harness claude >"$T/loaded.json"
check 44 "handoff mode sends handoff prompt, verifies sentinel, clears, and SessionStart loads" \
  eval "grep -q '^send --surface SURF-1 .*Idle handoff:' '$FAKE_LOG' && grep -q '^send --surface SURF-1 /clear' '$FAKE_LOG' && has_log 'handoff: cleared' && grep -q 'idle-work-20261207.md' '$T/loaded.json'"

# Row 45: action=handoff where handoff turn fails to arm sentinel -> never clears.
setup r45
printf '{"action":"handoff","pings":0}\n' >"$HARNESS_CACHE_WARMER_CONFIG"
transcript 1h 200000
hook Stop; wait_fire
sent=$(cat "$CLAUDE_PLUGIN_DATA/S1/pending" 2>/dev/null) || sent=""
[ -n "$sent" ] && hook UserPromptSubmit "$sent"
hook Stop; sleep $((FLUSH + SETTLE + 3))
check 45 "handoff mode does not /clear when sentinel is not armed" \
  eval "! grep -q '^send --surface SURF-1 /clear' '$FAKE_LOG' && has_log 'skip: handoff not armed'"

# Row 46: action=handoff interrupted by a real user message mid-handoff -> never clears.
setup r46
printf '{"action":"handoff","pings":0}\n' >"$HARNESS_CACHE_WARMER_CONFIG"
transcript 1h 200000
hook Stop; wait_fire
hook UserPromptSubmit "actually wait, do this instead"
arm_handoff_sentinel "$PROJ"
hook Stop; sleep $((FLUSH + SETTLE + 2))
check 46 "real user prompt mid-handoff cancels auto-clear" \
  eval "! grep -q '^send --surface SURF-1 /clear' '$FAKE_LOG'"

# Row 47: agy compact flow (default pings=0, min_tokens=200k, prompt prefix `> `).
setup r47
export HARNESS_CACHE_WARMER_DATA="$T/data"
export HARNESS_CACHE_WARMER_DELAY=$SLEEP
export AGY_PID=$CLAUDE_PID
export FAKE_PROMPT_PREFIX='> '
agy_transcript 250000
agy_hook Stop >"$T/out.json"
wait_fire
check 47 "agy compact sends /compact and returns {} on hook" \
  eval "[ \"\$(cat '$T/out.json')\" = '{}' ] && grep -q '^send --surface SURF-1 /compact' '$FAKE_LOG' && has_log 'compact'"

# Row 48: agy handoff flow -> multi-step PreInvocation keeps handoff_pending -> Stop triggers /clear + read-only recap -> agy SessionStart emits non-acting injectSteps.
setup r48
export HARNESS_CACHE_WARMER_DATA="$T/data"
export AGY_PID=$CLAUDE_PID
export FAKE_PROMPT_PREFIX='> '
printf '{"agy":{"action":"handoff","pings":0,"delay":%d}}\n' "$SLEEP" >"$HARNESS_CACHE_WARMER_CONFIG"
agy_transcript 250000
agy_hook Stop >/dev/null; wait_fire
sent=$(cat "$T/data/A1/pending" 2>/dev/null) || sent=""
[ -n "$sent" ] && agy_hook PreInvocation "$(python3 -c 'import json,sys; print(json.dumps({"lastUserInput":sys.argv[1]}))' "$sent")" >/dev/null
# Simulate tool-call loop PreInvocation #2 and #3 after transcript records the handoff prompt.
python3 -c 'import datetime,json,sys; print(json.dumps({"step_index":3,"source":"USER_EXPLICIT","type":"USER_INPUT","created_at":datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),"content":"<USER_REQUEST>\n"+sys.argv[1]+"\n</USER_REQUEST>"}))' "$sent" >>"$TR"
[ -n "$sent" ] && agy_hook PreInvocation "$(python3 -c 'import json,sys; print(json.dumps({"lastUserInput":sys.argv[1]}))' "$sent")" >/dev/null
[ -n "$sent" ] && agy_hook PreInvocation "$(python3 -c 'import json,sys; print(json.dumps({"lastUserInput":sys.argv[1]}))' "$sent")" >/dev/null
arm_handoff_sentinel "$PROJ"
agy_hook Stop >/dev/null; sleep $((FLUSH + SETTLE + SETTLE + 4))
recap_line=$(grep -m1 '^send --surface SURF-1 \[cache-warmer\] Handoff auto-loaded' "$FAKE_LOG" | sed 's/^send --surface SURF-1 //')
python3 -c 'import json,sys; print(json.dumps({"conversationId":"A2","hookEventName":"SessionStart","cwd":sys.argv[1],"lastUserInput":sys.argv[2]}))' "$PROJ" "$recap_line" | python3 "$LOADER" --harness agy >"$T/agy_loaded.json"
check 48 "agy handoff survives tool-call PreInvocations, clears, sends read-only recap, and SessionStart injects non-acting injectSteps" \
  eval "grep -q '^send --surface SURF-1 .*Idle handoff:' '$FAKE_LOG' && grep -q '^send --surface SURF-1 /clear' '$FAKE_LOG' && grep -q '^send --surface SURF-1 \[cache-warmer\] Handoff auto-loaded' '$FAKE_LOG' && has_log 'handoff: cleared' && has_log 'handoff: loaded recap' && grep -q 'injectSteps' '$T/agy_loaded.json' && grep -q 'do NOT call any tools' '$T/agy_loaded.json' && grep -q 'idle-work-20261207.md' '$T/agy_loaded.json'"

# Row 49: agy screen shows active spinner above input box.
setup r49
export HARNESS_CACHE_WARMER_DATA="$T/data"
export HARNESS_CACHE_WARMER_DELAY=$SLEEP
export AGY_PID=$CLAUDE_PID
export FAKE_PROMPT_PREFIX='> '
export FAKE_HEADER='⣟  Running command... 3s'
agy_transcript 250000
agy_hook Stop >/dev/null; wait_fire
check 49 "agy spinner above input box skips as agent busy" eval 'no_sends && has_log "skip: agent busy"'

# Row 50: agy transcript ending with CHECKPOINT resets context tokens to 0.
setup r50
export HARNESS_CACHE_WARMER_DATA="$T/data"
export HARNESS_CACHE_WARMER_DELAY=$SLEEP
export AGY_PID=$CLAUDE_PID
export FAKE_PROMPT_PREFIX='> '
agy_transcript 250000 checkpoint
agy_hook Stop >/dev/null; wait_arm
check 50 "agy CHECKPOINT resets measured tokens to 0" eval 'no_sends && has_log "skip: small context tokens=0"'

# Row 51: agy subagent skips silently.
setup r51
export HARNESS_CACHE_WARMER_DATA="$T/data"
export HARNESS_CACHE_WARMER_DELAY=$SLEEP
export AGY_PID=$CLAUDE_PID
export FAKE_PROMPT_PREFIX='> '
agy_transcript 250000
agy_hook Stop '{"parentConversationId":"parent-1"}' >/dev/null; wait_fire
check 51 "agy subagent skips silently" eval 'no_sends && [ ! -s "$T/data/warmer.log" ]'

# Row 52: live config toggle compact -> handoff while timer is sleeping.
setup r52
printf '{"action":"compact","pings":0}\n' >"$HARNESS_CACHE_WARMER_CONFIG"
transcript 1h 200000
hook Stop; wait_arm
printf '{"action":"handoff","pings":0}\n' >"$HARNESS_CACHE_WARMER_CONFIG"
sleep $((SLEEP + SETTLE + 2))
check 52 "toggling action in config.json while timer sleeps takes effect live" \
  eval "grep -q '^send --surface SURF-1 .*Idle handoff:' '$FAKE_LOG' && has_log 'handoff'"

# Rows 53-54: a held hc send dies with its timer, or is dropped once it holds past HC_HOLD.
setup r53; transcript 1h 200000; unset CMUX_SURFACE_ID; export HC_TERMINAL_ID=t7 FAKE_HC_HOLD=30 FAKE_HC_STARTED="$T/hc-started"; hook Stop
for _ in $(seq 40); do [ -s "$T/hc-started" ] && break; sleep 0.25; done
hook UserPromptSubmit "my own prompt"; sleep 2
check 53 "a prompt during a held hc send cancels it" eval "[ -s '$T/hc-started' ] && no_sends && ! has_log warm && pid_dead '$T/hc-started'"

setup r54; transcript 1h 200000; unset CMUX_SURFACE_ID; export HC_TERMINAL_ID=t7 FAKE_HC_HOLD=30 FAKE_HC_STARTED="$T/hc-started" CC_CACHE_WARMER_HC_HOLD=1; hook Stop; wait_fire; sleep 1
check 54 "an hc send held past HC_HOLD is dropped" eval "[ -s '$T/hc-started' ] && no_sends && has_log 'abort: hc send held' && pid_dead '$T/hc-started'"

# Row 55: Claude handoff pairs the pre-clear title with the sentinel; SessionStart returns it, nothing is typed.
setup r55
printf '{"action":"handoff","pings":0}\n' >"$HARNESS_CACHE_WARMER_CONFIG"
transcript 1h 200000
printf '{"type":"ai-title","aiTitle":"Auto Title","sessionId":"S1"}\n{"type":"custom-title","customTitle":"Raw Parts Pricing","sessionId":"S1"}\n' >>"$TR"
hook Stop; wait_fire
sent=$(cat "$CLAUDE_PLUGIN_DATA/S1/pending" 2>/dev/null) || sent=""
[ -n "$sent" ] && hook UserPromptSubmit "$sent"
arm_handoff_sentinel "$PROJ"
hook Stop; sleep $((FLUSH + SETTLE + SETTLE + 4))
python3 -c 'import json,sys; print(json.dumps({"session_id":"S2","cwd":sys.argv[1],"source":"clear"}))' "$PROJ" |
  python3 "$LOADER" --harness claude >"$T/session-start.json"
check 55 "Claude handoff restores the pre-clear title through SessionStart sessionTitle, with no /rename typed" \
  python3 - "$FAKE_LOG" "$T/session-start.json" <<'PY'
import json, sys
calls = open(sys.argv[1], encoding="utf-8").read().splitlines()
out = json.load(open(sys.argv[2], encoding="utf-8"))["hookSpecificOutput"]
ok = "send --surface SURF-1 /clear" in calls and not any("/rename" in c for c in calls)
sys.exit(0 if ok and out.get("sessionTitle") == "Raw Parts Pricing" else 1)
PY

# agy_new_session EVENT [EXTRA_JSON]: an agy hook from the post-/clear conversation A2.
agy_new_session() {
  python3 -c '
import json, sys
d = {"conversationId":"A2","transcriptPath":sys.argv[1],"hookEventName":sys.argv[2],"cwd":sys.argv[3]}
if sys.argv[4]:
    d.update(json.loads(sys.argv[4]))
print(json.dumps(d))
' "$TR2" "$1" "$PROJ" "${2:-}" | "$WARMER" --harness agy "$1" >/dev/null
}

# agy_handoff_to_recap: run an agy idle handoff through /clear and the recap prompt of conversation A2.
agy_handoff_to_recap() {
  export HARNESS_CACHE_WARMER_DATA="$T/data"
  export AGY_PID=$CLAUDE_PID
  export FAKE_PROMPT_PREFIX='> '
  printf '{"agy":{"action":"handoff","pings":0,"delay":%d}}\n' "$SLEEP" >"$HARNESS_CACHE_WARMER_CONFIG"
  AGY_APP="$HOME/.gemini/antigravity-cli"
  mkdir -p "$AGY_APP/annotations" "$AGY_APP/brain/A1/.system_generated/logs" "$AGY_APP/brain/A2/.system_generated/logs"
  TR="$AGY_APP/brain/A1/.system_generated/logs/transcript.jsonl"
  TR2="$AGY_APP/brain/A2/.system_generated/logs/transcript.jsonl"
  printf 'title:"AI Swarm Deslop and Chaos Integration"\n' >"$AGY_APP/annotations/A1.pbtxt"
  agy_transcript 250000
  agy_hook Stop >/dev/null; wait_fire
  sent=$(cat "$T/data/A1/pending" 2>/dev/null) || sent=""
  [ -n "$sent" ] && agy_hook PreInvocation "$(python3 -c 'import json,sys; print(json.dumps({"lastUserInput":sys.argv[1]}))' "$sent")" >/dev/null
  arm_handoff_sentinel "$PROJ"
  agy_hook Stop >/dev/null
  for _ in $(seq 80); do grep -q '^send --surface SURF-1 \[cache-warmer\] Handoff auto-loaded' "$FAKE_LOG" && break; sleep 0.25; done
  cp "$TR" "$TR2"
  recap=$(python3 -c 'import importlib.machinery as m, importlib.util as u, sys; l = m.SourceFileLoader("h", sys.argv[1]); mod = u.module_from_spec(u.spec_from_loader("h", l)); l.exec_module(mod); print(mod.HANDOFF_RECAP_PROMPT)' "$WARMER")
  agy_new_session PreInvocation "$(python3 -c 'import json,sys; print(json.dumps({"lastUserInput":sys.argv[1]}))' "$recap")"
}

# Row 56: the agy recap loads first; the new session renames itself after the recap turn ends.
setup r56
agy_handoff_to_recap
agy_new_session Stop; sleep $((FLUSH + SETTLE + SETTLE + 5))
check 56 "agy restores the pre-clear title with /rename in the new session, after the recap" \
  python3 - "$FAKE_LOG" "$T/data/warmer.log" "$T/data/A2" <<'PY'
import os, sys
calls = open(sys.argv[1], encoding="utf-8").read().splitlines()
log = open(sys.argv[2], encoding="utf-8").read()
clear_i = next((i for i, l in enumerate(calls) if l == "send --surface SURF-1 /clear"), -1)
recap_i = next((i for i, l in enumerate(calls) if l.startswith("send --surface SURF-1 [cache-warmer] Handoff auto-loaded")), -1)
rename_i = next((i for i, l in enumerate(calls) if l == "send --surface SURF-1 /rename AI Swarm Deslop and Chaos Integration"), -1)
leftover = [n for n in ("pending", "rename_pending") if os.path.exists(os.path.join(sys.argv[3], n))]
ok = 0 <= clear_i < recap_i < rename_i and "A2 handoff: renamed (AI Swarm Deslop and Chaos Integration)" in log and not leftover
sys.exit(0 if ok else 1)
PY

# Row 58: a real prompt in the new agy session before its recap turn ends cancels the rename.
setup r58
agy_handoff_to_recap
agy_new_session PreInvocation '{"lastUserInput":"what changed overnight"}'
agy_new_session Stop; sleep $((FLUSH + SETTLE + SETTLE + 5))
check 58 "a user prompt in the new agy session cancels the pending /rename" \
  eval "grep -q 'Handoff auto-loaded' '$FAKE_LOG' && ! grep -q '/rename' '$FAKE_LOG' && [ ! -e '$T/data/A2/rename_pending' ]"

echo "$FAILS failed" | tee -a "$RESULTS"
exit $((FAILS > 0))

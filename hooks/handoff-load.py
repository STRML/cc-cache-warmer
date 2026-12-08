#!/usr/bin/env python3
"""Dual-harness SessionStart hook: atomically load a pending handoff into a fresh session.

Works for both Claude Code and Antigravity (`agy`), sharing the sentinel directory
`~/.claude/tmp/pending-handoffs/` with STRML/cc-clear-handoff.

Because both plugins may be installed side by side, sentinel consumption uses an atomic
same-filesystem rename (`os.rename`) before reading and removing the file so a handoff is
injected at most once even when hooks run concurrently.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

TTL_SECONDS = 24 * 3600
WORKTREE_PATH_RE = re.compile(r"/\.gemini/antigravity[^/]*/worktrees/")
IDLE_RECAP_PREFIX = "[cache-warmer] Handoff auto-loaded"
UTILITY_PROMPT_PREFIXES = ("Current tab title:",)


def _extract_user_request(text: str) -> str:
    if not isinstance(text, str):
        return ""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.DOTALL)
    return (m.group(1) if m else text).strip()


def _agy_first_prompt(data: dict) -> str:
    raw = data.get("lastUserInput") or data.get("last_user_input")
    if isinstance(raw, str) and raw.strip():
        return _extract_user_request(raw)
    for key in ("transcriptPath", "transcript_path"):
        tpath = data.get(key)
        if isinstance(tpath, str) and tpath.strip() and os.path.isfile(tpath.strip()):
            try:
                with open(tpath.strip(), "rb") as f:
                    head = f.read(8192).decode("utf-8", errors="replace")
                for line in head.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    entry = json.loads(line)
                    if isinstance(entry, dict) and str(entry.get("type") or "").upper() == "USER_INPUT":
                        return _extract_user_request(str(entry.get("content") or ""))
            except Exception:
                pass
    return ""


def _agy_is_idle_recap(data: dict) -> bool:
    return _agy_first_prompt(data).startswith(IDLE_RECAP_PREFIX)


def _agy_is_utility_prompt(data: dict) -> bool:
    prompt = _agy_first_prompt(data)
    return bool(prompt) and any(prompt.startswith(prefix) for prefix in UTILITY_PROMPT_PREFIXES)


def pending_dir() -> str:
    return os.path.expanduser("~/.claude/tmp/pending-handoffs")


def has_directive(text: str) -> bool:
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    return (
        len(lines) >= 3
        and lines[0].startswith("# ")
        and lines[1].startswith("**Resume this work.**")
        and lines[2] == "## Directive"
    )


def encode(path: str) -> str:
    return re.sub(r"[/.]", "-", path).strip("-")


def read_sentinel(path: str) -> tuple[str, float]:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip(), os.path.getmtime(path)
    except OSError:
        return "", 0.0


def live_sentinels() -> list[tuple[float, str, str]]:
    """Return every unexpired sentinel; remove expired ones on the way."""
    pdir = pending_dir()
    try:
        all_names = os.listdir(pdir)
    except OSError:
        return []
    names = [n for n in all_names if n.endswith(".path")]
    for name in all_names:
        if name.endswith(".title"):
            path = os.path.join(pdir, name)
            try:
                if time.time() - os.path.getmtime(path) > TTL_SECONDS:
                    os.remove(path)
            except OSError:
                pass
    live: list[tuple[float, str, str]] = []
    now = time.time()
    for name in names:
        path = os.path.join(pdir, name)
        handoff, armed_at = read_sentinel(path)
        if not armed_at:
            continue
        if now - armed_at > TTL_SECONDS:
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        live.append((armed_at, path, handoff))
    return live


def git_common_dir(path: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return os.path.realpath(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def find_sentinel(cwd: str) -> str | None:
    """Newest sentinel armed in cwd, or below it in the same git repo."""
    pdir = pending_dir()
    exact = os.path.join(pdir, f"{encode(cwd)}.path")
    live = live_sentinels()
    picks = [(armed_at, path) for armed_at, path, _ in live if path == exact]
    below = [
        (armed_at, path, handoff)
        for armed_at, path, handoff in live
        if path != exact and os.path.realpath(handoff).startswith(cwd.rstrip("/") + "/")
    ]
    repo = git_common_dir(cwd) if below else None
    if repo:
        picks += [
            (armed_at, path)
            for armed_at, path, handoff in below
            if git_common_dir(os.path.dirname(handoff)) == repo
        ]
    return max(picks)[1] if picks else None


def claim_sentinel(sentinel: str) -> tuple[str, float, int] | None:
    """Atomically claim and delete the sentinel so concurrent hooks never double-load.

    Also returns the claimed sentinel's mtime in ns, which names its title sidecar.
    """
    claimed = f"{sentinel}.claiming.{os.getpid()}"
    try:
        os.rename(sentinel, claimed)
    except OSError:
        return None
    try:
        handoff_path, armed_at = read_sentinel(claimed)
        try:
            mtime_ns = os.stat(claimed).st_mtime_ns
        except OSError:
            mtime_ns = 0
    finally:
        try:
            os.remove(claimed)
        except OSError:
            pass
    if not handoff_path:
        return None
    return handoff_path, armed_at, mtime_ns


def claim_title(sentinel: str, mtime_ns: int, handoff_path: str) -> str:
    """Claim the warmer's title sidecar for this exact sentinel; return its title for this handoff."""
    if not mtime_ns:
        return ""
    sidecar = f"{sentinel}.{mtime_ns}.title"
    claimed = f"{sidecar}.claiming.{os.getpid()}"
    try:
        os.rename(sidecar, claimed)
    except OSError:
        return ""
    try:
        with open(claimed, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
    finally:
        try:
            os.remove(claimed)
        except OSError:
            pass
    if not isinstance(data, dict) or data.get("handoff") != handoff_path:
        return ""
    title = data.get("title")
    return title.strip() if isinstance(title, str) else ""


def _agy_brain_root_for(data: dict) -> str | None:
    for key in ("transcriptPath", "transcript_path", "artifactDirectoryPath", "artifact_directory_path"):
        val = data.get(key)
        if isinstance(val, str) and "/brain/" in val:
            prefix, _, _ = val.partition("/brain/")
            root = os.path.join(prefix, "brain")
            if os.path.isdir(root):
                return root
    home = os.path.expanduser("~")
    for app_dir in ("antigravity-cli", "antigravity", "antigravity-ide"):
        root = os.path.join(home, ".gemini", app_dir, "brain")
        if os.path.isdir(root):
            return root
    return None


def _agy_is_swarm_worker(data: dict) -> bool:
    conv = data.get("conversationId") or data.get("conversation_id")
    if not isinstance(conv, str) or not conv.strip():
        return False
    cid = conv.strip()
    brain_root = _agy_brain_root_for(data)
    if not brain_root:
        return False
    if os.path.isfile(os.path.join(brain_root, cid, ".system_generated", "swarm", "members.json")):
        return False
    try:
        with os.scandir(brain_root) as it:
            for entry in it:
                if entry.name == cid or not entry.is_dir(follow_symlinks=False):
                    continue
                members_path = os.path.join(entry.path, ".system_generated", "swarm", "members.json")
                if not os.path.isfile(members_path):
                    continue
                try:
                    with open(members_path, encoding="utf-8", errors="replace") as f:
                        roster = json.load(f)
                except Exception:
                    continue
                members = roster.get("members") if isinstance(roster, dict) else None
                if not isinstance(members, dict):
                    continue
                for info in members.values():
                    if isinstance(info, dict) and info.get("conversation_id") == cid:
                        return str(info.get("role") or "").lower() != "coordinator"
    except OSError:
        return False
    return False


def agy_is_subagent(data: dict) -> bool:
    parent = data.get("parentConversationId") or data.get("parent_conversation_id")
    if isinstance(parent, str) and parent.strip():
        return True
    root = data.get("rootConversationId") or data.get("root_conversation_id")
    conv = data.get("conversationId") or data.get("conversation_id")
    if isinstance(root, str) and root.strip() and isinstance(conv, str) and conv.strip():
        if root.strip() != conv.strip():
            return True
    for p in [data.get("cwd")] + list(data.get("workspacePaths") or data.get("workspace_paths") or []):
        if isinstance(p, str) and WORKTREE_PATH_RE.search(p):
            return True
    return _agy_is_swarm_worker(data)


def detect_harness(explicit: str | None, data: dict) -> str:
    if explicit in ("claude", "agy"):
        return explicit
    if "conversationId" in data or "conversation_id" in data or "hookEventName" in data:
        return "agy"
    return "claude"


def empty_exit(harness: str) -> None:
    if harness == "agy":
        print("{}")
    sys.exit(0)


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    explicit: str | None = None
    if len(args) >= 2 and args[0] == "--harness":
        explicit = args[1]

    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        empty_exit(explicit or "claude")

    harness = detect_harness(explicit, data)

    if harness == "claude":
        if data.get("source") not in ("clear", "startup"):
            empty_exit(harness)
        raw_cwd = data.get("cwd") or os.getcwd()
    else:
        if agy_is_subagent(data) or _agy_is_utility_prompt(data):
            empty_exit(harness)
        if "source" in data and data.get("source") not in ("clear", "startup", "", None):
            empty_exit(harness)
        ws = data.get("workspacePaths") or data.get("workspace_paths") or []
        raw_cwd = data.get("cwd") or (ws[0] if isinstance(ws, list) and ws else "") or os.getcwd()

    cwd = os.path.realpath(os.path.expanduser(str(raw_cwd)))
    sentinel = find_sentinel(cwd)
    if not sentinel:
        empty_exit(harness)

    claimed = claim_sentinel(sentinel)
    if not claimed:
        empty_exit(harness)
    handoff_path, armed_at, mtime_ns = claimed
    session_title = claim_title(sentinel, mtime_ns, handoff_path)

    if not os.path.isfile(handoff_path):
        empty_exit(harness)

    age = max(0.0, time.time() - armed_at)
    age_str = f"{int(age // 3600)}h ago" if age >= 3600 else f"{int(age // 60)}m ago"

    try:
        with open(handoff_path, encoding="utf-8", errors="replace") as f:
            handoff = f.read()
    except OSError:
        empty_exit(harness)

    topic = ""
    for line in handoff.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            topic = re.sub(r"(?i)^handoff\s*[-—:]\s*", "", stripped[2:].strip()).strip()
            break

    topic_suffix = f": {topic}" if topic else ""
    banner = (
        f"📋 Handoff loaded ({age_str}){topic_suffix}. "
        f"Say 'resume' to pick up where you left off.\n   {handoff_path}"
    )
    recap_line = (
        f"open with a one-line recap naming what we were working on"
        f'{f" ({topic})" if topic else ""} so the user has their bearings, then '
    )
    directive = has_directive(handoff)
    first_move = (
        "carry out its ## Directive first (the user's own instruction for this "
        "session), then continue from its Next steps"
        if directive
        else "immediately continue from the handoff's Next steps"
    )
    is_idle_recap = harness == "agy" and _agy_is_idle_recap(data)
    if is_idle_recap:
        topic_paren = f" ({topic})" if topic else ""
        context = (
            f"A handoff (armed {age_str}) was pending for this directory and "
            "has been auto-loaded below after an idle /clear. For THIS message only, "
            f"reply with a brief one-line recap naming what we were working on{topic_paren} "
            "and where we left off, then stop and wait for the user — do NOT call any tools, "
            "edit files, or start Next steps yet. On the user's next message — even a bare "
            f"'resume'/'go' — {first_move}: act on them, don't re-summarize "
            "the whole handoff back. Read any "
            "referenced files before acting. Subagents the handoff marks running may "
            "still be alive under the same IDs; check their output locations before "
            "redoing their work."
            f"\n\n--- HANDOFF ({handoff_path}) ---\n{handoff}"
        )
    else:
        idle_recap_note = (
            " If the triggering message is a [cache-warmer] idle auto-load recap request, "
            "obey it: reply with only a brief one-line recap and wait without calling tools "
            "or acting on Next steps until the user replies."
            if harness == "agy"
            else ""
        )
        context = (
            f"A handoff (armed {age_str}) was pending for this directory and "
            "has been auto-loaded below. On the user's next message — even a bare "
            f"'resume'/'go' — {recap_line}{first_move}: act on them, don't re-summarize "
            "the whole handoff back. Read any "
            "referenced files before acting. Subagents the handoff marks running may "
            "still be alive under the same IDs; check their output locations before "
            f"redoing their work.{idle_recap_note}"
            f"\n\n--- HANDOFF ({handoff_path}) ---\n{handoff}"
        )

    if harness == "claude":
        hook_output = {"hookEventName": "SessionStart", "additionalContext": context}
        if session_title:
            # Restores the pre-clear title (Claude Code applies sessionTitle on source "clear").
            hook_output["sessionTitle"] = session_title
        print(json.dumps({"systemMessage": banner, "hookSpecificOutput": hook_output}))
    else:
        # Omit `metadata` (e.g. user_markdown): agy's hookcaller ScrubInternalFields
        # panics ("type mismatch: cannot convert string to message") on map<string, string>
        # values in SessionStart injectSteps and drops the entire hook response.
        print(
            json.dumps(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": context,
                            }
                        }
                    ]
                }
            )
        )
    sys.exit(0)


if __name__ == "__main__":
    main()

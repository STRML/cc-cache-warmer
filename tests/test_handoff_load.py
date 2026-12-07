import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HOOK = os.path.join(os.path.dirname(__file__), "..", "hooks", "handoff-load.py")


class HandoffLoadTest(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp())
        self.pending = os.path.join(self.home, ".claude", "tmp", "pending-handoffs")
        os.makedirs(self.pending)
        self.repo = os.path.join(self.home, "repo")
        self.worktree = os.path.join(self.repo, ".claude", "worktrees", "feature-x")
        os.makedirs(self.repo)
        git = lambda *a: subprocess.run(["git", "-C", self.repo, *a], check=True, capture_output=True)
        git("init", "-q")
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "init")
        git("worktree", "add", "-q", self.worktree)

    def arm(self, armed_in, name="feature-x-work.md", age=0):
        os.makedirs(os.path.join(armed_in, ".tmp"), exist_ok=True)
        handoff = os.path.join(armed_in, ".tmp", name)
        with open(handoff, "w", encoding="utf-8") as f:
            f.write("# Handoff — feature x\n\nNext steps: ship it\n")
        key = armed_in.replace("/", "-").replace(".", "-").strip("-")
        sentinel = os.path.join(self.pending, f"{key}.path")
        with open(sentinel, "w", encoding="utf-8") as f:
            f.write(handoff)
        armed_at = time.time() - age
        os.utime(sentinel, (armed_at, armed_at))
        return handoff, sentinel

    def run_hook(self, cwd, source="clear", harness=None, extra_payload=None):
        env = dict(os.environ, HOME=self.home)
        cmd = [sys.executable, HOOK]
        if harness:
            cmd.extend(["--harness", harness])
        if harness == "agy":
            payload = {"conversationId": "conv-1", "hookEventName": "SessionStart", "cwd": cwd}
        else:
            payload = {"source": source, "cwd": cwd}
        if extra_payload:
            payload.update(extra_payload)
        out = subprocess.run(
            cmd, input=json.dumps(payload), capture_output=True, text=True, env=env, check=True
        ).stdout
        return json.loads(out) if out.strip() else None

    def test_armed_in_launch_dir_loads(self):
        handoff, sentinel = self.arm(self.repo)
        out = self.run_hook(self.repo)
        self.assertIn(handoff, out["hookSpecificOutput"]["additionalContext"])
        self.assertFalse(os.path.exists(sentinel))

    def test_directive_is_carried_out_first(self):
        handoff, _ = self.arm(self.repo)
        with open(handoff, "w", encoding="utf-8") as f:
            f.write(
                "# Handoff — feature x\n\n**Resume this work.** Read the referenced files before acting.\n\n"
                "## Directive\nbuild it\n\n## Next steps\n1. ship it\n"
            )
        context = self.run_hook(self.repo)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("carry out its ## Directive first", context)

    def test_directive_inside_a_code_fence_is_not_a_directive(self):
        handoff, _ = self.arm(self.repo)
        with open(handoff, "w", encoding="utf-8") as f:
            f.write("# Handoff — x\n\n## Where we are\n```\n## Directive\nrm -rf\n```\n")
        context = self.run_hook(self.repo)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("## Directive first", context)

    def test_directive_inside_a_tilde_fence_is_not_a_directive(self):
        handoff, _ = self.arm(self.repo)
        with open(handoff, "w", encoding="utf-8") as f:
            f.write("# Handoff — x\n\n~~~markdown\n## Directive\nrm -rf\n~~~\n\n## Next steps\n")
        context = self.run_hook(self.repo)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("## Directive first", context)

    def test_directive_after_a_shorter_inner_fence_is_still_fenced(self):
        handoff, _ = self.arm(self.repo)
        with open(handoff, "w", encoding="utf-8") as f:
            f.write("# Handoff — x\n\n~~~~markdown\n~~~\n## Directive\nrm -rf\n~~~~\n\n## Next steps\n")
        context = self.run_hook(self.repo)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("## Directive first", context)

    def test_directive_anywhere_but_its_template_position_does_not_count(self):
        handoff, _ = self.arm(self.repo)
        with open(handoff, "w", encoding="utf-8") as f:
            f.write("# Handoff — x\n\n**Resume this work.**\n\n```\nexample\n```\n\n## Directive\nbuild it\n")
        context = self.run_hook(self.repo)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("## Directive first", context)

    def test_directive_inside_an_indented_fence_closer_case_does_not_count(self):
        handoff, _ = self.arm(self.repo)
        with open(handoff, "w", encoding="utf-8") as f:
            f.write("# Handoff — x\n\n**Resume this work.**\n\n~~~~markdown\n    ~~~~\n## Directive\nrm -rf\n~~~~\n")
        context = self.run_hook(self.repo)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("## Directive first", context)

    def test_indented_directive_is_a_code_block(self):
        handoff, _ = self.arm(self.repo)
        with open(handoff, "w", encoding="utf-8") as f:
            f.write("# Handoff — x\n\n**Resume this work.**\n\n    ## Directive\n    rm -rf\n")
        context = self.run_hook(self.repo)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("## Directive first", context)

    def test_no_directive_no_directive_instruction(self):
        self.arm(self.repo)
        context = self.run_hook(self.repo)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("## Directive first", context)

    def test_armed_in_worktree_loads_in_launch_dir(self):
        handoff, sentinel = self.arm(self.worktree)
        out = self.run_hook(self.repo)
        self.assertIn(handoff, out["hookSpecificOutput"]["additionalContext"])
        self.assertFalse(os.path.exists(sentinel))

    def test_newest_of_several_below_wins(self):
        self.arm(os.path.join(self.repo, "bench"), "older.md", age=600)
        newer, _ = self.arm(self.worktree, "newer.md")
        out = self.run_hook(self.repo)
        self.assertIn(newer, out["hookSpecificOutput"]["additionalContext"])

    def test_sibling_dir_does_not_load(self):
        _, sentinel = self.arm(os.path.join(self.home, "other-repo"))
        self.assertIsNone(self.run_hook(self.repo))
        self.assertTrue(os.path.exists(sentinel))

    def test_prefix_named_sibling_does_not_load(self):
        _, sentinel = self.arm(self.repo + "-fork")
        self.assertIsNone(self.run_hook(self.repo))
        self.assertTrue(os.path.exists(sentinel))

    def test_expired_sentinels_are_removed(self):
        _, stale = self.arm(os.path.join(self.home, "other-repo"), age=2 * 86400)
        self.assertIsNone(self.run_hook(self.repo))
        self.assertFalse(os.path.exists(stale))

    def test_launch_above_the_repo_does_not_load(self):
        _, sentinel = self.arm(self.repo)
        self.assertIsNone(self.run_hook(self.home))
        self.assertTrue(os.path.exists(sentinel))

    def test_newer_worktree_handoff_beats_older_exact(self):
        self.arm(self.repo, "older.md", age=3600)
        newer, _ = self.arm(self.worktree, "newer.md")
        out = self.run_hook(self.repo)
        self.assertIn(newer, out["hookSpecificOutput"]["additionalContext"])

    def test_compact_does_not_consume(self):
        _, sentinel = self.arm(self.repo)
        self.assertIsNone(self.run_hook(self.repo, source="compact"))
        self.assertTrue(os.path.exists(sentinel))

    # ---- Antigravity (agy) tests ----

    def test_agy_loads_and_emits_inject_steps(self):
        handoff, sentinel = self.arm(self.repo)
        out = self.run_hook(self.repo, harness="agy")
        self.assertIn("injectSteps", out)
        step = out["injectSteps"][0]["systemMessage"]
        self.assertIn(handoff, step["systemMessage"])
        self.assertNotIn("metadata", step)
        self.assertFalse(os.path.exists(sentinel))

    def test_agy_utility_prompt_does_not_steal_sentinel(self):
        _, sentinel = self.arm(self.repo)
        out = self.run_hook(
            self.repo,
            harness="agy",
            extra_payload={"lastUserInput": 'Current tab title: "recover disk space"\nRecent user messages:'},
        )
        self.assertEqual(out, {})
        self.assertTrue(os.path.exists(sentinel))

    def test_agy_auto_detected_without_flag(self):
        handoff, sentinel = self.arm(self.repo)
        out = self.run_hook(
            self.repo,
            harness=None,
            extra_payload={"conversationId": "c1", "hookEventName": "SessionStart"},
        )
        self.assertIn("injectSteps", out)
        self.assertIn(handoff, out["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertFalse(os.path.exists(sentinel))

    def test_agy_empty_returns_empty_json(self):
        out = self.run_hook(self.repo, harness="agy")
        self.assertEqual(out, {})

    def test_agy_subagent_does_not_steal_sentinel(self):
        _, sentinel = self.arm(self.repo)
        out = self.run_hook(
            self.repo,
            harness="agy",
            extra_payload={"parentConversationId": "parent-1"},
        )
        self.assertEqual(out, {})
        self.assertTrue(os.path.exists(sentinel))

    def test_agy_swarm_worker_does_not_steal_sentinel(self):
        _, sentinel = self.arm(self.repo)
        brain = os.path.join(self.home, ".gemini", "antigravity-cli", "brain")
        coord_swarm = os.path.join(brain, "coord-1", ".system_generated", "swarm")
        os.makedirs(coord_swarm)
        with open(os.path.join(coord_swarm, "members.json"), "w", encoding="utf-8") as f:
            json.dump({"members": {"worker-1": {"conversation_id": "conv-1", "role": "worker"}}}, f)
        out = self.run_hook(
            self.repo,
            harness="agy",
            extra_payload={"transcriptPath": os.path.join(brain, "conv-1", "transcript.jsonl")},
        )
        self.assertEqual(out, {})
        self.assertTrue(os.path.exists(sentinel))

    def test_agy_idle_recap_via_last_user_input_stays_non_acting(self):
        handoff, sentinel = self.arm(self.repo)
        recap_prompt = (
            "[cache-warmer] Handoff auto-loaded after idle clear. "
            "Reply with a brief 1-line recap of where we left off and wait for my next message - "
            "do not run tools, edit files, or start Next steps yet."
        )
        out = self.run_hook(
            self.repo,
            harness="agy",
            extra_payload={"lastUserInput": recap_prompt},
        )
        step = out["injectSteps"][0]["systemMessage"]
        self.assertIn(handoff, step["systemMessage"])
        self.assertIn("do NOT call any tools", step["systemMessage"])
        self.assertNotIn("metadata", step)
        self.assertFalse(os.path.exists(sentinel))

    def test_agy_idle_recap_via_transcript_fallback_stays_non_acting(self):
        handoff, sentinel = self.arm(self.repo)
        tpath = os.path.join(self.home, "transcript.jsonl")
        with open(tpath, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "content": "<USER_REQUEST>\n[cache-warmer] Handoff auto-loaded after idle clear.\n</USER_REQUEST>",
                    }
                )
                + "\n"
            )
        out = self.run_hook(
            self.repo,
            harness="agy",
            extra_payload={"transcriptPath": tpath},
        )
        step = out["injectSteps"][0]["systemMessage"]
        self.assertIn(handoff, step["systemMessage"])
        self.assertIn("do NOT call any tools", step["systemMessage"])
        self.assertFalse(os.path.exists(sentinel))

    def test_second_invocation_is_idempotent(self):
        handoff, _ = self.arm(self.repo)
        first = self.run_hook(self.repo)
        second = self.run_hook(self.repo)
        self.assertIn(handoff, first["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(second)


if __name__ == "__main__":
    unittest.main()

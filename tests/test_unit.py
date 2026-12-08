import importlib.machinery
import importlib.util
import json
import os
import signal
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BIN_PATH = Path(__file__).resolve().parent.parent / "bin" / "harness-cache-warmer"
_loader = importlib.machinery.SourceFileLoader("harness_cache_warmer", str(BIN_PATH))
_spec = importlib.util.spec_from_loader("harness_cache_warmer", _loader)
hcw = importlib.util.module_from_spec(_spec)
_loader.exec_module(hcw)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = os.environ.copy()
        for k in list(os.environ):
            if k.startswith(("HARNESS_CACHE_WARMER_", "CC_CACHE_WARMER_", "AGY_AUTO_COMPACT_")):
                os.environ.pop(k, None)
        self.cfg_file = Path(self.tmp.name) / "config.json"
        os.environ["HARNESS_CACHE_WARMER_CONFIG"] = str(self.cfg_file)
        os.environ["HARNESS_CACHE_WARMER_DATA"] = str(Path(self.tmp.name) / "data")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def test_defaults(self):
        cc = hcw.load_config("claude")
        self.assertEqual(cc["action"], "compact")
        self.assertEqual(cc["pings"], 3)
        self.assertEqual(cc["min_tokens"], 50_000)
        self.assertIsNone(cc["delay"])

        ag = hcw.load_config("agy")
        self.assertEqual(ag["action"], "compact")
        self.assertEqual(ag["pings"], 0)
        self.assertEqual(ag["min_tokens"], 200_000)
        self.assertEqual(ag["delay"], 1800)

    def test_config_file_top_level_and_per_harness(self):
        self.cfg_file.write_text(
            json.dumps(
                {
                    "action": "handoff",
                    "pings": 2,
                    "agy": {"action": "compact", "min_tokens": 150000},
                }
            ),
            encoding="utf-8",
        )
        cc = hcw.load_config("claude")
        self.assertEqual(cc["action"], "handoff")
        self.assertEqual(cc["pings"], 2)

        ag = hcw.load_config("agy")
        self.assertEqual(ag["action"], "compact")
        self.assertEqual(ag["pings"], 2)
        self.assertEqual(ag["min_tokens"], 150000)

    def test_env_overrides_config(self):
        self.cfg_file.write_text(json.dumps({"action": "compact", "pings": 1}), encoding="utf-8")
        os.environ["HARNESS_CACHE_WARMER_ACTION"] = "handoff"
        os.environ["CC_CACHE_WARMER_PINGS"] = "5"
        cc = hcw.load_config("claude")
        self.assertEqual(cc["action"], "handoff")
        self.assertEqual(cc["pings"], 5)

    def test_invalid_action_falls_back_to_compact(self):
        self.cfg_file.write_text(json.dumps({"action": "explode"}), encoding="utf-8")
        cc = hcw.load_config("claude", "S1")
        self.assertEqual(cc["action"], "compact")


class ScreenParsingTest(unittest.TestCase):
    def test_idle_agy_screen(self):
        s_idle = "\n".join(
            [
                "● Done.",
                "─" * 40,
                "> ",
                "─" * 40,
                "repo (main) │ auto │ Neon (H) │ ░░░░░░ 8%",
            ]
        )
        box, busy = hcw.parse_input_box(s_idle)
        self.assertEqual(box, [""])
        self.assertFalse(busy)
        self.assertEqual(hcw.input_text_from_box(box), "")

    def test_agy_bg_bar_and_spinner(self):
        s_bg_busy = "\n".join(
            [
                "⣟  Running command... 3s",
                "└ Tip: Use @ to mention files",
                "─" * 40,
                ">",
                "─" * 40,
                "  ● [15:47:02] bun proxy.js running",
                "─" * 40,
                "repo (main) │ auto │ Neon (H)",
            ]
        )
        box, busy = hcw.parse_input_box(s_bg_busy)
        self.assertEqual(box, [""])
        self.assertTrue(busy)

    def test_draft_and_exact_match(self):
        s_draft = "\n".join(["● Done.", "─" * 40, "> hey can you check", "─" * 40])
        box, busy = hcw.parse_input_box(s_draft)
        self.assertEqual(box, ["hey can you check"])
        self.assertFalse(busy)
        self.assertTrue(hcw.input_text_from_box(box))

        self.assertTrue(hcw.box_holds_exact(["/compact"], "/compact"))
        self.assertFalse(hcw.box_holds_exact(["/compactx"], "/compact"))
        self.assertTrue(
            hcw.box_holds_exact(
                ["[cache-warmer] Keep-alive ping", "to hold the prompt cache."],
                "[cache-warmer] Keep-alive ping to hold the prompt cache.",
            )
        )
        self.assertFalse(
            hcw.box_holds_exact(
                ["[cache-warmer] Keep-alive ping", "extra"],
                "[cache-warmer] Keep-alive ping to hold the prompt cache.",
            )
        )

    def test_modal_returns_none(self):
        s_modal = "\n".join(["─" * 40, "Allow run_command?", "[1] Yes  [2] No", "─" * 40])
        box, _ = hcw.parse_input_box(s_modal)
        self.assertIsNone(box)

    def test_claude_renamed_titled_top_border(self):
        s_titled = "\n".join(
            [
                "● Done.",
                "──────────────────────────── My Preserved Claude Title ─",
                "❯ ",
                "─" * 56,
                "  auto mode on",
            ]
        )
        box, busy = hcw.parse_input_box(s_titled)
        self.assertEqual(box, [""])
        self.assertFalse(busy)
        self.assertEqual(hcw.input_text_from_box(box), "")

        s_titled_draft = "\n".join(
            [
                "──────────────────────────── My Preserved Claude Title ─",
                "❯ draft text",
                "─" * 56,
            ]
        )
        box2, busy2 = hcw.parse_input_box(s_titled_draft)
        self.assertEqual(box2, ["draft text"])
        self.assertFalse(busy2)


class AgyTranscriptAndStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.old_env = os.environ.copy()
        os.environ["HARNESS_CACHE_WARMER_CONFIG"] = str(self.td / "missing-config.json")
        os.environ["HARNESS_CACHE_WARMER_DATA"] = str(self.td / "data")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def test_checkpoint_resets_context_tokens(self):
        tpath = self.td / "transcript.jsonl"
        records = [
            {
                "step_index": 1,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-06T13:00:00Z",
                "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>",
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-06T13:00:10Z",
                "input_tokens": 2250,
                "cache_read_tokens": 253665,
            },
            {
                "step_index": 3,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-06T13:30:54Z",
                "content": "<USER_REQUEST>\n/compact\n</USER_REQUEST>",
            },
            {
                "step_index": 4,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "created_at": "2026-12-06T13:31:40Z",
                "input_tokens": 2507,
                "cache_read_tokens": 254898,
            },
        ]
        tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        self.assertEqual(hcw.agy_context_tokens(str(tpath)), 0)
        self.assertEqual(hcw.agy_last_activity(str(tpath)), hcw.parse_iso_epoch("2026-12-06T13:31:40Z"))

        records.append(
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-06T14:00:05Z",
                "input_tokens": 28814,
                "cache_read_tokens": 0,
            }
        )
        tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        self.assertEqual(hcw.agy_context_tokens(str(tpath)), 28814)

    def test_pre_invocation_own_pending_vs_user_prompt(self):
        sdir = self.td / "session"
        sdir.mkdir()
        tpath = self.td / "t2.jsonl"
        records = [
            {
                "step_index": 1,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-06T13:00:00Z",
                "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>",
            },
            {
                "step_index": 3,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-06T13:30:54Z",
                "content": "<USER_REQUEST>\n/compact\n</USER_REQUEST>",
            },
        ]
        tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        (sdir / "last_user_step").write_text("1", encoding="utf-8")
        (sdir / "pending").write_text("/compact", encoding="utf-8")
        (sdir / "sent_at").write_text("2026-12-06T13:30:53Z", encoding="utf-8")
        (sdir / "pings").write_text("0", encoding="utf-8")
        fake_timer = sdir / "timer.999999"
        fake_timer.touch()

        hcw.on_agy_pre_invocation("test", sdir, {"conversationId": "test", "lastUserInput": "/compact"}, str(tpath))
        self.assertTrue(fake_timer.exists())
        self.assertFalse((sdir / "pending").exists())
        self.assertTrue((sdir / "quiet").exists())
        self.assertEqual(hcw.read_int_file(sdir / "pings", 0), 1)

        records.append(
            {
                "step_index": 4,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-06T14:00:00Z",
                "content": "<USER_REQUEST>\nfix it\n</USER_REQUEST>",
            }
        )
        tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        (sdir / "handoff_pending").write_text("{}", encoding="utf-8")
        hcw.on_agy_pre_invocation("test", sdir, {"conversationId": "test", "lastUserInput": "fix it"}, str(tpath))
        self.assertFalse(fake_timer.exists())
        self.assertFalse((sdir / "handoff_pending").exists())
        self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 0)

    def test_fresh_handoff_sentinel_verification(self):
        os.environ["HOME"] = str(self.td)
        pending_dir = self.td / ".claude" / "tmp" / "pending-handoffs"
        pending_dir.mkdir(parents=True)
        proj = self.td / "proj"
        (proj / ".tmp").mkdir(parents=True)
        handoff = proj / ".tmp" / "my-work.md"
        handoff.write_text("# Handoff — my work\n\nNext steps\n", encoding="utf-8")

        real_proj = os.path.realpath(str(proj))
        sentinel = pending_dir / f"{hcw.encode_cwd(real_proj)}.path"
        sentinel.write_text(str(handoff), encoding="utf-8")

        now = time.time()
        # Fresh sentinel passes
        found = hcw.find_fresh_handoff_sentinel(str(proj), now - 5)
        self.assertIsNotNone(found)
        self.assertEqual(found[1], str(handoff))

        # Stale sentinel (older than armed_since) is rejected
        os.utime(sentinel, (now - 60, now - 60))
        self.assertIsNone(hcw.find_fresh_handoff_sentinel(str(proj), now - 5))

        # Empty handoff file is rejected
        os.utime(sentinel, (now, now))
        handoff.write_text("   \n", encoding="utf-8")
        self.assertIsNone(hcw.find_fresh_handoff_sentinel(str(proj), now - 5))

    def test_pre_invocation_preserves_handoff_pending_across_tool_calls(self):
        """agy fires PreInvocation before every model call in a turn (tool-use loop).
        Subsequent PreInvocations of our own handoff turn must NOT drop handoff_pending."""
        sdir = self.td / "session-multi"
        sdir.mkdir()
        tpath = self.td / "t-multi.jsonl"
        hp = hcw.handoff_prompt()
        records = [
            {
                "step_index": 10,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-07T15:00:00Z",
                "content": "<USER_REQUEST>\nwork on ui\n</USER_REQUEST>",
            },
        ]
        tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        (sdir / "last_user_step").write_text("10", encoding="utf-8")
        (sdir / "pending").write_text(hp, encoding="utf-8")
        (sdir / "pending_pings").write_text("1", encoding="utf-8")
        (sdir / "sent_at").write_text("2026-12-07T15:40:07Z", encoding="utf-8")
        (sdir / "handoff_pending").write_text(json.dumps({"armed_since": 1.0, "cwd": "/tmp"}), encoding="utf-8")
        (sdir / "pings").write_text("0", encoding="utf-8")

        # PreInvocation #1: transcript hasn't flushed step 11 yet; matched via payload_prompt.
        hcw.on_agy_pre_invocation("multi", sdir, {"conversationId": "multi", "lastUserInput": hp}, str(tpath))
        self.assertFalse((sdir / "pending").exists())
        self.assertTrue((sdir / "handoff_pending").exists())
        self.assertTrue((sdir / "quiet").exists())
        self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 1)
        self.assertEqual(hcw.read_str_file(sdir / "own_turn"), hp)

        # PreInvocation #2: transcript now flushed step 11 with hp (delayed flush).
        records.append(
            {
                "step_index": 11,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-07T15:40:08Z",
                "content": f"<USER_REQUEST>\n{hp}\n</USER_REQUEST>",
            }
        )
        tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        hcw.on_agy_pre_invocation("multi", sdir, {"conversationId": "multi", "lastUserInput": hp}, str(tpath))
        self.assertTrue((sdir / "handoff_pending").exists())
        self.assertTrue((sdir / "quiet").exists())
        self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 1)
        self.assertEqual(hcw.read_int_file(sdir / "last_user_step", -1), 11)

        # PreInvocation #3..#5: further tool calls in the same handoff turn (step_idx == last_seen).
        for payload in (
            {"conversationId": "multi", "lastUserInput": hp},
            {"conversationId": "multi"},
        ):
            hcw.on_agy_pre_invocation("multi", sdir, payload, str(tpath))
            self.assertTrue((sdir / "handoff_pending").exists())
            self.assertTrue((sdir / "quiet").exists())
            self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 1)

        # Real user interruption mid-handoff STILL cancels handoff_pending and resets pings.
        hcw.on_agy_pre_invocation(
            "multi", sdir, {"conversationId": "multi", "lastUserInput": "wait stop"}, str(tpath)
        )
        self.assertFalse((sdir / "handoff_pending").exists())
        self.assertFalse((sdir / "own_turn").exists())
        self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 0)

    def test_pre_invocation_recap_prompt_in_fresh_session(self):
        sdir = self.td / "session-fresh"
        tpath = self.td / "t-fresh.jsonl"
        records = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-07T15:42:00Z",
                "content": f"<USER_REQUEST>\n{hcw.HANDOFF_RECAP_PROMPT}\n</USER_REQUEST>",
            }
        ]
        tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

        hcw.on_agy_pre_invocation(
            "fresh", sdir, {"conversationId": "fresh", "lastUserInput": hcw.HANDOFF_RECAP_PROMPT}, str(tpath)
        )
        self.assertTrue((sdir / "quiet").exists())
        self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 1)  # cfg["pings"]=0 -> 1 (done)
        self.assertEqual(hcw.read_int_file(sdir / "last_user_step", -1), 0)

        # User's next real prompt resets pings back to 0 so normal warming/handoff resumes.
        records.append(
            {
                "step_index": 3,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-07T16:00:00Z",
                "content": "<USER_REQUEST>\nresume\n</USER_REQUEST>",
            }
        )
        tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        hcw.on_agy_pre_invocation(
            "fresh", sdir, {"conversationId": "fresh", "lastUserInput": "resume"}, str(tpath)
        )
        self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 0)
        self.assertFalse((sdir / "quiet").exists())

    def test_deliver_agy_recap_after_clear_guards(self):
        os.environ["HARNESS_CACHE_WARMER_SETTLE"] = "0.05"
        sentinel = self.td / "pending.path"
        sentinel.write_text("/tmp/handoff.md", encoding="utf-8")
        empty_screen = "\n".join(["─" * 40, "> ", "─" * 40])
        typed_screen = "\n".join(["─" * 40, f"> {hcw.HANDOFF_RECAP_PROMPT}", "─" * 40])
        draft_screen = "\n".join(["─" * 40, "> user started typing", "─" * 40])

        # Happy path: empty box -> settle -> type recap -> exact read-back -> Enter.
        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(hcw, "read_screen", side_effect=[empty_screen, empty_screen, typed_screen]),
            mock.patch.object(hcw, "type_text", return_value=True) as m_type,
            mock.patch.object(hcw, "press_enter", return_value=True) as m_enter,
        ):
            ok = hcw.deliver_agy_recap_after_clear("A1", "cmux", "S1", 123, "start", sentinel)
        self.assertTrue(ok)
        m_type.assert_called_once_with("cmux", "S1", hcw.HANDOFF_RECAP_PROMPT)
        m_enter.assert_called_once_with("cmux", "S1")

        # User already typed a draft during settle -> aborts without typing.
        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(hcw, "read_screen", side_effect=[empty_screen, draft_screen]),
            mock.patch.object(hcw, "type_text") as m_type2,
            mock.patch.object(hcw, "press_enter") as m_enter2,
        ):
            ok2 = hcw.deliver_agy_recap_after_clear("A1", "cmux", "S1", 123, "start", sentinel)
        self.assertFalse(ok2)
        m_type2.assert_not_called()
        m_enter2.assert_not_called()

        # Sentinel already consumed by user -> aborts without typing.
        sentinel.unlink()
        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(hcw, "type_text") as m_type3,
        ):
            ok3 = hcw.deliver_agy_recap_after_clear("A1", "cmux", "S1", 123, "start", sentinel)
        self.assertFalse(ok3)
        m_type3.assert_not_called()


class SessionTitlePreservationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.old_env = os.environ.copy()
        os.environ["HOME"] = str(self.td)
        os.environ["HARNESS_CACHE_WARMER_CONFIG"] = str(self.td / "missing-config.json")
        os.environ["HARNESS_CACHE_WARMER_DATA"] = str(self.td / "data")
        os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def test_unescape_pbtxt_and_sanitize(self):
        self.assertEqual(
            hcw._unescape_pbtxt_string(r'Fix \"copy-if-absent\" \342\200\224 merge\\sync'),
            'Fix "copy-if-absent" — merge\\sync',
        )
        self.assertEqual(hcw._unescape_pbtxt_string(r"hello\nworld\t\u2713"), "hello\nworld\t✓")
        self.assertEqual(hcw.sanitize_session_title("  foo\n\tbar\r\nbaz  "), "foo bar baz")
        long_title = " ".join(f"word{i}" for i in range(60))
        self.assertGreater(len(long_title), 300)
        self.assertEqual(hcw.sanitize_session_title(long_title), long_title)

    def test_poisoned_filter_keeps_titles_about_the_warmer_itself(self):
        for good in (
            "Cache Warmer session title fix",
            "Cache Warmer Handoff bug fix",
            "cache-warmer TTL tuning",
            "Handoff auto-loaded recap is wrong",
            "[cache-warmer] ping bug fix",
        ):
            self.assertTrue(hcw.is_usable_session_title(good), msg=good)
        for bad in ("Cache-Warmer Handoff Recap", "cache warmer handoff recap"):
            self.assertFalse(hcw.is_usable_session_title(bad), msg=bad)

    def test_titled_line_inside_box_is_never_a_bottom_border(self):
        screen = "\n".join(
            [
                "─" * 40,
                "❯ /rename Useful Title",
                "──── extra user text ─",
                "─" * 40,
            ]
        )
        box, _ = hcw.parse_input_box(screen)
        self.assertIsNone(box)

        stacked = "\n".join(
            [
                "─" * 40,
                "❯ /rename Useful Title",
                "──── extra user text ─",
                "❯ /rename Useful Title",
                "─" * 40,
            ]
        )
        box2, _ = hcw.parse_input_box(stacked)
        self.assertIsNone(box2)

        narrow_bottom = "\n".join(["─" * 40, "❯ /rename Useful Title", "  extra", "─" * 12, "─" * 40])
        box3, _ = hcw.parse_input_box(narrow_bottom)
        self.assertIsNone(box3)

    def test_user_prompt_on_the_pane_cancels_the_post_clear_worker(self):
        os.environ["CMUX_SURFACE_ID"] = "SURF-9"
        os.environ.pop("TERM_PROGRAM", None)
        os.environ.pop("HC_TERMINAL_ID", None)
        ps = mock.patch.object(hcw, "process_started", return_value="start")
        ps.start()
        self.addCleanup(ps.stop)
        claim = hcw.claim_post_clear("claude", "SURF-9", "/rename alpha")
        with mock.patch.object(hcw.os, "kill") as m_kill:
            hcw.cancel_post_clear_workers("claude", "/rename alpha")
            hcw.cancel_post_clear_workers("claude", "")
            self.assertTrue(claim.exists())
            m_kill.assert_not_called()
            hcw.cancel_post_clear_workers("claude", "a real user prompt")
            self.assertFalse(claim.exists())
            m_kill.assert_called_once_with(os.getpid(), signal.SIGTERM)

        # A stale claim whose PID now belongs to another process is removed, never signaled.
        stale = hcw.claim_post_clear("claude", "SURF-9", "/rename alpha")
        with (
            mock.patch.object(hcw, "process_started", return_value="someone else"),
            mock.patch.object(hcw.os, "kill") as m_kill2,
        ):
            hcw.cancel_post_clear_workers("claude", "a real user prompt")
        self.assertFalse(stale.exists())
        m_kill2.assert_not_called()
        ps.stop()

        empty_screen = "\n".join(["─" * 50, "❯ ", "─" * 50])

        def cancel_on_read(_mux, _pane):
            hcw.cancel_post_clear_workers("claude", "user is back")
            return empty_screen

        with (
            mock.patch.object(hcw.os, "kill"),
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(hcw, "read_screen", side_effect=cancel_on_read),
            mock.patch.object(hcw, "type_text", return_value=True) as m_type,
        ):
            self.assertFalse(hcw.deliver_claude_rename_after_clear("S1", "cmux", "SURF-9", 123, "start", "T"))
        m_type.assert_not_called()
        self.assertEqual(list(hcw.post_clear_claim_dir("claude").glob("*")), [])

    def test_unsent_rename_left_in_box_is_submitted_before_recap(self):
        os.environ["HARNESS_CACHE_WARMER_SETTLE"] = "0.02"
        sentinel = self.td / "pending.path"
        sentinel.write_text("/tmp/handoff.md", encoding="utf-8")
        rename_cmd = "/rename Title"
        empty_screen = "\n".join(["─" * 50, "> ", "─" * 50])
        rename_screen = "\n".join(["─" * 50, f"> {rename_cmd}", "─" * 50])
        recap_screen = "\n".join(["─" * 50, f"> {hcw.HANDOFF_RECAP_PROMPT}", "─" * 50])
        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(
                hcw,
                "read_screen",
                side_effect=[
                    empty_screen, empty_screen,   # /clear settled
                    rename_screen,                # read-back of /rename
                    rename_screen,                # still in box after failed Enter
                    empty_screen,                 # gone after one more Enter
                    empty_screen, empty_screen,   # settled after retry
                    recap_screen,                 # read-back of recap
                ],
            ),
            mock.patch.object(hcw, "type_text", return_value=True) as m_type,
            mock.patch.object(hcw, "press_enter", side_effect=[False, True, True]) as m_enter,
        ):
            ok = hcw.deliver_agy_recap_after_clear("A1", "cmux", "S1", 123, "start", sentinel, title="Title")
        self.assertTrue(ok)
        self.assertEqual(m_type.call_args_list[-1].args, ("cmux", "S1", hcw.HANDOFF_RECAP_PROMPT))
        self.assertEqual(m_enter.call_count, 3)

    def test_rename_eaten_by_autocomplete_after_failed_enter_still_loads_recap(self):
        os.environ["HARNESS_CACHE_WARMER_SETTLE"] = "0.02"
        sentinel = self.td / "pending.path"
        sentinel.write_text("/tmp/handoff.md", encoding="utf-8")
        rename_cmd = "/rename Title"
        empty_screen = "\n".join(["─" * 50, "> ", "─" * 50])
        rename_screen = "\n".join(["─" * 50, f"> {rename_cmd}", "─" * 50])
        recap_screen = "\n".join(["─" * 50, f"> {hcw.HANDOFF_RECAP_PROMPT}", "─" * 50])
        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(hcw.time, "sleep"),
            mock.patch.object(
                hcw,
                "read_screen",
                side_effect=[
                    empty_screen, empty_screen,   # /clear settled
                    rename_screen,                # read-back of /rename
                    rename_screen,                # Enter failed
                    rename_screen,                # retry eaten by autocomplete
                    empty_screen,                 # third Enter submitted it
                    empty_screen, empty_screen,   # settled
                    recap_screen,                 # read-back of recap
                ],
            ),
            mock.patch.object(hcw, "type_text", return_value=True) as m_type,
            mock.patch.object(hcw, "press_enter", side_effect=[False, True, True, True]),
        ):
            ok = hcw.deliver_agy_recap_after_clear("A1", "cmux", "S1", 123, "start", sentinel, title="Title")
        self.assertTrue(ok)
        self.assertEqual(m_type.call_args_list[-1].args, ("cmux", "S1", hcw.HANDOFF_RECAP_PROMPT))

    def test_failed_rename_still_loads_agy_recap(self):
        os.environ["HARNESS_CACHE_WARMER_SETTLE"] = "0.02"
        sentinel = self.td / "pending.path"
        sentinel.write_text("/tmp/handoff.md", encoding="utf-8")
        empty_screen = "\n".join(["─" * 50, "> ", "─" * 50])
        recap_screen = "\n".join(["─" * 50, f"> {hcw.HANDOFF_RECAP_PROMPT}", "─" * 50])
        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(
                hcw,
                "read_screen",
                side_effect=[empty_screen, empty_screen, empty_screen, empty_screen, empty_screen, recap_screen],
            ),
            mock.patch.object(hcw, "type_text", side_effect=[False, True]) as m_type,
            mock.patch.object(hcw, "press_enter", return_value=True) as m_enter,
        ):
            ok = hcw.deliver_agy_recap_after_clear("A1", "cmux", "S1", 123, "start", sentinel, title="Title")
        self.assertTrue(ok)
        self.assertEqual(m_type.call_args_list[-1].args, ("cmux", "S1", hcw.HANDOFF_RECAP_PROMPT))
        m_enter.assert_called_once_with("cmux", "S1")

    def test_failed_second_enter_is_not_reported_as_renamed(self):
        os.environ["HARNESS_CACHE_WARMER_SETTLE"] = "0.02"
        rename_cmd = "/rename alpha"
        empty_screen = "\n".join(["─" * 50, "❯ ", "─" * 50])
        rename_screen = "\n".join(["─" * 50, f"❯ {rename_cmd}", "─" * 50])
        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(
                hcw, "read_screen", side_effect=[empty_screen, empty_screen, rename_screen, rename_screen]
            ),
            mock.patch.object(hcw, "type_text", return_value=True),
            mock.patch.object(hcw, "press_enter", side_effect=[True, False]) as m_enter,
        ):
            ok = hcw.deliver_claude_rename_after_clear("S1", "cmux", "SURF-1", 123, "start", "alpha")
        self.assertFalse(ok)
        self.assertEqual(m_enter.call_count, 2)

    def test_agy_title_from_pbtxt_and_sqlite_fallback(self):
        app_dir = self.td / ".agy-sigint" / ".gemini" / "antigravity-cli"
        ann_dir = app_dir / "annotations"
        ann_dir.mkdir(parents=True)
        tpath = app_dir / "brain" / "conv-pbtxt" / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True)
        tpath.write_text("", encoding="utf-8")

        (ann_dir / "conv-pbtxt.pbtxt").write_text(
            'pinned: true\ntitle:"AI Swarm \\"Deslop\\" & Chaos"\n',
            encoding="utf-8",
        )
        self.assertEqual(hcw.agy_session_title("conv-pbtxt", str(tpath)), 'AI Swarm "Deslop" & Chaos')

        # Fallback to conversation_summaries.db when pbtxt is missing.
        db_path = app_dir / "conversation_summaries.db"
        con = sqlite3.connect(str(db_path))
        con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT)")
        con.execute("INSERT INTO conversation_summaries VALUES (?, ?)", ("conv-db", "Triage Command"))
        con.commit()
        con.close()

        tpath2 = app_dir / "brain" / "conv-db" / ".system_generated" / "logs" / "transcript.jsonl"
        self.assertEqual(hcw.agy_session_title("conv-db", str(tpath2)), "Triage Command")

    def test_claude_title_prefers_custom_over_ai_title(self):
        tpath = self.td / "claude.jsonl"
        records = [
            {"type": "ai-title", "aiTitle": "Auto Initial Name", "sessionId": "S1"},
            {"type": "user", "message": {"role": "user", "content": "hi"}},
            {"type": "custom-title", "customTitle": "alpha-msa", "sessionId": "S1"},
            {"type": "ai-title", "aiTitle": "Later Auto Name", "sessionId": "S1"},
        ]
        tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        self.assertEqual(hcw.claude_session_title(str(tpath)), "alpha-msa")

        # Without custom-title, latest ai-title wins.
        tpath2 = self.td / "claude-ai.jsonl"
        records2 = [
            {"type": "ai-title", "aiTitle": "First Auto", "sessionId": "S2"},
            {"type": "ai-title", "aiTitle": "[CcDe] script safety tests", "sessionId": "S2"},
        ]
        tpath2.write_text("\n".join(json.dumps(r) for r in records2) + "\n", encoding="utf-8")
        self.assertEqual(hcw.claude_session_title(str(tpath2)), "[CcDe] script safety tests")

    def test_resolve_preserved_title_filters_poisoned_and_falls_back_to_handoff(self):
        app_dir = self.td / ".gemini" / "antigravity-cli"
        ann_dir = app_dir / "annotations"
        ann_dir.mkdir(parents=True)
        tpath = app_dir / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
        handoff = self.td / "handoff.md"
        handoff.write_text("# Handoff — parts manual followups\n\n## Next steps\n1. ship\n", encoding="utf-8")

        # Poisoned pre-clear title falls back to handoff topic.
        for bad in (
            "Cache-Warmer Handoff Recap",
            "Cache Warmer Handoff Recap",
            "New Conversation",
        ):
            (ann_dir / "conv-1.pbtxt").write_text(f'title:"{bad}"\n', encoding="utf-8")
            self.assertEqual(
                hcw.resolve_preserved_title("agy", "conv-1", str(tpath), str(handoff)),
                "parts manual followups",
                msg=f"bad={bad}",
            )

        # Real pre-clear title (even mentioning "handoff" in a real repo task) is preserved.
        (ann_dir / "conv-1.pbtxt").write_text('title:"Fixing Agy Auto Handoff Resume"\n', encoding="utf-8")
        self.assertEqual(
            hcw.resolve_preserved_title("agy", "conv-1", str(tpath), str(handoff)),
            "Fixing Agy Auto Handoff Resume",
        )

    def test_deliver_agy_recap_with_title_renames_before_recap(self):
        os.environ["HARNESS_CACHE_WARMER_SETTLE"] = "0.02"
        sentinel = self.td / "pending.path"
        sentinel.write_text("/tmp/handoff.md", encoding="utf-8")
        title = "AI Swarm Deslop and Chaos Integration"
        rename_cmd = f"/rename {title}"
        empty_screen = "\n".join(["─" * 50, "> ", "─" * 50])
        rename_screen = "\n".join(["─" * 50, f"> {rename_cmd}", "─" * 50])
        recap_screen = "\n".join(["─" * 50, f"> {hcw.HANDOFF_RECAP_PROMPT}", "─" * 50])

        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(
                hcw,
                "read_screen",
                side_effect=[
                    empty_screen,   # wait /clear empty
                    empty_screen,   # wait /clear settle
                    rename_screen,  # exact read-back for /rename
                    empty_screen,   # /rename slash re-check (already submitted)
                    empty_screen,   # wait /rename empty
                    empty_screen,   # wait /rename settle
                    recap_screen,   # exact read-back for recap
                ],
            ),
            mock.patch.object(hcw, "type_text", return_value=True) as m_type,
            mock.patch.object(hcw, "press_enter", return_value=True) as m_enter,
        ):
            ok = hcw.deliver_agy_recap_after_clear("A1", "cmux", "S1", 123, "start", sentinel, title=title)
        self.assertTrue(ok)
        self.assertEqual(
            [c.args for c in m_type.call_args_list],
            [("cmux", "S1", rename_cmd), ("cmux", "S1", hcw.HANDOFF_RECAP_PROMPT)],
        )
        self.assertEqual(m_enter.call_count, 2)

        # If a draft appears while settling after /rename, abort before sending recap.
        draft_screen = "\n".join(["─" * 50, "> user returned", "─" * 50])
        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(
                hcw,
                "read_screen",
                side_effect=[
                    empty_screen,
                    empty_screen,
                    rename_screen,
                    empty_screen,
                    empty_screen,
                    draft_screen,
                ],
            ),
            mock.patch.object(hcw, "type_text", return_value=True) as m_type2,
            mock.patch.object(hcw, "press_enter", return_value=True) as m_enter2,
        ):
            ok2 = hcw.deliver_agy_recap_after_clear("A1", "cmux", "S1", 123, "start", sentinel, title=title)
        self.assertFalse(ok2)
        m_type2.assert_called_once_with("cmux", "S1", rename_cmd)
        self.assertEqual(m_enter2.call_count, 1)

    def test_deliver_claude_rename_after_clear(self):
        os.environ["HARNESS_CACHE_WARMER_SETTLE"] = "0.02"
        title = "alpha-msa"
        rename_cmd = f"/rename {title}"
        empty_screen = "\n".join(["─" * 50, "❯ ", "─" * 50])
        rename_screen = "\n".join(["─" * 50, f"❯ {rename_cmd}", "─" * 50])

        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(
                hcw,
                "read_screen",
                side_effect=[empty_screen, empty_screen, rename_screen, empty_screen],
            ),
            mock.patch.object(hcw, "type_text", return_value=True) as m_type,
            mock.patch.object(hcw, "press_enter", return_value=True) as m_enter,
        ):
            ok = hcw.deliver_claude_rename_after_clear("S1", "cmux", "SURF-1", 123, "start", title)
        self.assertTrue(ok)
        m_type.assert_called_once_with("cmux", "SURF-1", rename_cmd)
        m_enter.assert_called_once_with("cmux", "SURF-1")

        # hc terminal uses single-call hc_submit.
        with (
            mock.patch.object(hcw, "process_started", return_value="start"),
            mock.patch.object(hcw, "read_screen", side_effect=[empty_screen, empty_screen]),
            mock.patch.object(hcw, "hc_submit", return_value="ok") as m_hc,
        ):
            ok_hc = hcw.deliver_claude_rename_after_clear("S1", "hc", "t7", 123, "start", title)
        self.assertTrue(ok_hc)
        m_hc.assert_called_once_with("claude", "S1", "t7", rename_cmd)


class DeliverConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.old_env = os.environ.copy()
        for k in list(os.environ):
            if k.startswith(("HARNESS_CACHE_WARMER_", "CC_CACHE_WARMER_", "AGY_AUTO_COMPACT_")):
                os.environ.pop(k, None)
        os.environ["HARNESS_CACHE_WARMER_CONFIG"] = str(self.td / "missing-config.json")
        os.environ["HARNESS_CACHE_WARMER_DATA"] = str(self.td / "data")
        os.environ["HC_TERMINAL_ID"] = "pane-1"
        os.environ["CLAUDE_PID"] = str(os.getpid())
        self.kill_patcher = mock.patch.object(hcw.os, "kill")
        self.kill_mock = self.kill_patcher.start()

    def tearDown(self):
        self.kill_patcher.stop()
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def _arm_sdir(self, name: str = "S1", pings: int = 0) -> tuple[Path, str]:
        sdir = self.td / "data" / name
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "pings").write_text(str(pings), encoding="utf-8")
        with hcw.session_lock(sdir):
            gen = hcw.bump_gen(sdir)
            (sdir / f"timer.{os.getpid()}").touch()
        return sdir, gen

    def test_hc_hold_seconds_rejects_non_finite(self):
        for bad in ("inf", "-inf", "nan", "0", "-3", "nope"):
            os.environ["HARNESS_CACHE_WARMER_HC_HOLD"] = bad
            self.assertEqual(hcw.hc_hold_seconds(), 5.0, msg=f"bad={bad}")
        os.environ["HARNESS_CACHE_WARMER_HC_HOLD"] = "1.25"
        self.assertEqual(hcw.hc_hold_seconds(), 1.25)

    def test_hc_own_prompt_in_flight_commits_without_invalidating(self):
        sdir, gen = self._arm_sdir("S-own", pings=0)

        def fake_hc_submit(_harness, _sid, _pane, text):
            # Own UserPromptSubmit fires before hc_submit returns.
            hcw.on_claude_prompt("S-own", sdir, {"prompt": text})
            self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 1)
            self.assertFalse((sdir / "pending").exists())
            self.assertFalse((sdir / "pending_pings").exists())
            self.assertTrue((sdir / "quiet").exists())
            self.assertEqual(hcw.read_gen(sdir), gen)
            return "ok"

        with mock.patch.object(hcw, "hc_submit", side_effect=fake_hc_submit):
            ok, _ = hcw.deliver_text(
                "claude", "S-own", sdir, "", "hc", "pane-1", 0.0, os.getpid(), "start",
                hcw.WARM_PROMPT, 1, my_gen=gen,
            )

        self.assertTrue(ok)
        self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 1)
        self.assertFalse((sdir / f"timer.{os.getpid()}").exists())
        self.kill_mock.assert_not_called()

    def test_hc_own_prompt_and_fast_stop_in_flight(self):
        sdir, gen = self._arm_sdir("S-fast", pings=3)

        def fake_hc_submit(_harness, _sid, _pane, text):
            # Own prompt commits pings=4, then a fast Stop runs before hc_submit returns.
            hcw.on_claude_prompt("S-fast", sdir, {"prompt": text})
            with mock.patch.object(hcw, "spawn_detached") as sp:
                hcw.on_stop("claude", "S-fast", sdir, {"cwd": str(self.td)}, "")
                sp.assert_not_called()
            self.assertNotEqual(hcw.read_gen(sdir), gen)
            return "ok"

        with mock.patch.object(hcw, "hc_submit", side_effect=fake_hc_submit):
            ok, _ = hcw.deliver_text(
                "claude", "S-fast", sdir, "", "hc", "pane-1", 0.0, os.getpid(), "start",
                "/compact", 4, my_gen=gen,
            )

        self.assertFalse(ok)
        self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 4)
        self.assertFalse((sdir / "pending_pings").exists())

    def test_hc_real_prompt_during_send_leaves_replacement_intact(self):
        for status in ("cancelled", "ok"):
            sdir, gen = self._arm_sdir(f"S-real-{status}", pings=2)

            def fake_hc_submit(_harness, _sid, _pane, _text, _sdir=sdir, _status=status):
                hcw.on_claude_prompt(_sdir.name, _sdir, {"prompt": "real user prompt"})
                self.assertEqual(hcw.read_int_file(_sdir / "pings", -1), 0)
                # Simulate a replacement worker arming new state.
                (_sdir / "pending").write_text("replacement", encoding="utf-8")
                (_sdir / "sent_at").write_text("new-ts", encoding="utf-8")
                (_sdir / "handoff_pending").write_text("new-meta", encoding="utf-8")
                (_sdir / "pings").write_text("1", encoding="utf-8")
                return _status

            with mock.patch.object(hcw, "hc_submit", side_effect=fake_hc_submit):
                ok, _ = hcw.deliver_text(
                    "claude", sdir.name, sdir, "", "hc", "pane-1", 0.0, os.getpid(), "start",
                    hcw.WARM_PROMPT, 3, handoff_meta="old-meta", my_gen=gen,
                )

            self.assertFalse(ok)
            self.kill_mock.assert_called_with(os.getpid(), signal.SIGTERM)
            self.assertEqual(hcw.read_str_file(sdir / "pending"), "replacement")
            self.assertEqual(hcw.read_str_file(sdir / "sent_at"), "new-ts")
            self.assertEqual(hcw.read_str_file(sdir / "handoff_pending"), "new-meta")
            self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 1)

    def test_non_hc_press_enter_failure_respects_gen_and_rolls_back_when_current(self):
        # Case 1: replacement starts while press_enter fails -> skip rollback.
        sdir, gen = self._arm_sdir("S-enter-replaced", pings=1)
        screen = "\n".join(["─" * 40, f"❯ {hcw.WARM_PROMPT}", "─" * 40])

        def fake_enter_replaced(_mux, _pane):
            hcw.on_claude_prompt("S-enter-replaced", sdir, {"prompt": "real user"})
            (sdir / "pending").write_text("new-pending", encoding="utf-8")
            (sdir / "sent_at").write_text("new-ts", encoding="utf-8")
            (sdir / "handoff_pending").write_text("new-meta", encoding="utf-8")
            (sdir / "pings").write_text("2", encoding="utf-8")
            return False

        with (
            mock.patch.object(hcw, "type_text", return_value=True),
            mock.patch.object(hcw, "session_idle", return_value=True),
            mock.patch.object(hcw, "read_screen", return_value=screen),
            mock.patch.object(hcw, "press_enter", side_effect=fake_enter_replaced),
        ):
            ok, _ = hcw.deliver_text(
                "claude", "S-enter-replaced", sdir, "", "tmux", "%1", 0.0, os.getpid(), "start",
                hcw.WARM_PROMPT, 2, handoff_meta="old-meta", my_gen=gen,
            )

        self.assertFalse(ok)
        self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 2)
        self.assertEqual(hcw.read_str_file(sdir / "pending"), "new-pending")
        self.assertEqual(hcw.read_str_file(sdir / "sent_at"), "new-ts")
        self.assertEqual(hcw.read_str_file(sdir / "handoff_pending"), "new-meta")

        # Case 2: no intervening prompt -> rolls back pings and cleans pending files.
        sdir2, gen2 = self._arm_sdir("S-enter-rollback", pings=1)
        with (
            mock.patch.object(hcw, "type_text", return_value=True),
            mock.patch.object(hcw, "session_idle", return_value=True),
            mock.patch.object(hcw, "read_screen", return_value=screen),
            mock.patch.object(hcw, "press_enter", return_value=False),
        ):
            ok2, _ = hcw.deliver_text(
                "claude", "S-enter-rollback", sdir2, "", "tmux", "%1", 0.0, os.getpid(), "start",
                hcw.WARM_PROMPT, 2, handoff_meta="old-meta", my_gen=gen2,
            )

        self.assertFalse(ok2)
        self.assertEqual(hcw.read_int_file(sdir2 / "pings", -1), 1)
        self.assertFalse((sdir2 / "pending").exists())
        self.assertFalse((sdir2 / "sent_at").exists())
        self.assertFalse((sdir2 / "handoff_pending").exists())

    def test_failed_second_enter_on_slash_command_rolls_back(self):
        sdir, gen = self._arm_sdir("S-second-enter", pings=1)
        screen = "\n".join(["─" * 40, "❯ /compact", "─" * 40])
        with (
            mock.patch.object(hcw, "type_text", return_value=True),
            mock.patch.object(hcw, "session_idle", return_value=True),
            mock.patch.object(hcw, "read_screen", return_value=screen),
            mock.patch.object(hcw, "press_enter", side_effect=[True, False]) as m_enter,
        ):
            ok, _ = hcw.deliver_text(
                "claude", "S-second-enter", sdir, "", "tmux", "%1", 0.0, os.getpid(), "start",
                "/compact", 2, my_gen=gen,
            )
        self.assertFalse(ok)
        self.assertEqual(m_enter.call_count, 2)
        self.assertEqual(hcw.read_int_file(sdir / "pings", -1), 1)
        self.assertFalse((sdir / "pending").exists())

    def test_session_end_during_in_flight_send_does_not_recreate_sdir(self):
        for status in ("cancelled", "ok"):
            sdir, gen = self._arm_sdir(f"S-end-{status}", pings=0)

            def fake_hc_submit(_harness, _sid, _pane, _text, _sdir=sdir, _status=status):
                hcw.on_session_end("claude", _sdir, {})
                self.assertFalse(_sdir.exists())
                return _status

            with mock.patch.object(hcw, "hc_submit", side_effect=fake_hc_submit):
                ok, _ = hcw.deliver_text(
                    "claude", sdir.name, sdir, "", "hc", "pane-1", 0.0, os.getpid(), "start",
                    hcw.WARM_PROMPT, 1, my_gen=gen,
                )

            self.assertFalse(ok)
            self.kill_mock.assert_called_with(os.getpid(), signal.SIGTERM)
            self.assertFalse(sdir.exists())

    def test_hc_submit_held_exiting_zero_on_sigterm_is_not_reported_ok(self):
        fake_bin = self.td / "bin"
        fake_bin.mkdir()
        fake_hc = fake_bin / "hc"
        fake_hc.write_text(
            "#!/usr/bin/env python3\n"
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        fake_hc.chmod(0o755)
        os.environ["PATH"] = f"{fake_bin}:{os.environ.get('PATH', '')}"
        os.environ["HARNESS_CACHE_WARMER_HC_HOLD"] = "0.2"

        status = hcw.hc_submit("claude", "S-sigterm0", "pane-1", "ping")
        self.assertEqual(status, "held")

        # Also verify external SIGTERM to hc_submit while hc traps SIGTERM and exits 0.
        os.environ["HARNESS_CACHE_WARMER_HC_HOLD"] = "10"
        real_kill = self.kill_patcher.temp_original
        sent = False
        orig_sleep = hcw.time.sleep

        def trigger_sigterm(secs):
            nonlocal sent
            if not sent:
                sent = True
                real_kill(os.getpid(), signal.SIGTERM)
            orig_sleep(secs)

        with mock.patch.object(hcw.time, "sleep", side_effect=trigger_sigterm):
            status2 = hcw.hc_submit("claude", "S-sigterm0-ext", "pane-1", "ping")
        self.assertEqual(status2, "cancelled")

    def test_kill_timers_still_signals_workers_if_gen_write_fails(self):
        sdir, _ = self._arm_sdir("S-gen-fail", pings=0)
        with mock.patch.object(hcw, "bump_gen", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                hcw.kill_timers(sdir)
        self.assertFalse((sdir / f"timer.{os.getpid()}").exists())
        self.kill_mock.assert_called_with(os.getpid(), signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()

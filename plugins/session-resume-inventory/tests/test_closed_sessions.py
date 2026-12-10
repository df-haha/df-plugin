"""Saving a snapshot also picks up sessions that were opened and closed since the previous snapshot."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))
import inventory as inv  # noqa: E402
import restore as rs  # noqa: E402

CUTOFF = datetime(2026, 12, 1, 9, 0, tzinfo=timezone(timedelta(hours=8)))
AFTER = "2026-12-01T03:00:00.000Z"   # 11:00 +08:00, after the cutoff
BEFORE = "2026-11-30T03:00:00.000Z"  # a day before the cutoff


def user(text, ts, **kw):
    return {"type": "user", "timestamp": ts, "cwd": "/repo/book-club", "entrypoint": "cli",
            "promptSource": "typed", "turnOrigin": "human", "origin": {"kind": "human"},
            "isSidechain": False, "message": {"role": "user", "content": text}, **kw}


def tool_result(ts):
    return {"type": "user", "timestamp": ts, "cwd": "/repo/book-club", "entrypoint": "cli", "isSidechain": False,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}}


class ClosedSinceSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.projects = Path(self.tmp.name) / "projects"

    def tearDown(self):
        self.tmp.cleanup()

    def transcript(self, sid: str, records: list[dict], mtime: datetime, slug: str = "-repo-book-club") -> Path:
        path = self.projects / slug / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in records) + "\n",
                        encoding="utf-8")
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))
        return path

    def closed(self, live=frozenset(), prior=None):
        return inv.closed_since_snapshot(CUTOFF, set(live), prior or {}, self.projects)

    def test_a_unclosed_session_with_user_prompt_after_snapshot_is_saved(self):
        self.transcript("book-club-sid", [
            user("幫我整理讀書會的書單", AFTER),
            {"type": "custom-title", "customTitle": "book-club-list", "sessionId": "book-club-sid"},
        ], CUTOFF + timedelta(hours=3))
        records = self.closed()
        self.assertEqual([r["sid"] for r in records], ["book-club-sid"])
        r = records[0]
        self.assertEqual(r["runtime"], "claude")
        self.assertEqual(r["cwd"], "/repo/book-club")
        self.assertEqual(r["name"], "book-club-list")
        self.assertTrue(r["resumable"])
        self.assertEqual(r["status"], "closed")
        self.assertEqual(r["recovered_from"], "transcript")
        self.assertIsNone(r["in_orca"])  # unknown: the process and its environment are gone
        self.assertEqual(r["flags"], [])
        self.assertIn("讀書會", r["hint"])

    def test_b_session_closed_with_session_close_is_not_saved(self):
        self.transcript("closed-sid", [
            user("修 bug", AFTER),
            user("<command-message>session-close</command-message>\n<command-name>/session-close</command-name>",
                 AFTER),
        ], CUTOFF + timedelta(hours=3))
        self.assertEqual(self.closed(), [])

    def test_c_old_session_untouched_since_snapshot_is_not_saved(self):
        self.transcript("old-sid", [user("很久以前的工作", BEFORE)], CUTOFF - timedelta(days=1))
        self.assertEqual(self.closed(), [])

    def test_only_tool_results_or_injected_text_after_snapshot_do_not_count(self):
        # Touched after the cutoff, but the last real prompt is older: background noise, not user work.
        self.transcript("noise-sid", [
            user("舊的請求", BEFORE),
            tool_result(AFTER),
            # Real transcripts tag these by origin (see the field survey in review round 1).
            user("<task-notification>背景工作完成</task-notification>", AFTER, turnOrigin="task_notification",
                 promptSource="system", origin=None),
            user("Another Claude session sent a message: hi", AFTER, turnOrigin="peer", promptSource=None,
                 origin=None),
            user("子代理的訊息", AFTER, isSidechain=True),
            user("hook 注入", AFTER, isMeta=True),
        ], CUTOFF + timedelta(hours=3))
        self.assertEqual(self.closed(), [])

    def test_live_sessions_are_left_to_the_live_collector(self):
        self.transcript("live-sid", [user("還在跑", AFTER)], CUTOFF + timedelta(hours=3))
        self.assertEqual(self.closed(live={"live-sid"}), [])

    def test_headless_print_sessions_are_not_saved(self):
        self.transcript("headless-sid", [user("夜間排程的提示", AFTER, entrypoint="sdk-cli", promptSource="sdk",
                                              turnOrigin="sdk", origin=None)],
                        CUTOFF + timedelta(hours=3))
        self.assertEqual(self.closed(), [])

    def test_orca_bot_sessions_are_not_saved(self):
        # Orca bots run scheduled prompts in their own workspace; nobody reopens those by hand.
        self.transcript("bot-sid", [user("Look around: find what is waiting on you", AFTER, entrypoint="orca",
                                         promptSource="sdk", turnOrigin="sdk", origin=None,
                                         cwd=str(inv.ORCA_BOTS_DIR / "bot-2"))],
                        CUTOFF + timedelta(hours=3))
        self.assertEqual(self.closed(), [])

    def test_prompt_typed_in_orca_chat_view_counts(self):
        # Orca's chat view sends what the user types through the SDK path, so it is marked sdk, not human.
        self.transcript("orca-chat-sid", [user("這台預設改df-haha", AFTER, entrypoint="orca", promptSource="sdk",
                                               turnOrigin="sdk", origin=None)],
                        CUTOFF + timedelta(hours=3))
        self.assertEqual([r["sid"] for r in self.closed()], ["orca-chat-sid"])

    def test_peer_and_background_turns_do_not_count(self):
        self.transcript("peer-sid", [
            user("舊的請求", BEFORE),
            user("另一個 session 傳來的訊息", AFTER, turnOrigin="peer", origin=None, promptSource=None),
            user("背景工作通知", AFTER, turnOrigin="task_notification", origin=None, promptSource=None),
        ], CUTOFF + timedelta(hours=3))
        self.assertEqual(self.closed(), [])

    def test_compaction_summary_and_interrupt_marker_do_not_count(self):
        self.transcript("compact-sid", [
            user("舊的請求", BEFORE),
            user("This session is being continued from a previous conversation...", AFTER,
                 isCompactSummary=True, promptSource=None, origin=None),
            {"type": "user", "timestamp": AFTER, "cwd": "/repo/book-club", "entrypoint": "cli",
             "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]}},
        ], CUTOFF + timedelta(hours=3))
        self.assertEqual(self.closed(), [])

    def test_prompt_typed_into_an_orca_launched_session_counts(self):
        self.transcript("orca-agent-sid", [
            user("Orca 派工的開場提示", BEFORE, entrypoint="orca", promptSource="sdk", turnOrigin="sdk", origin=None),
            user("改成用 B 方案", AFTER, entrypoint="orca"),
        ], CUTOFF + timedelta(hours=3))
        self.assertEqual([r["hint"] for r in self.closed()], ["改成用 B 方案"])

    def test_subagent_transcripts_are_not_sessions(self):
        sub = self.projects / "-repo-book-club" / "parent-sid" / "subagents" / "agent-x.jsonl"
        sub.parent.mkdir(parents=True, exist_ok=True)
        sub.write_text(json.dumps(user("子代理", AFTER), ensure_ascii=False, separators=(",", ":")) + "\n",
                       encoding="utf-8")
        self.assertEqual(self.closed(), [])

    def test_inventory_only_session_is_not_saved(self):
        self.transcript("inv-sid", [user("存session", AFTER),
                                    {"type": "assistant", "isSidechain": False, "message": {"content": [
                                        {"type": "tool_use", "name": "Skill",
                                         "input": {"skill": "session-resume-inventory"}}]}}],
                        CUTOFF + timedelta(hours=3))
        self.assertEqual(self.closed(), [])

    def test_prior_snapshot_record_supplies_launch_flags_and_orca(self):
        self.transcript("known-sid", [user("繼續做", AFTER)], CUTOFF + timedelta(hours=3))
        prior = {"known-sid": {"runtime": "claude", "sid": "known-sid", "name": "df-plugin-3a", "cwd": "/repo/x",
                               "flags": ["--dangerously-skip-permissions"], "dropped": [], "in_orca": True}}
        [r] = self.closed(prior=prior)
        self.assertEqual(r["flags"], ["--dangerously-skip-permissions"])
        self.assertIs(r["in_orca"], True)
        self.assertEqual(r["name"], "df-plugin-3a")
        self.assertEqual(r["cwd"], "/repo/book-club")  # the transcript is the authority on where it resumes


class PreviousSnapshotTests(unittest.TestCase):
    def test_no_snapshot_yet_means_no_backfill(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(inv.previous_snapshot(Path(d) / "missing"))
            self.assertIsNone(inv.previous_snapshot(Path(d)))

    def test_latest_snapshot_time_and_full_backup_records(self):
        with tempfile.TemporaryDirectory() as d:
            snaps = Path(d)
            (snaps / "full").mkdir()
            (snaps / "20261130-090000.json").write_text(json.dumps(
                {"saved_at": "2026-11-30T09:00:00+08:00", "sessions": [{"sid": "old"}]}), encoding="utf-8")
            # Filtered snapshot keeps only ticked sessions; the full/ copy still knows the unticked one.
            (snaps / "20261201-090000.json").write_text(json.dumps(
                {"saved_at": "2026-12-01T09:00:00+08:00", "sessions": [{"sid": "a"}],
                 "picked_from": "20261201-090000.json"}), encoding="utf-8")
            (snaps / "full" / "20261201-090000.json").write_text(json.dumps(
                {"saved_at": "2026-12-01T09:00:00+08:00", "sessions": [{"sid": "a"}, {"sid": "b"}]}),
                encoding="utf-8")
            cutoff, prior = inv.previous_snapshot(snaps)
            self.assertEqual(cutoff, CUTOFF)
            self.assertEqual(sorted(prior), ["a", "b"])


class RestoreUnknownOrcaTests(unittest.TestCase):
    def snap(self, **kw):
        base = {"runtime": "claude", "sid": "s1", "name": "n", "cwd": "/repo", "status": "closed",
                "flags": [], "dropped": [], "in_orca": None, "resumable": True, "hint": "",
                "recovered_from": "transcript"}
        base.update(kw)
        return base

    def test_unknown_orca_opens_in_registered_worktree_else_terminal(self):
        plan = rs.build_plan([self.snap(sid="reg"), self.snap(sid="unreg", cwd="/elsewhere")],
                             live_sids=set(), worktrees={"/repo": "id:wt1"})
        self.assertEqual([(s["sid"], s["selector"]) for s in plan["orca"]], [("reg", "id:wt1")])
        self.assertEqual([s["sid"] for s in plan["terminal"]], ["unreg"])
        self.assertEqual(plan["unregistered"], [])

    def test_known_non_orca_session_still_goes_to_terminal(self):
        plan = rs.build_plan([self.snap(in_orca=False)], live_sids=set(), worktrees={"/repo": "id:wt1"})
        self.assertEqual([s["sid"] for s in plan["terminal"]], ["s1"])

    def test_describe_marks_recovered_sessions(self):
        self.assertIn("已關、由對話紀錄補收", rs.describe(self.snap()))


if __name__ == "__main__":
    unittest.main()

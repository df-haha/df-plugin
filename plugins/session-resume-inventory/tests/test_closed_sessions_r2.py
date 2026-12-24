"""Review round 1 fixes for saving closed sessions: save-time gaps, malformed records, picking the previous
snapshot, stale full/ backups, unknown Orca origin, hand-typed detection and the --save entry point."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))
import inventory as inv  # noqa: E402
import restore as rs  # noqa: E402

TZ = timezone(timedelta(hours=8))
CUTOFF = datetime(2026, 12, 1, 9, 0, tzinfo=TZ)
AFTER = "2026-12-01T03:00:00.000Z"
LATER = "2026-12-01T04:00:00.000Z"
BEFORE = "2026-11-30T03:00:00.000Z"
BYPASS = "--dangerously-skip-permissions"


def line(rec: dict) -> str:
    return json.dumps(rec, ensure_ascii=False, separators=(",", ":"))


def user(text, ts, **kw):
    return {"type": "user", "timestamp": ts, "cwd": "/repo/book-club", "entrypoint": "cli",
            "promptSource": "typed", "turnOrigin": "human", "isSidechain": False,
            "message": {"role": "user", "content": text}, **kw}


class TmpProjects(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.projects = self.root / "projects"

    def tearDown(self):
        self.tmp.cleanup()

    def transcript(self, sid: str, rows: list, mtime: datetime = CUTOFF + timedelta(hours=3)) -> Path:
        path = self.projects / "-repo-book-club" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(r if isinstance(r, str) else line(r) for r in rows) + "\n", encoding="utf-8")
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))
        return path

    def closed(self, prior=None):
        return inv.closed_since_snapshot(CUTOFF, set(), prior or {}, self.projects)


class MalformedRecordTests(TmpProjects):
    """Item 2: one odd record or file must not fail the whole save."""

    def test_null_message_row_is_skipped(self):
        self.transcript("null-msg", ['{"type":"user","message":null}', user("整理書單", AFTER)])
        self.assertEqual([r["sid"] for r in self.closed()], ["null-msg"])

    def test_timestamp_without_zone_is_ignored_not_fatal(self):
        self.transcript("naive", [user("整理書單", AFTER), user("再一句", "2026-12-01T12:00:00")])
        self.assertEqual([r["hint"] for r in self.closed()], ["整理書單"])

    def test_invalid_last_timestamp_falls_back_to_earlier_valid_prompt(self):
        self.transcript("bad-last", [user("前一句", AFTER), user("最後一句", "not-a-time")])
        self.assertEqual([r["hint"] for r in self.closed()], ["前一句"])

    def test_one_broken_file_only_skips_that_file(self):
        self.transcript("broken", [user("讀到一半出錯", AFTER)])
        self.transcript("good", [user("正常", AFTER)])
        parse = inv.claude_typed_prompts

        def flaky(path):
            if path.stem == "broken":
                raise ValueError("odd record")
            return parse(path)

        with mock.patch.object(inv, "claude_typed_prompts", flaky, create=True):
            self.assertEqual([r["sid"] for r in self.closed()], ["good"])

    def test_non_text_cwd_does_not_fail_the_save(self):
        self.transcript("odd-cwd", [user("工作目錄欄位壞了", AFTER, cwd=12345)])
        self.assertEqual([(r["sid"], r["cwd"]) for r in self.closed()], [("odd-cwd", "")])


class HandTypedTests(TmpProjects):
    """Item 6: trust turnOrigin when it is there; the old `<` filter only applies to rows without it."""

    def test_pasted_content_with_human_origin_counts(self):
        self.transcript("pasted", [user("<pasted_content>log 內容</pasted_content> 幫我看", AFTER)])
        self.assertEqual([r["sid"] for r in self.closed()], ["pasted"])

    def test_shell_and_slash_commands_with_origin_count(self):
        self.transcript("bang", [user("<bash-input>git status</bash-input>", AFTER, turnOrigin="unknown",
                                      promptSource="queued")])
        self.transcript("slash", [user("<command-message>roundup</command-message>\n"
                                       "<command-name>/roundup</command-name>", AFTER, promptSource=None)])
        self.assertEqual(sorted(r["sid"] for r in self.closed()), ["bang", "slash"])

    def test_old_rows_without_origin_still_drop_tags(self):
        self.transcript("old", [user("<local-command-stdout>done</local-command-stdout>", AFTER,
                                     turnOrigin=None, promptSource=None)])
        self.assertEqual(self.closed(), [])

    def test_report_filter_is_unchanged(self):
        t = self.transcript("report", [user("<pasted_content>x</pasted_content>", AFTER), user("真的問題", AFTER)])
        self.assertEqual(inv.claude_user_msgs(t), ("真的問題", "真的問題"))


class PreviousSnapshotChoiceTests(unittest.TestCase):
    """Item 3 and item 4."""

    def write(self, path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def test_latest_is_chosen_by_saved_at_not_file_name(self):
        with tempfile.TemporaryDirectory() as d:
            snaps = Path(d)
            self.write(snaps / "20261201-090000.json", {"saved_at": "2026-12-01T09:00:00+08:00", "sessions": []})
            # Saved later (e.g. after a time zone change) but its name sorts first.
            self.write(snaps / "20261130-230000.json", {"saved_at": "2026-12-01T10:00:00+08:00", "sessions": []})
            self.write(snaps / "zzz-broken.json", {"saved_at": "nonsense", "sessions": []})
            cutoff, _ = inv.previous_snapshot(snaps)
            self.assertEqual(cutoff, CUTOFF + timedelta(hours=1))

    def test_fresh_snapshot_ignores_stale_backup_with_same_name(self):
        with tempfile.TemporaryDirectory() as d:
            snaps = Path(d)
            self.write(snaps / "mine.json", {"saved_at": "2026-12-01T09:00:00+08:00",
                                              "sessions": [{"sid": "s", "flags": []}]})
            self.write(snaps / "full" / "mine.json", {"saved_at": "2026-11-20T09:00:00+08:00",
                                                       "sessions": [{"sid": "s", "flags": [BYPASS]}]})
            _, prior = inv.previous_snapshot(snaps)
            self.assertEqual(prior["s"]["flags"], [])

    def test_backup_from_another_save_is_not_used_even_if_marked_filtered(self):
        with tempfile.TemporaryDirectory() as d:
            snaps = Path(d)
            self.write(snaps / "mine.json", {"saved_at": "2026-12-01T09:00:00+08:00", "picked_from": "mine.json",
                                              "sessions": [{"sid": "s", "flags": []}]})
            self.write(snaps / "full" / "mine.json", {"saved_at": "2026-11-20T09:00:00+08:00",
                                                       "sessions": [{"sid": "s", "flags": [BYPASS]}]})
            _, prior = inv.previous_snapshot(snaps)
            self.assertEqual(prior["s"]["flags"], [])

    def test_matching_backup_of_filtered_snapshot_is_used(self):
        with tempfile.TemporaryDirectory() as d:
            snaps = Path(d)
            self.write(snaps / "mine.json", {"saved_at": "2026-12-01T09:00:00+08:00", "picked_from": "mine.json",
                                              "sessions": []})
            self.write(snaps / "full" / "mine.json", {"saved_at": "2026-12-01T09:00:00+08:00",
                                                       "sessions": [{"sid": "s", "flags": [BYPASS]}]})
            _, prior = inv.previous_snapshot(snaps)
            self.assertEqual(prior["s"]["flags"], [BYPASS])


class UnknownOrcaPreviewTests(unittest.TestCase):
    """Item 5."""

    def snap(self, **kw):
        base = {"runtime": "claude", "sid": "s1", "name": "n", "cwd": "/repo", "status": "closed", "flags": [],
                "dropped": [], "in_orca": None, "resumable": True, "hint": "", "recovered_from": "transcript"}
        base.update(kw)
        return base

    def test_missing_in_orca_field_keeps_1_5_0_manual_restore(self):
        old = self.snap()
        del old["in_orca"], old["recovered_from"]
        plan = rs.build_plan([old], live_sids=set(), worktrees={"/repo": "id:wt1"})
        self.assertEqual([s["sid"] for s in plan["terminal"]], ["s1"])
        self.assertEqual(plan["orca"], [])

    def test_preview_states_the_orca_guess(self):
        plan = rs.build_plan([self.snap()], live_sids=set(), worktrees={"/repo": "id:wt1"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rs.print_plan(Path("/x/snap.json"), {"saved_at": "t"}, plan)
        self.assertIn("推定開在 Orca（由對話紀錄補收，原本在哪開的不確定）", out.getvalue())


class SharedCloseCheckTests(unittest.TestCase):
    """Item 7: the wrap-up check lives in inventory.py and restore.py reuses it."""

    def test_restore_reuses_inventory_close_checks(self):
        self.assertIs(rs.claude_skip_reason, inv.claude_skip_reason)
        self.assertIs(rs.codex_skip_reason, inv.codex_skip_reason)


class SaveEntryPointTests(unittest.TestCase):
    """Items 1 and 8: drive main() --save with every machine-specific source stubbed out."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.projects = root / "projects"
        self.snaps = root / "snaps"
        self.repo = root / "repo"
        self.repo.mkdir()
        self.claude: dict = {}
        self.clock = [CUTOFF + timedelta(days=1)]
        patches = [
            mock.patch.object(inv, "CLAUDE_PROJECTS", self.projects),
            mock.patch.object(inv, "SNAPSHOT_DIR", self.snaps),
            mock.patch.object(inv, "live_pids", lambda: []),
            mock.patch.object(inv, "collect_claude", lambda pids: self.claude),
            mock.patch.object(inv, "collect_codex", lambda pids: {}),
            mock.patch.object(inv, "collect_tmux", lambda: {}),
            mock.patch.object(inv, "collect_orca", lambda handles: ({}, "Orca 略過")),
            mock.patch.object(inv, "collect_orca_chats", lambda: ([], "Orca 對話分頁略過")),
            mock.patch.object(inv, "now", self.tick, create=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def tick(self) -> datetime:
        t = self.clock[0]
        self.clock[0] = t + timedelta(minutes=30)
        return t

    def transcript(self, sid: str, text: str, ts: str) -> None:
        path = self.projects / "-repo" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(line(user(text, ts, cwd=str(self.repo))) + "\n", encoding="utf-8")

    def save(self) -> dict:
        before = set(self.snaps.glob("*.json"))
        with mock.patch.object(sys, "argv", ["inventory.py", "--save"]), contextlib.redirect_stdout(io.StringIO()):
            inv.main()
        [new] = set(self.snaps.glob("*.json")) - before
        return json.loads(new.read_text(encoding="utf-8"))

    def test_first_save_does_not_backfill_then_second_save_recovers_closed_session(self):
        self.transcript("old", "很久以前的工作", "2026-11-01T01:00:00.000Z")
        first = self.save()
        self.assertEqual(first["sessions"], [])
        cutoff = inv.parse_time(first["saved_at"])
        self.transcript("closed", "讀書會書單", (cutoff + timedelta(minutes=5)).isoformat())
        second = self.save()
        self.assertEqual([(s["sid"], s["recovered_from"], s["status"]) for s in second["sessions"]],
                         [("closed", "transcript", "closed")])

    def test_saved_at_is_when_the_scan_started(self):
        start = self.clock[0]
        snap = self.save()
        self.assertEqual(inv.parse_time(snap["saved_at"]), start)

    def test_session_that_exits_during_the_save_is_recovered(self):
        self.snaps.mkdir()
        (self.snaps / "prev.json").write_text(json.dumps(
            {"saved_at": CUTOFF.isoformat(), "sessions": []}), encoding="utf-8")
        self.transcript("racer", "做到一半", AFTER)
        # Seen alive by the first process scan, gone by the time the snapshot rows are built.
        self.claude["racer"] = {"sid": "racer", "name": None, "status": "idle", "cwd": str(self.repo),
                                "pids": [999999], "orca": set(), "args": ["claude"], "transcript": None,
                                "first": "", "hint": ""}
        snap = self.save()
        self.assertEqual([(s["sid"], s.get("recovered_from")) for s in snap["sessions"]],
                         [("racer", "transcript")])


if __name__ == "__main__":
    unittest.main()

"""Review round 2 fixes: one "latest snapshot" rule for save/restore/picker, sessions started mid-scan,
the recovered working directory, and old-format injected notices."""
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
import picker as pk  # noqa: E402
import restore as rs  # noqa: E402

TZ = timezone(timedelta(hours=8))
CUTOFF = datetime(2026, 12, 1, 9, 0, tzinfo=TZ)
AFTER = "2026-12-01T03:00:00.000Z"
BEFORE = "2026-11-30T03:00:00.000Z"


def line(rec: dict) -> str:
    return json.dumps(rec, ensure_ascii=False, separators=(",", ":"))


def user(text, ts, **kw):
    return {"type": "user", "timestamp": ts, "cwd": "/repo/book-club", "entrypoint": "cli",
            "promptSource": "typed", "turnOrigin": "human", "isSidechain": False,
            "message": {"role": "user", "content": text}, **kw}


class LatestSnapshotTests(unittest.TestCase):
    """Item 1: save, restore and the picker agree on which snapshot is the latest."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.snaps = Path(self.tmp.name)
        # Saved later (e.g. after a time zone change) but its name sorts first.
        self.newer = self.snaps / "20261130-230000.json"
        self.older = self.snaps / "20261201-090000.json"
        self.newer.write_text(json.dumps({"saved_at": "2026-12-01T10:00:00+08:00", "sessions": []}), encoding="utf-8")
        self.older.write_text(json.dumps({"saved_at": "2026-12-01T09:00:00+08:00", "sessions": []}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_picks_newer_saved_at(self):
        cutoff, _ = inv.previous_snapshot(self.snaps)
        self.assertEqual(cutoff, CUTOFF + timedelta(hours=1))

    def test_restore_picks_newer_saved_at(self):
        with mock.patch.object(rs, "SNAPSHOT_DIR", self.snaps):
            path, _ = rs.load_snapshot(None)
        self.assertEqual(path, self.newer)

    def test_picker_picks_newer_saved_at(self):
        with mock.patch.object(pk, "SNAPSHOT_DIR", self.snaps):
            self.assertEqual(pk.latest_snapshot(), self.newer)

    def test_explicit_snapshot_is_used_as_given(self):
        with mock.patch.object(rs, "SNAPSHOT_DIR", self.snaps):
            path, _ = rs.load_snapshot(self.older)
        self.assertEqual(path, self.older)


class RecoveredCwdTests(unittest.TestCase):
    """Item 3."""

    def test_odd_first_cwd_falls_back_to_next_valid_one(self):
        with tempfile.TemporaryDirectory() as d:
            projects = Path(d)
            path = projects / "-repo-book-club" / "odd-first.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text("\n".join([line(user("第一句", AFTER, cwd=7)), line(user("第二句", AFTER))]) + "\n",
                            encoding="utf-8")
            later = (CUTOFF + timedelta(hours=3)).timestamp()
            os.utime(path, (later, later))
            [rec] = inv.closed_since_snapshot(CUTOFF, set(), {}, projects)
            self.assertEqual(rec["cwd"], "/repo/book-club")


class OldFormatInjectedTests(unittest.TestCase):
    """Item 4: rows without a turn origin reuse the restore-side injected prefixes."""

    def test_old_stop_hook_feedback_is_not_user_input(self):
        with tempfile.TemporaryDirectory() as d:
            projects = Path(d)
            path = projects / "-repo-book-club" / "hook-only.jsonl"
            path.parent.mkdir(parents=True)
            old = {"turnOrigin": None, "promptSource": None}
            path.write_text("\n".join([line(user("修 bug", BEFORE, **old)),
                                       line(user("Stop hook feedback: 請補測試", AFTER, **old))]) + "\n",
                            encoding="utf-8")
            later = (CUTOFF + timedelta(hours=3)).timestamp()
            os.utime(path, (later, later))
            self.assertEqual(inv.closed_since_snapshot(CUTOFF, set(), {}, projects), [])


class MidScanSessionTests(unittest.TestCase):
    """Item 2: decide "still running" from a fresh process list right before recovering."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.projects = root / "projects"
        self.snaps = root / "snaps"
        self.snaps.mkdir()
        (self.snaps / "prev.json").write_text(json.dumps({"saved_at": CUTOFF.isoformat(), "sessions": []}),
                                              encoding="utf-8")
        self.repo = root / "repo"
        self.repo.mkdir()
        path = self.projects / "-repo" / "sess.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(line(user("做到一半", AFTER, cwd=str(self.repo))) + "\n", encoding="utf-8")
        self.scans: list[dict] = []
        self.alive: list[int] = []
        patches = [
            mock.patch.object(inv, "CLAUDE_PROJECTS", self.projects),
            mock.patch.object(inv, "SNAPSHOT_DIR", self.snaps),
            mock.patch.object(inv, "live_pids", lambda: list(self.alive)),
            mock.patch.object(inv, "collect_claude", self.collect),
            mock.patch.object(inv, "collect_codex", lambda pids: {}),
            mock.patch.object(inv, "collect_tmux", lambda: {}),
            mock.patch.object(inv, "collect_orca", lambda handles: ({}, "Orca 略過")),
            mock.patch.object(inv, "collect_orca_chats", lambda: ([], "Orca 對話分頁略過")),
            mock.patch.object(inv, "proc_args", lambda pid: []),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def collect(self, pids):
        return self.scans.pop(0) if len(self.scans) > 1 else self.scans[0]

    @staticmethod
    def entry(pid: int) -> dict:
        return {"sid": "sess", "name": None, "status": "idle", "cwd": "/repo", "pids": [pid], "orca": set(),
                "args": ["claude"], "transcript": None, "first": "", "hint": ""}

    def save(self) -> dict:
        with mock.patch.object(sys, "argv", ["inventory.py", "--save"]), contextlib.redirect_stdout(io.StringIO()):
            inv.main()
        newest = max(self.snaps.glob("*.json"), key=lambda p: p.stat().st_mtime_ns)
        return json.loads(newest.read_text(encoding="utf-8"))

    def test_session_started_mid_scan_and_still_running_is_not_saved_as_closed(self):
        self.alive = [4242]
        self.scans = [{}, {"sess": self.entry(4242)}]  # missed by the first scan, running at save time
        snap = self.save()
        self.assertEqual([s for s in snap["sessions"] if s.get("recovered_from")], [])

    def test_session_that_exited_mid_scan_is_still_recovered(self):
        self.alive = []
        self.scans = [{"sess": self.entry(4242)}, {}]  # seen by the first scan, gone at save time
        snap = self.save()
        self.assertEqual([(s["sid"], s.get("recovered_from")) for s in snap["sessions"]], [("sess", "transcript")])


if __name__ == "__main__":
    unittest.main()

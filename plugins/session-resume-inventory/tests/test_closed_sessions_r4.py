"""Round 4: open Orca Agent chat tabs count as open sessions (gap 1), sessions not reopened yet are carried
from one snapshot to the next (gap 2), and background or injected turns are never the user's typing (gap 3)."""
import contextlib
import io
import json
import os
import sqlite3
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


def user(text: str, ts: str, **kw) -> dict:
    return {"type": "user", "timestamp": ts, "cwd": "/repo/book-club", "entrypoint": "cli",
            "promptSource": "typed", "turnOrigin": "human", "isSidechain": False,
            "message": {"role": "user", "content": text}, **kw}


def write_transcript(projects: Path, sid: str, records: list[dict], slug: str = "-repo") -> Path:
    path = projects / slug / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(line(r) for r in records) + "\n", encoding="utf-8")
    return path


# ---- Gap 3 ----

class BackgroundTurnTests(unittest.TestCase):
    """Real transcripts record the origin as `turnOrigin`, `origin.kind`, or both, with `_` in one and `-` in
    the other. Counts from ~/.claude/projects on 2026-12-11: 1,360 rows had only origin.kind
    task-notification, 208 turnOrigin system (ctx-handoff), 202 only origin.kind plugin (its /clear),
    21 turnOrigin scheduled (/loop), 7 'Orca restarted. Resume…' rows with turnOrigin sdk."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.projects = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def recovered(self, *rows: dict) -> list[str]:
        write_transcript(self.projects, "s", [user("舊的請求", BEFORE), *rows])
        return [r["sid"] for r in inv.closed_since_snapshot(CUTOFF, set(), {}, self.projects)]

    def test_task_notification_recorded_only_as_origin_kind_is_not_typed(self):
        row = user("<task-notification> <task-id>b1</task-id>", AFTER, origin={"kind": "task-notification"},
                   promptSource="system")
        del row["turnOrigin"]
        self.assertEqual(self.recovered(row), [])

    def test_plugin_system_scheduled_and_auto_continuation_are_not_typed(self):
        rows = [
            user("The ctx-handoff plugin sent a message: …", AFTER, turnOrigin="system",
                 origin={"kind": "plugin", "name": "ctx-handoff"}),
            {**user("<command-name>/clear</command-name>", AFTER, origin={"kind": "plugin"}), "turnOrigin": None},
            user("<command-message>loop</command-message>", AFTER, turnOrigin="scheduled", entrypoint="cli"),
            user("Goal set: …", AFTER, turnOrigin="auto_continuation", origin={"kind": "auto-continuation"}),
        ]
        self.assertEqual(self.recovered(*rows), [])

    def test_orca_restart_nudge_is_not_typed(self):
        row = user("Orca restarted. Resume the original unfinished user task with existing commitments", AFTER,
                   turnOrigin="sdk", entrypoint="orca", promptSource="sdk")
        self.assertEqual(self.recovered(row), [])

    def test_hand_typed_rows_still_count(self):
        self.assertEqual(self.recovered(user("幫我整理書單", AFTER, origin={"kind": "human"})), ["s"])
        self.assertEqual(self.recovered(user("這台預設改 df-haha", AFTER, turnOrigin="sdk", entrypoint="orca")),
                         ["s"])


# ---- Gap 1 ----

def make_orca_db(path: Path, records: dict[str, dict]) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT NOT NULL)")
    con.executemany("INSERT INTO agent_session_records VALUES (?, ?)",
                    [(k, json.dumps(v)) for k, v in records.items()])
    con.commit()
    con.close()


def handle_record(provider: str, native: str) -> dict:
    key = "sessionId" if provider == "claude" else "threadId"
    return {"provider": provider, "providerHandleChain": [
        {"handle": {"provider": provider, key: "older-id"}},
        {"handle": {"provider": provider, key: native}}]}


def agent(orca_id: str, kind: str = "chat", state: str = "done", worktree: str = "wt::/repo/book-club",
          title: str = "讀書會") -> dict:
    return {"orcaSessionId": orca_id, "kind": kind, "agent": "claude", "state": state, "worktreeId": worktree,
            "title": title}


class OrcaChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.projects = root / "projects"
        self.db = root / "agent-session-domain.db"
        self.bots = root / "bots"
        self.agents: list[dict] = []
        write_transcript(self.projects, "claude-book", [user("讀書會導讀第 1 章", BEFORE)])
        write_transcript(self.projects, "claude-bot", [user("巡一輪", BEFORE, cwd=str(self.bots / "bot-2"))])
        make_orca_db(self.db, {"o-book": handle_record("claude", "claude-book"),
                               "o-bot": handle_record("claude", "claude-bot"),
                               "o-codex": handle_record("codex", "thread-1"),
                               "o-term": handle_record("claude", "claude-term")})
        patches = [
            mock.patch.object(inv, "CLAUDE_PROJECTS", self.projects),
            mock.patch.object(inv, "ORCA_AGENT_DB", self.db),
            mock.patch.object(inv, "ORCA_BOTS_DIR", self.bots),
            mock.patch.object(inv, "IS_WINDOWS", False),
            mock.patch.object(inv, "orca_exe", lambda for_open=False: "/fake/orca-ide"),
            mock.patch.object(inv, "run_full", self.fake_cli),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def fake_cli(self, cmd, timeout=20):
        self.assertEqual(cmd[1:], ["agent", "list", "--json"])
        return json.dumps({"ok": True, "result": {"agents": self.agents, "truncated": False}}), ""

    def test_open_claude_chat_is_listed_and_bots_codex_terminals_are_not(self):
        self.agents = [agent("o-book"), agent("o-bot", worktree="folder:x"), agent("o-codex"),
                       agent("o-term", kind="terminal"), agent("o-unknown")]
        chats, note = inv.collect_orca_chats()
        self.assertEqual([(c["sid"], c["cwd"], c["orca_id"]) for c in chats],
                         [("claude-book", "/repo/book-club", "o-book")])
        self.assertIn("讀書會導讀", chats[0]["hint"])
        self.assertTrue(note.startswith("Orca Agent 對話分頁 1 個"), note)
        self.assertIn("bot 1 個", note)

    def test_store_is_read_without_writing(self):
        self.agents = [agent("o-book")]
        before = (self.db.read_bytes(), self.db.stat().st_mtime_ns)
        inv.collect_orca_chats()
        self.assertEqual((self.db.read_bytes(), self.db.stat().st_mtime_ns), before)
        # Orca writes to this store while it runs, so it is only ever opened as a read-only URI.
        real = sqlite3.connect
        opened: list[tuple] = []
        with mock.patch.object(inv.sqlite3, "connect", lambda *a, **kw: opened.append((a, kw)) or real(*a, **kw)):
            inv.collect_orca_chats()
        self.assertEqual([(a[0].endswith("?mode=ro"), kw.get("uri")) for a, kw in opened], [(True, True)])

    def test_failures_fall_back_quietly_with_a_reason(self):
        self.agents = [agent("o-book")]
        cases = {
            "missing store": lambda: mock.patch.object(inv, "ORCA_AGENT_DB", self.db.with_name("none.db")),
            "not a database": lambda: mock.patch.object(inv, "ORCA_AGENT_DB", self.projects / "-repo" /
                                                        "claude-book.jsonl"),
            "cli garbage": lambda: mock.patch.object(inv, "run_full", lambda cmd, timeout=20: ("oops", "err")),
            "no orca": lambda: mock.patch.object(inv, "orca_exe", lambda for_open=False: None),
            "windows": lambda: mock.patch.object(inv, "IS_WINDOWS", True),
        }
        for name, patch in cases.items():
            with self.subTest(name), patch():
                chats, note = inv.collect_orca_chats()
                self.assertEqual(chats, [])
                self.assertTrue(note.startswith(inv.CHAT_MISSED), note)

    def test_locked_store_falls_back(self):
        self.agents = [agent("o-book")]
        holder = sqlite3.connect(self.db, timeout=0)
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        try:
            chats, note = inv.collect_orca_chats()
        finally:
            holder.rollback()
            holder.close()
        self.assertEqual(chats, [])
        self.assertTrue(note.startswith(inv.CHAT_MISSED), note)

    def test_restore_treats_open_chat_tabs_as_running(self):
        with mock.patch.object(rs, "live_pids", lambda: []), \
                mock.patch.object(rs, "collect_claude", lambda pids: {}), \
                mock.patch.object(rs, "collect_codex", lambda pids: {}), \
                mock.patch.object(rs, "open_chat_sids", lambda: {"claude-book"}):
            self.assertEqual(rs.live_session_ids(), {"claude-book"})


class SaveHarness(unittest.TestCase):
    """Drive main() --save with every machine-specific source stubbed out."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.projects = root / "projects"
        self.snaps = root / "snaps"
        self.repo = root / "repo"
        self.repo.mkdir()
        self.claude: dict = {}
        self.chats: list[dict] = []
        self.chat_note = "Orca Agent 對話分頁 0 個"
        self.clock = [CUTOFF]
        patches = [
            mock.patch.object(inv, "CLAUDE_PROJECTS", self.projects),
            mock.patch.object(inv, "SNAPSHOT_DIR", self.snaps),
            mock.patch.object(inv, "live_pids", lambda: []),
            mock.patch.object(inv, "collect_claude", lambda pids: self.claude),
            mock.patch.object(inv, "collect_codex", lambda pids: {}),
            mock.patch.object(inv, "collect_tmux", lambda: {}),
            mock.patch.object(inv, "collect_orca", lambda handles: ({}, "Orca 略過")),
            mock.patch.object(inv, "collect_orca_chats", lambda: (list(self.chats), self.chat_note)),
            mock.patch.object(inv, "now", self.tick),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def tick(self) -> datetime:
        t = self.clock[0]
        self.clock[0] = t + timedelta(hours=1)
        return t

    def transcript(self, sid: str, *rows: dict) -> Path:
        return write_transcript(self.projects, sid, list(rows))

    def save(self) -> tuple[dict, str]:
        before = set(self.snaps.glob("*.json"))
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["inventory.py", "--save"]), contextlib.redirect_stdout(out):
            inv.main()
        [new] = set(self.snaps.glob("*.json")) - before
        return json.loads(new.read_text(encoding="utf-8")), out.getvalue()

    def chat(self, sid: str, transcript: Path) -> dict:
        return {"sid": sid, "orca_id": f"o-{sid}", "cwd": str(self.repo), "state": "done", "name": "讀書會",
                "transcript": transcript, "first": "", "hint": "讀書會導讀"}

    def live(self, sid: str, transcript: Path, pid: int) -> dict:
        return {"sid": sid, "name": None, "status": "idle", "cwd": str(self.repo), "pids": [pid], "orca": set(),
                "args": ["claude"], "transcript": transcript, "first": "", "hint": ""}

    @staticmethod
    def rows(snap: dict) -> dict[str, dict]:
        return {s["sid"]: s for s in snap["sessions"]}


class ChatSaveTests(SaveHarness):
    def test_open_chat_tab_without_new_messages_is_saved(self):
        """The 11-25 df-plugin case: a chat tab open all along, quiet since the previous save."""
        t = self.transcript("df-plugin", user("1.a\n2.a", BEFORE, cwd=str(self.repo)))
        self.save()  # first save: no previous snapshot
        self.chats = [self.chat("df-plugin", t)]
        snap, _ = self.save()
        row = self.rows(snap)["df-plugin"]
        self.assertEqual((row["in_orca"], row["orca_chat"], row["status"], row["resumable"]),
                         (True, "o-df-plugin", "idle", True))
        self.assertNotIn("recovered_from", row)
        self.assertNotIn("carried_since", row)

    def test_chat_with_new_messages_is_saved_once_as_open(self):
        self.save()
        t = self.transcript("chat", user("新的問題", (CUTOFF + timedelta(minutes=10)).isoformat(), cwd=str(self.repo)))
        self.chats = [self.chat("chat", t)]
        snap, _ = self.save()
        self.assertEqual([(s["sid"], s.get("orca_chat")) for s in snap["sessions"]], [("chat", "o-chat")])

    def test_unreadable_chat_tabs_still_save_and_say_why(self):
        self.chat_note = f"{inv.CHAT_MISSED}找不到 Orca CLI（不在 Orca 環境）"
        snap, out = self.save()
        self.assertEqual(snap["sessions"], [])
        self.assertIn("⚠️ Agent 對話分頁這次沒查到，原因是找不到 Orca CLI", out)


class ChatTabAlsoRunningTests(SaveHarness):
    def test_chat_tab_caught_mid_turn_keeps_its_orca_mark(self):
        t = self.transcript("busy-chat", user("跑一下", BEFORE, cwd=str(self.repo)))
        live = {"sid": "busy-chat", "name": None, "status": "busy", "cwd": str(self.repo), "pids": [7],
                "orca": set(), "args": ["claude"], "transcript": t, "first": "", "hint": ""}
        self.claude = {"busy-chat": live}
        self.chats = [{**self.chat("busy-chat", t), "state": "working"}]
        with mock.patch.object(inv, "live_pids", lambda: [7]):
            snap, out = self.save()
        [row] = snap["sessions"]
        self.assertEqual((row["sid"], row["status"], row["in_orca"], row["orca_chat"]),
                         ("busy-chat", "busy", True, "o-busy-chat"))


class RestoreChatUnknownTests(unittest.TestCase):
    row = {"runtime": "claude", "sid": "chat-1", "name": "book", "cwd": "/repo", "status": "idle", "flags": [],
           "dropped": [], "in_orca": True, "resumable": True, "hint": "", "orca_chat": "o1"}

    def test_chat_session_is_listed_not_opened_when_chat_tabs_are_unknown(self):
        plan = rs.build_plan([self.row], live_sids=set(), worktrees={"/repo": "id:wt"}, chats_known=False)
        self.assertEqual((plan["orca"], [s["sid"] for s in plan["chat_unknown"]]), ([], ["chat-1"]))
        plan = rs.build_plan([self.row], live_sids=set(), worktrees={"/repo": "id:wt"})
        self.assertEqual([s["sid"] for s in plan["orca"]], ["chat-1"])

    def test_preview_says_why(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        snap = Path(tmp.name) / "s.json"
        snap.write_text(json.dumps({"saved_at": "2026-12-01T09:00:00+08:00", "sessions": [self.row]}),
                        encoding="utf-8")
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["restore.py", "--snapshot", str(snap)]), \
                mock.patch.object(rs, "orca_reachable", lambda: True), \
                mock.patch.object(rs, "orca_worktrees", lambda: {"/repo": "id:wt"}), \
                mock.patch.object(rs, "live_session_ids", lambda chat_sids=None: set()), \
                mock.patch.object(rs, "not_needed_sessions", lambda sessions: {}), \
                mock.patch.object(rs, "collect_orca_chats", lambda: ([], f"{inv.CHAT_MISSED}找不到 Orca CLI")), \
                contextlib.redirect_stdout(out):
            rs.main()
        self.assertIn("⚠️ Agent 對話分頁這次沒查到", out.getvalue())
        self.assertIn("要在 Orca 開回的 session：0 個", out.getvalue())
        self.assertIn("這次查不到分頁還開不開著（不自動開，先看 Orca 畫面，沒開著再手動開）：1 個", out.getvalue())


# ---- Gap 2 ----

class CarryForwardTests(SaveHarness):
    def setUp(self):
        super().setUp()
        self.save()  # first snapshot, empty
        self.cutoff = CUTOFF
        self.t = self.transcript("book", user("讀書會書單", (CUTOFF + timedelta(minutes=5)).isoformat(),
                                              cwd=str(self.repo)))

    def test_recovered_session_survives_later_saves_until_reopened(self):
        second, _ = self.save()
        self.assertEqual(self.rows(second)["book"]["recovered_from"], "transcript")
        third, out = self.save()
        row = self.rows(third)["book"]
        self.assertEqual((row["status"], row["carried_since"]), ("closed", second["saved_at"]))
        self.assertIn("帶進這份 1 個", out)
        fourth, _ = self.save()
        self.assertEqual(self.rows(fourth)["book"]["carried_since"], second["saved_at"])  # first carried save
        # Reopened: saved as open, the carried marker goes away.
        self.claude = {"book": self.live("book", self.t, 1)}
        with mock.patch.object(inv, "live_pids", lambda: [1]):
            fifth, _ = self.save()
        self.assertNotIn("carried_since", self.rows(fifth)["book"])
        self.assertEqual(self.rows(fifth)["book"]["status"], "idle")
        # Closed again without /session-close: still kept for the next restore.
        self.claude = {}
        sixth, _ = self.save()
        self.assertEqual(self.rows(sixth)["book"]["carried_since"], fifth["saved_at"])

    def test_session_unticked_on_the_picker_is_not_carried(self):
        second, _ = self.save()
        [path] = [p for p in self.snaps.glob("*.json") if inv.read_json(p)["saved_at"] == second["saved_at"]]
        pk.apply_pick(path, [], "save", allow_empty=True)  # nothing ticked; full/ keeps the session
        self.assertIn("book", self.rows(inv.read_json(path.parent / "full" / path.name)))
        third, _ = self.save()
        self.assertNotIn("book", self.rows(third))

    def test_session_wrapped_up_after_the_save_is_not_carried(self):
        self.save()
        with self.t.open("a", encoding="utf-8") as fh:
            fh.write(line(user("<command-message>session-close</command-message>\n"
                               "<command-name>/session-close</command-name>", BEFORE)) + "\n")
        third, _ = self.save()
        self.assertNotIn("book", self.rows(third))

    def test_open_chat_is_saved_as_open_not_carried(self):
        self.save()
        self.chats = [self.chat("book", self.t)]
        third, _ = self.save()
        row = self.rows(third)["book"]
        self.assertEqual(row.get("orca_chat"), "o-book")
        self.assertNotIn("carried_since", row)
        self.assertEqual(len(third["sessions"]), 1)


def fork_rows(parent: str, child: str, cwd: str, ts: str, fork_ts: str, *own: dict) -> list[dict]:
    """A forked transcript as Claude Code writes it: a session-owner line, records copied from the parent
    (old timestamps `ts`, each carrying forkedFrom), then the new session's own records from `fork_ts` on."""
    return [{"type": "session-owner", "sessionId": child},
            {"type": "system", "subtype": "compact_boundary", "sessionId": child, "timestamp": ts,
             "forkedFrom": {"sessionId": parent, "messageUuid": "m1"}},
            {**user("舊對話裡的請求", ts, cwd=cwd), "sessionId": child,
             "forkedFrom": {"sessionId": parent, "messageUuid": "m2"}},
            {"type": "attachment", "sessionId": child, "timestamp": fork_ts, "cwd": cwd},
            *own]


CLOSE = "<command-message>session-close</command-message>\n<command-name>/session-close</command-name>"


class ForkedSessionTests(SaveHarness):
    """C1: a session Claude Code forked into a new session ID is represented by its newest generation."""

    def setUp(self):
        super().setUp()
        self.save()  # first snapshot, empty
        self.tx = self.transcript("X", user("長對話", self.at(5), cwd=str(self.repo)))
        self.claude = {"X": self.live("X", self.tx, 7)}
        with mock.patch.object(inv, "live_pids", lambda: [7]):
            self.save()  # X saved as open
        self.claude = {}

    def at(self, minutes: int) -> str:
        return (CUTOFF + timedelta(minutes=minutes)).isoformat()

    def fork(self, parent: str, child: str, minutes: int, *own: dict) -> Path:
        # Copied records keep the parent's original timestamps; the fork's own records start at `minutes`.
        return self.transcript(child, *fork_rows(parent, child, str(self.repo), self.at(5), self.at(minutes), *own))

    def run_save(self, live: dict[str, Path] | None = None) -> tuple[dict, str]:
        live = live or {}
        self.claude = {sid: self.live(sid, path, 100 + i) for i, (sid, path) in enumerate(live.items())}
        pids = [100 + i for i in range(len(live))]
        with mock.patch.object(inv, "live_pids", lambda: pids):
            return self.save()

    def test_open_fork_replaces_the_old_session(self):
        ty = self.fork("X", "Y", 70, user("繼續", self.at(71), cwd=str(self.repo)))
        snap, out = self.run_save({"Y": ty})
        self.assertEqual(sorted(self.rows(snap)), ["Y"])
        self.assertIn("X→Y", out)

    def test_session_close_in_the_fork_drops_the_whole_chain(self):
        ty = self.fork("X", "Y", 70, user("繼續", self.at(71), cwd=str(self.repo)))
        self.run_save({"Y": ty})
        with ty.open("a", encoding="utf-8") as fh:
            fh.write(line(user(CLOSE, self.at(200), cwd=str(self.repo))) + "\n")
        first, _ = self.run_save()
        second, _ = self.run_save()
        self.assertEqual((first["sessions"], second["sessions"]), ([], []))

    def test_closed_fork_is_kept_once_in_place_of_the_old_one(self):
        self.fork("X", "Y", 70)  # forked, then closed with no new prompt of its own
        snap, _ = self.run_save()
        [row] = snap["sessions"]
        self.assertEqual((row["sid"], row["forked_from"], row["status"], row["resumable"]), ("Y", "X", "closed", True))
        again, _ = self.run_save()
        self.assertEqual([r["sid"] for r in again["sessions"]], ["Y"])

    def test_forks_of_forks_follow_to_the_newest_generation(self):
        self.fork("X", "Y", 70)
        tz = self.fork("Y", "Z", 140, user("第三代", self.at(141), cwd=str(self.repo)))
        snap, _ = self.run_save({"Z": tz})
        self.assertEqual(sorted(self.rows(snap)), ["Z"])

    def test_a_session_forked_twice_keeps_both_branches_the_user_typed_in(self):
        self.fork("X", "Y1", 70, user("第一支", self.at(71), cwd=str(self.repo)))
        self.fork("X", "Y2", 90, user("第二支", self.at(91), cwd=str(self.repo)))
        snap, _ = self.run_save()
        self.assertEqual(sorted(self.rows(snap)), ["Y1", "Y2"])

    def test_forks_nobody_typed_in_count_once_and_yield_to_a_used_one(self):
        self.fork("X", "Y1", 70)
        self.fork("X", "Y2", 90)
        snap, _ = self.run_save()
        self.assertEqual(sorted(self.rows(snap)), ["Y2"])  # the same conversation reopened twice: newest only

    def test_a_fork_the_user_typed_in_wins_over_forks_nobody_typed_in(self):
        self.fork("X", "Y1", 70)
        self.fork("X", "Y2", 90)
        self.fork("X", "Y3", 60, user("真的接著做", self.at(61), cwd=str(self.repo)))
        snap, _ = self.run_save()
        self.assertEqual(sorted(self.rows(snap)), ["Y3"])

    def test_old_file_written_after_the_middle_generation_still_follows_the_chain(self):
        ty = self.fork("X", "Y", 70)
        tz = self.fork("Y", "Z", 140, user("第三代", self.at(141), cwd=str(self.repo)))
        base = datetime.fromisoformat(CUTOFF.isoformat()).timestamp()
        os.utime(ty, (base + 80 * 60, base + 80 * 60))       # Y stopped early
        os.utime(self.tx, (base + 300 * 60, base + 300 * 60))  # X touched again later (no new prompt)
        os.utime(tz, (base + 150 * 60, base + 150 * 60))
        snap, _ = self.run_save({"Z": tz})
        self.assertEqual(sorted(self.rows(snap)), ["Z"])

    def test_old_session_used_again_after_the_fork_stays_its_own_session(self):
        self.fork("X", "Y", 70)
        with self.tx.open("a", encoding="utf-8") as fh:
            fh.write(line(user("回舊對話繼續做", self.at(100), cwd=str(self.repo))) + "\n")
        snap, _ = self.run_save()
        self.assertIn("X", self.rows(snap))
        self.assertNotIn("forked_from", self.rows(snap)["X"])


class MissingTranscriptTests(SaveHarness):
    """C2: a carried session whose transcript is gone is reported and no longer carried."""

    def test_deleted_transcript_is_not_carried_and_is_named(self):
        self.save()
        t = self.transcript("d", user("做到一半", (CUTOFF + timedelta(minutes=5)).isoformat(), cwd=str(self.repo)))
        second, _ = self.save()
        self.assertIn("d", self.rows(second))
        t.unlink()
        third, out = self.save()
        self.assertNotIn("d", self.rows(third))
        self.assertIn("對話紀錄檔已不在、不再帶下去的 session：1 個", out)
        fourth, out = self.save()
        self.assertEqual(fourth["sessions"], [])


class CarriedMarkerTests(unittest.TestCase):
    row = {"runtime": "claude", "sid": "abcdef0123", "name": "book", "cwd": "/repo", "status": "closed",
           "flags": [], "dropped": [], "in_orca": True, "resumable": True, "hint": "",
           "carried_since": "2026-12-01T09:00:00+08:00"}

    def test_picker_and_restore_preview_say_why_it_is_listed(self):
        [r] = pk.build_rows([self.row], {})
        self.assertIn("2026-12-01 的快照起還沒開回", r["name"])
        self.assertIn("2026-12-01 的快照起還沒開回", rs.describe(self.row))
        self.assertIn("原本是 Orca Agent 對話分頁，這裡會開成終端機分頁",
                      rs.describe({**self.row, "orca_chat": "o1", "selector": "id:wt"}))


if __name__ == "__main__":
    unittest.main()

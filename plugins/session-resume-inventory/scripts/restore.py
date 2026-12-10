#!/usr/bin/env python3
"""Reopen sessions from an inventory snapshot as Orca terminal tabs.

Default is a dry run that only prints the plan. `--apply` creates the Orca tabs; `--open-orca`
only launches Orca. Sessions whose ID is already live are never opened a second time, and sessions
the user already wrapped up (ran /session-close, or only did session inventory / snapshot / restore)
are listed but not reopened.
"""
from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from inventory import (CLAUDE_PROJECTS, CODEX_SESSIONS, IS_WINDOWS, SNAPSHOT_DIR, argv_resume_sid, collect_claude,  # noqa: E402
                       collect_codex, is_claude_main, is_codex_main, is_windows_path, live_pids, normalize_path,
                       latest_snapshot, orca_exe, proc_args, run_full, utf8_stdout, _wsl_launcher_ok)
# The wrap-up checks live in inventory.py (saving uses them too); re-exported here for restore's callers.
from inventory import (COMMAND_NAME, IGNORED_COMMANDS, INJECTED_PREFIXES, INJECTED_TAGS,  # noqa: E402,F401
                       REASON_CLOSED, REASON_INVENTORY_ONLY, claude_skip_reason, codex_skip_reason,
                       is_session_mgmt_prompt, not_needed_sessions, open_chat_sids, record_text)
from inventory import CHAT_MISSED, collect_orca_chats  # noqa: E402

TITLE_LEN = 40


def resume_command(session: dict) -> str:
    head = ["claude", "--resume", session["sid"]] if session["runtime"] == "claude" \
        else ["codex", "resume", session["sid"]]
    parts = head + list(session.get("flags") or [])
    # The command is typed into whatever shell the Orca host runs; quote for that shell's rules.
    return subprocess.list2cmdline(parts) if IS_WINDOWS else shlex.join(parts)


def build_plan(sessions: list[dict], live_sids: set[str], worktrees: dict[str, str],
               not_needed: dict[str, str] | None = None, chats_known: bool = True) -> dict[str, list[dict]]:
    """`chats_known` False: the open Orca chat tabs could not be read, so a session saved from a chat tab
    may still be open there; it is listed, never opened, rather than risk a second copy."""
    not_needed = not_needed or {}
    plan: dict[str, list[dict]] = {k: [] for k in ("already_live", "not_needed", "chat_unknown", "orca",
                                                   "unregistered", "terminal", "skipped")}
    seen: set[str] = set()
    for s in sessions:
        sid = s.get("sid")
        if not sid or not s.get("resumable"):
            plan["skipped"].append(s)
            continue
        if sid in seen:
            continue
        seen.add(sid)
        if sid in live_sids:
            plan["already_live"].append(s)
        elif sid in not_needed:
            plan["not_needed"].append({**s, "reason": not_needed[sid]})
        elif s.get("orca_chat") and not chats_known:
            plan["chat_unknown"].append(s)
        elif s.get("in_orca", False) is False and not is_windows_path(s.get("cwd") or ""):
            # A missing field keeps the 1.5.0 rule: not known to be in Orca, so list it for manual restore.
            plan["terminal"].append(s)
        elif normalize_path(s["cwd"]) in worktrees:
            # A Windows snapshot, or a session recovered from its transcript after it closed (in_orca is
            # null), cannot tell whether it ran inside Orca, so it reopens there when its folder is a
            # registered Orca worktree; the preview says so for the recovered ones.
            plan["orca"].append({**s, "selector": worktrees[normalize_path(s["cwd"])]})
        elif s.get("in_orca"):
            plan["unregistered"].append(s)
        else:
            plan["terminal"].append(s)
    return plan


def path_folders(path: str) -> list[str]:
    """Folder names of `path`, split by that path's own separator; a UNC host is not a folder."""
    if path.startswith("\\\\"):
        return [p for p in re.split(r"[\\/]", path[2:])[1:] if p]
    if is_windows_path(path):
        return [p for p in re.split(r"[\\/]", path)[1:] if p]
    return [p for p in path.split("/") if p]


def filter_sessions(sessions: list[dict], repos: list[str], sids: list[str]) -> list[dict]:
    """Keep sessions whose cwd has a folder named like one of `repos`, and/or whose id is in `sids`.
    Folder match, not substring, so `--repo pos` does not pick up `omPOS`."""
    wanted_repos = {r.casefold() for r in repos}
    wanted_sids = set(sids)

    def keep(s: dict) -> bool:
        if wanted_sids and s.get("sid") not in wanted_sids:
            return False
        if wanted_repos:
            parts = {p.casefold() for p in path_folders(normalize_path(s.get("cwd") or ""))}
            return bool(parts & wanted_repos)
        return True

    return [s for s in sessions if keep(s)]


def orca_json(args: list[str], timeout: int = 30) -> dict:
    exe = orca_exe(for_open=args[:1] == ["open"])
    if not exe:
        return {"ok": False, "error": {"message": "Orca CLI（orca-ide；Windows 為 orca.exe）不在 PATH"}}
    out, err = run_full([exe, *args, "--json"], timeout)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return {"ok": False, "error": {"message": (f"{out} {err}".strip() or "無輸出")[:500]}}


def orca_reachable() -> bool:
    res = orca_json(["status"])
    return bool(res.get("ok") and res["result"].get("runtime", {}).get("reachable"))


def orca_worktrees() -> dict[str, str]:
    res = orca_json(["worktree", "list"])
    if not res.get("ok"):
        return {}
    return {normalize_path(w["path"]): f"id:{w['id']}" for w in res["result"].get("worktrees", []) if w.get("path")}


def live_session_ids(chat_sids: set[str] | None = None) -> set[str]:
    """Live session IDs from session state files plus `--resume <id>` argv, so a tab still sitting
    on a startup prompt (before its state file names the session) is not opened twice."""
    pids = live_pids()
    alive = set(pids)
    sids: set[str] = set()
    for sessions in (collect_claude(pids), collect_codex(pids)):
        sids |= {e["sid"] for e in sessions.values() if e.get("sid") and any(p in alive for p in e["pids"])}
    for pid in pids:
        args = proc_args(pid)
        if is_claude_main(args) or is_codex_main(args):
            sid = argv_resume_sid(args)
            if sid:
                sids.add(sid)
    # An Orca Agent chat tab holds its session without a process; Orca reopens those tabs on its own.
    return sids | (open_chat_sids() if chat_sids is None else chat_sids)


def load_snapshot(path: Path | None) -> tuple[Path, dict]:
    if path is None:
        path = latest_snapshot(SNAPSHOT_DIR)
        if path is None:
            sys.exit(f"找不到快照：{SNAPSHOT_DIR} 是空的。關機前先跑 inventory.py --save。")
    return path, json.loads(path.read_text(encoding="utf-8"))


def title_of(s: dict) -> str:
    title = s.get("name") or s.get("hint") or f"{s['runtime']} {s['sid'][:8]}"
    return title if len(title) <= TITLE_LEN else title[:TITLE_LEN] + "…"


def describe(s: dict) -> str:
    extra = f"｜未保留參數：{' '.join(s['dropped'])}" if s.get("dropped") else ""
    busy = "｜存檔時 busy，當時那一輪會中斷，開回來要檢查" if s.get("status") in ("busy", "shell") else ""
    recovered = "｜已關、由對話紀錄補收" if s.get("recovered_from") == "transcript" else ""
    if s.get("selector") and s.get("in_orca", False) is None:
        recovered = "｜推定開在 Orca（由對話紀錄補收，原本在哪開的不確定）"
    if s.get("orca_chat"):
        recovered += "｜原本是 Orca Agent 對話分頁" + ("，這裡會開成終端機分頁" if s.get("selector") else "")
    if s.get("carried_since"):
        recovered += f"｜{s['carried_since'][:10]} 的快照起還沒開回"
    return (f"- [{s['runtime']}] {title_of(s)}\n  - cwd: {s['cwd']}\n  - 指令: {resume_command(s)}"
            f"{extra}{busy}{recovered}")


def print_plan(snap_path: Path, snap: dict, plan: dict[str, list[dict]]) -> None:
    print(f"快照：{snap_path}（存於 {snap.get('saved_at', '?')}）\n")
    sections = [
        ("orca", "要在 Orca 開回的 session"),
        ("unregistered", "原本在 Orca、但路徑沒登記在 Orca（不自動處理，請手動開）"),
        ("terminal", "原本不在 Orca（terminal 復原是第二版，請手動開）"),
        ("chat_unknown", "原本是 Orca Agent 對話分頁、這次查不到分頁還開不開著（不自動開，先看 Orca 畫面，沒開著再手動開）"),
    ]
    for key, label in sections:
        print(f"## {label}：{len(plan[key])} 個")
        for s in plan[key]:
            print(describe(s))
        print()
    if plan["not_needed"]:
        print(f"已收尾、不開回：{len(plan['not_needed'])} 個")
        for s in plan["not_needed"]:
            print(f"- [{s['runtime']}] {title_of(s)}（{s['reason']}）\n  - 要開的話：{resume_command(s)}")
        print()
    print(f"已在跑、略過：{len(plan['already_live'])} 個"
          + (f"（{'、'.join(title_of(s) for s in plan['already_live'])}）" if plan["already_live"] else ""))
    if plan["skipped"]:
        print(f"無法復原（沒有 session ID 或找不到對話紀錄）：{len(plan['skipped'])} 個")


def apply_plan(plan: dict[str, list[dict]]) -> int:
    failures = 0
    for s in plan["orca"]:
        res = orca_json(["terminal", "create", "--worktree", s["selector"], "--title", title_of(s),
                         "--command", resume_command(s)], timeout=60)
        if res.get("ok"):
            print(f"✅ 已開：{title_of(s)} → {res['result']['terminal']['handle']}")
        else:
            failures += 1
            print(f"❌ 失敗：{title_of(s)} → {res.get('error', {}).get('message', '未知錯誤')}")
    return failures


def main() -> None:
    parser = argparse.ArgumentParser(description="從快照把沒在跑的 session 開回 Orca（預設只列計畫）")
    parser.add_argument("--snapshot", type=Path, help="快照路徑（預設取最新一份）")
    parser.add_argument("--apply", action="store_true", help="實際在 Orca 開分頁")
    parser.add_argument("--open-orca", action="store_true", help="只啟動 Orca 並等它就緒")
    parser.add_argument("--repo", action="append", default=[],
                        help="只開這個 repo 的 session（資料夾名，不分大小寫；可重複）")
    parser.add_argument("--sid", action="append", default=[], help="只開這個 session id（可重複）")
    opts = parser.parse_args()
    utf8_stdout()

    if opts.open_orca:
        res = orca_json(["open"], timeout=180)
        _wsl_launcher_ok.clear()  # the runtime may have come up during `open`; probe again
        ok = orca_reachable()
        if not res.get("ok"):
            print(f"開 Orca 視窗沒成功：{res.get('error', {}).get('message', res)}")
        print("Orca 執行環境已就緒（可以開分頁）" if ok else "Orca 啟動失敗：執行環境連不上")
        sys.exit(0 if ok else 1)

    snap_path, snap = load_snapshot(opts.snapshot)
    if not orca_reachable():
        print("Orca 沒在跑或連不上。先跑 restore.py --open-orca（或手動打開 Orca）再重跑。")
        sys.exit(2)
    sessions = filter_sessions(snap.get("sessions", []), opts.repo, opts.sid)
    if opts.repo or opts.sid:
        print(f"篩選後剩 {len(sessions)} 個 session（--repo {opts.repo or '不限'}，--sid {opts.sid or '不限'}）")
    chats, chat_note = collect_orca_chats()
    chats_known = not chat_note.startswith(CHAT_MISSED)
    plan = build_plan(sessions, live_session_ids({c["sid"] for c in chats}), orca_worktrees(),
                      not_needed_sessions(sessions), chats_known)
    if not chats_known:
        print(f"⚠️ {chat_note}。\n")
    print_plan(snap_path, snap, plan)
    if opts.apply:
        print()
        sys.exit(1 if apply_plan(plan) else 0)
    elif plan["orca"]:
        print("\n這是預覽。確認後加 --apply 才會開分頁。")


if __name__ == "__main__":
    main()

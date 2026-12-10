#!/usr/bin/env python3
"""Read-only inventory of live Claude Code / Codex / tmux / Orca sessions.

Never mutates any session. Emits the grouped plain-text report defined in SKILL.md.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import cast

HOME = Path.home()
CLAUDE_SESSIONS = HOME / ".claude" / "sessions"
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CODEX_SESSIONS = HOME / ".codex" / "sessions"
CODEX_INDEX = HOME / ".codex" / "session_index.jsonl"
CODEX_SKIP_SUBCMDS = {"app-server", "exec-server", "mcp-server", "exec", "login", "logout"}
# Helper processes that reuse the `claude` binary but are not an interactive session.
CLAUDE_HELPER_FLAGS = {"--output-format", "-p", "--print", "--chrome-native-host"}
HINT_LEN = 110
SNAPSHOT_DIR = HOME / ".claude" / "session-snapshots"
ORCA_BOTS_DIR = HOME / ".orca" / "bots"
# Orca's live store for its Agent chat tabs; only ever opened read-only.
ORCA_AGENT_DB = HOME / ".orca" / "agent-session-domain.db"

# Linux/WSL read /proc; Windows gets one process snapshot from PowerShell (no per-process env or
# cwd there, so those fall back to the session state file / rollout metadata).
IS_WINDOWS = os.name == "nt"
WIN_PROCESS_LIST = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-CimInstance Win32_Process | "
                    "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
PROCESS_EVIDENCE = "PowerShell Win32_Process 程序快照" if IS_WINDOWS else "/proc 程序快照"
_win_procs: dict[int, list[str]] | None = None
win_procs_note = ""

# Launch flags carried over when restoring (1A: restore as originally launched). Anything
# outside these lists is reported as dropped instead of being guessed at.
RESTORE_BOOL_FLAGS = {
    "claude": {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
               "--chrome", "--no-chrome", "--ide", "--brief", "--bare", "--disable-slash-commands"},
    "codex": {"--dangerously-bypass-approvals-and-sandbox", "--yolo", "--full-auto", "--search",
              "--oss", "--no-alt-screen", "--approve-for-me"},
}
RESTORE_VALUE_FLAGS = {
    "claude": {"--model", "--effort", "--permission-mode", "--add-dir", "--agent", "--settings",
               "--mcp-config", "--plugin-dir", "--fallback-model", "--append-system-prompt"},
    "codex": {"-m", "--model", "-s", "--sandbox", "-a", "--ask-for-approval", "-p", "--profile",
              "-c", "--config", "--add-dir", "--enable", "--disable", "--local-provider"},
}
# Every `codex resume` option that takes a value, so `codex resume [OPTIONS] [SESSION_ID]` can be
# split without mistaking an option value for the session ID.
CODEX_RESUME_VALUE_FLAGS = RESTORE_VALUE_FLAGS["codex"] | {
    "-C", "--cd", "--remote", "--remote-auth-token-env"}
CODEX_RESUME_VARIADIC_FLAGS = {"-i", "--image"}  # `--image <FILE>...` takes every following non-flag token
# Value flags that accept several values (`--add-dir /a /b`); every following non-flag token is kept.
RESTORE_VARIADIC_FLAGS = {"claude": {"--add-dir", "--mcp-config"}, "codex": set()}
# Flags that pick or name a session; restore supplies its own session ID, so these are dropped silently.
SESSION_FLAGS = {
    "claude": ({"-c", "--continue", "--fork-session"}, {"-r", "--resume", "--session-id", "-n", "--name"}),
    "codex": ({"--last", "--all"}, set()),
}


def run_full(cmd: list[str], timeout: int = 20) -> tuple[str, str]:
    """Return (stdout, stderr); failures to launch or time out are reported in stderr."""
    try:
        # Every tool we call (git, tmux, orca, the UTF-8-forced PowerShell list) emits UTF-8; never
        # let the Windows locale code page (cp950…) decode it and raise on a Chinese path.
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=timeout)
        return res.stdout, res.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "", f"{type(exc).__name__}: {exc}"


def utf8_stdout() -> None:
    """Reports carry Chinese text and ✅／❌; on Windows a piped stdout defaults to the locale code page."""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass


def run(cmd: list[str], timeout: int = 20) -> str:
    return run_full(cmd, timeout)[0]


def which_on_path(name: str) -> str | None:
    """`shutil.which` restricted to PATH: on Windows the default lookup also searches the current
    directory first, which would let a planted `orca.exe` in the repo be picked up."""
    found = shutil.which(name, path=os.environ.get("PATH", os.defpath))
    if found and IS_WINDOWS and Path(found).resolve().parent == Path.cwd().resolve():
        return None
    return found


def powershell_exe() -> str:
    """Absolute path, so a `powershell.exe` dropped in the current directory is never run."""
    return str(PureWindowsPath(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell"
               / "v1.0" / "powershell.exe")


# Orca writes this launcher when its runtime runs inside WSL. The `orca-ide` on a login shell's
# PATH is often the Windows launcher instead, and that one cannot see WSL worktrees.
ORCA_WSL_LAUNCHER = Path.home() / ".orca" / "cli" / "bin" / "orca-ide"
_wsl_launcher_ok: dict[str, bool] = {}


def wsl_launcher_reachable(launcher: Path) -> bool:
    key = str(launcher)
    if key not in _wsl_launcher_ok:
        try:
            out = subprocess.run([key, "status", "--json"], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=15).stdout
            res = json.loads(out)
            _wsl_launcher_ok[key] = bool(res.get("ok") and res["result"].get("runtime", {}).get("reachable"))
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError, AttributeError):
            _wsl_launcher_ok[key] = False
    return _wsl_launcher_ok[key]


def orca_exe(for_open: bool = False) -> str | None:
    """Only the Orca ADE CLI. Bare `orca` is not trusted on Linux (often GNOME's screen reader);
    on Windows the desktop app ships it as `orca.exe`, so it is accepted there.
    On Linux, `ORCA_IDE_CLI` wins; then Orca's WSL-runtime launcher when its runtime answers.
    `for_open` skips the WSL launcher: only the desktop launcher can bring up the Orca window."""
    if IS_WINDOWS:
        return which_on_path("orca-ide") or which_on_path("orca")
    override = os.environ.get("ORCA_IDE_CLI")
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override
    on_path = which_on_path("orca-ide")
    launcher = ORCA_WSL_LAUNCHER
    if for_open:
        return on_path or (str(launcher) if launcher.is_file() and os.access(launcher, os.X_OK) else None)
    if launcher.is_file() and os.access(launcher, os.X_OK) and str(launcher) != on_path \
            and wsl_launcher_reachable(launcher):
        return str(launcher)
    return on_path


def exe_name(arg0: str) -> str:
    """Lower-cased basename of argv[0] without `.exe`, for either path flavour (`/v/bin/claude`,
    `C:\\...\\Claude.EXE`); Windows file names are case-insensitive."""
    name = re.split(r"[\\/]", arg0)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def is_windows_path(path: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", path))


def normalize_path(path: str) -> str:
    """Map Orca's `\\\\wsl.localhost\\<distro>\\...` form back to a POSIX path; fold case and
    separators for Windows drive paths so `D:/x` and `d:\\x\\` compare equal."""
    if path.startswith("\\\\wsl"):
        parts = path.lstrip("\\").split("\\")
        path = "/" + "/".join(parts[2:])
    elif is_windows_path(path):
        folded = os.path.normpath(path).replace("/", "\\").lower().rstrip("\\")
        return folded + "\\" if len(folded) == 2 else folded  # keep `d:\` a root, not drive-relative `d:`
    return path.rstrip("/") or "/"


def split_codex_resume(rest: list[str]) -> tuple[str | None, list[str]]:
    """For argv after `codex resume`, return (positional session ID or None, the remaining args).

    With `--last` the session is picked by recency and a positional is the initial prompt, not an ID.
    """
    if "--last" in rest:
        return None, rest
    i = 0
    while i < len(rest):
        arg = rest[i]
        if not arg.startswith("-"):
            return arg, rest[:i] + rest[i + 1:]
        i += 1
        if "=" in arg:
            continue
        if arg in CODEX_RESUME_VARIADIC_FLAGS:
            while i < len(rest) and not rest[i].startswith("-"):
                i += 1
        elif arg in CODEX_RESUME_VALUE_FLAGS:
            i += 1
    return None, rest


def argv_resume_sid(args: list[str]) -> str | None:
    """Session ID a process was launched to resume, read straight from its argv."""
    rest = args[1:]
    if exe_name(args[0]) == "codex":
        return split_codex_resume(rest[1:])[0] if rest[:1] == ["resume"] else None
    for i, arg in enumerate(rest):
        if arg.startswith("--resume="):
            return arg.split("=", 1)[1]
        if arg in ("--resume", "-r") and i + 1 < len(rest) and not rest[i + 1].startswith("-"):
            return rest[i + 1]
    return None


def win_split(cmdline: str) -> list[str]:
    """Split a Win32 command line with the OS's own rules (CommandLineToArgvW), not POSIX shlex."""
    if not cmdline:
        return []
    shell32, kernel32 = ctypes.windll.shell32, ctypes.windll.kernel32  # type: ignore[attr-defined]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    shell32.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    argc = ctypes.c_int()
    argv = shell32.CommandLineToArgvW(cmdline, ctypes.byref(argc))
    if not argv:
        return []
    try:
        return [argv[i] for i in range(argc.value)]
    finally:
        kernel32.LocalFree(argv)


def win_procs(refresh: bool = False) -> dict[int, list[str]]:
    """PID → argv for every process, from one PowerShell call; cached until `refresh`."""
    global _win_procs, win_procs_note
    if _win_procs is None or refresh:
        out, err = run_full([powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", WIN_PROCESS_LIST], timeout=60)
        try:
            data = json.loads(out or "[]")
        except json.JSONDecodeError:
            data = []
        if isinstance(data, dict):
            data = [data]
        if not data:
            # An empty list means PowerShell failed, not that nothing is running; say so in the report.
            win_procs_note = f"（PowerShell 列程序失敗，結果不可信：{truncate(err or out) or '無輸出'}）"
        _win_procs = {int(p["ProcessId"]): win_split(p.get("CommandLine") or "")
                      for p in data if isinstance(p, dict) and p.get("ProcessId") is not None}
    return _win_procs


def proc_args(pid: int) -> list[str]:
    if IS_WINDOWS:
        return win_procs().get(pid, [])
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [a for a in raw.decode(errors="replace").split("\0") if a]


def proc_env(pid: int) -> dict[str, str]:
    if IS_WINDOWS:
        return {}  # Win32_Process exposes no environment; Orca handles are not detectable here.
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace")
    except OSError:
        return {}
    return dict(item.split("=", 1) for item in raw.split("\0") if "=" in item)


def proc_cwd(pid: int) -> str:
    if IS_WINDOWS:
        return "尚未驗證"  # no cheap cwd lookup on Windows; callers prefer the state file / rollout cwd
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return "尚未驗證"


def live_pids() -> list[int]:
    if IS_WINDOWS:
        return list(win_procs(refresh=True))
    return [int(p.name) for p in Path("/proc").iterdir() if p.name.isdigit()]


def restore_flags(runtime: str, args: list[str]) -> tuple[list[str], list[str]]:
    """Split a live argv into (flags to carry into the resume command, args that were dropped)."""
    rest = list(args[1:])
    if runtime == "codex" and rest[:1] == ["resume"]:
        rest = split_codex_resume(rest[1:])[1]  # drop the session id being resumed
    bools, values = RESTORE_BOOL_FLAGS[runtime], RESTORE_VALUE_FLAGS[runtime]
    skip_bools, skip_values = SESSION_FLAGS[runtime]
    kept: list[str] = []
    dropped: list[str] = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        name = arg.split("=", 1)[0]
        has_inline = "=" in arg and arg.startswith("--")
        if name in skip_bools:
            i += 1
        elif name in skip_values:
            # `--resume` may be given without a value (interactive picker); never swallow a following flag.
            value_follows = not has_inline and i + 1 < len(rest) and not rest[i + 1].startswith("-")
            i += 2 if value_follows else 1
        elif name in bools:
            kept.append(arg)
            i += 1
        elif name in RESTORE_VARIADIC_FLAGS[runtime] and not has_inline:
            kept.append(arg)
            i += 1
            while i < len(rest) and not rest[i].startswith("-"):
                kept.append(rest[i])
                i += 1
        elif name in values:
            if has_inline or i + 1 >= len(rest):
                kept.append(arg)
                i += 1
            else:
                kept += [arg, rest[i + 1]]
                i += 2
        else:
            dropped.append(arg)
            i += 1
    return kept, dropped


def is_claude_main(args: list[str]) -> bool:
    if not args or exe_name(args[0]) != "claude":
        return False
    return not CLAUDE_HELPER_FLAGS.intersection(args)


def is_codex_main(args: list[str]) -> bool:
    """The native Codex binary under the npm package's vendor/ dir (either separator). The Codex
    desktop app's own codex.exe lives elsewhere and only runs app-server / exec-server."""
    if not args or exe_name(args[0]) != "codex" or "/vendor/" not in args[0].replace("\\", "/").lower():
        return False
    return not (len(args) > 1 and args[1] in CODEX_SKIP_SUBCMDS)


def truncate(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= HINT_LEN else text[:HINT_LEN] + "…"


def claude_user_prompts(transcript: Path) -> list[dict]:
    """Real user prompts in order (skipping meta, sidechain, tool results and injected tags), each as the
    transcript record it came from with the joined prompt text under `text`."""
    prompts: list[dict] = []
    try:
        with transcript.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"type":"user"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict) or rec.get("isMeta") or rec.get("isSidechain"):
                    continue
                message = rec.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, list):
                    content = " ".join(
                        c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"
                    )
                if isinstance(content, str) and content.strip() and not content.lstrip().startswith("<") \
                        and not content.startswith("Another Claude session sent a message"):
                    prompts.append({**rec, "text": content})
    except OSError:
        return []
    return prompts


def claude_user_msgs(transcript: Path) -> tuple[str, str]:
    """Return (first, last) real user prompts, skipping meta, tool results and injected tags."""
    msgs = [p["text"] for p in claude_user_prompts(transcript)]
    return (truncate(msgs[0]), truncate(msgs[-1])) if msgs else ("", "")


def git_info(path: str) -> tuple[str, str]:
    if not Path(path).is_dir():
        return "路徑不存在", ""
    if not run(["git", "-C", path, "rev-parse", "--is-inside-work-tree"]).strip():
        return "非 Git repo", ""
    branch = run(["git", "-C", path, "branch", "--show-current"]).strip() or "(detached HEAD)"
    git_dir = run(["git", "-C", path, "rev-parse", "--absolute-git-dir"]).strip()
    common = run(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"]).strip()
    kind = "linked worktree" if git_dir and common and git_dir != common else "main checkout"
    return branch, kind


def collect_claude(pids: list[int]) -> dict[str, dict]:
    sessions: dict[str, dict] = {}
    for pid in pids:
        args = proc_args(pid)
        if not is_claude_main(args):
            continue
        state_file = CLAUDE_SESSIONS / f"{pid}.json"
        env = proc_env(pid)
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = {}
        sid = state.get("sessionId")
        key = sid or f"pid:{pid}"
        entry = sessions.setdefault(key, {
            "sid": sid, "name": state.get("name"), "status": state.get("status", "尚未驗證"),
            "cwd": state.get("cwd") or proc_cwd(pid), "pids": [], "orca": set(), "args": args,
        })
        entry["pids"].append(pid)
        if "--dangerously-skip-permissions" in args:
            entry["bypass"] = True
        if env.get("ORCA_TERMINAL_HANDLE"):
            entry["orca"].add(env["ORCA_TERMINAL_HANDLE"])
    for entry in sessions.values():
        transcript = next(CLAUDE_PROJECTS.glob(f"*/{entry['sid']}.jsonl"), None) if entry["sid"] else None
        entry["transcript"] = transcript
        entry["first"], entry["hint"] = claude_user_msgs(transcript) if transcript else ("", "")
    return sessions


def codex_names() -> dict[str, str]:
    names: dict[str, str] = {}
    try:
        for line in CODEX_INDEX.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            if rec.get("id") and rec.get("thread_name"):
                names[rec["id"]] = rec["thread_name"]
    except (OSError, json.JSONDecodeError):
        pass
    return names


def codex_rollout_meta(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            rec = json.loads(fh.readline())
    except (OSError, json.JSONDecodeError):
        return {}
    return rec.get("payload", {}) if rec.get("type") == "session_meta" else {}


def codex_user_msgs(path: Path) -> tuple[str, str]:
    """Return (first, last) real user prompts, skipping injected AGENTS.md / env blocks."""
    msgs: list[str] = []
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"role":"user"' not in line:
                    continue
                try:
                    payload = json.loads(line).get("payload", {})
                except json.JSONDecodeError:
                    continue
                for c in payload.get("content") or []:
                    text = c.get("text", "") if isinstance(c, dict) else ""
                    if text.strip() and not text.lstrip().startswith(("<", "# AGENTS.md")):
                        msgs.append(text)
    except OSError:
        return "", ""
    return (truncate(msgs[0]), truncate(msgs[-1])) if msgs else ("", "")


def collect_codex(pids: list[int]) -> dict[str, dict]:
    names = codex_names()
    sessions: dict[str, dict] = {}
    for pid in pids:
        args = proc_args(pid)
        if not is_codex_main(args):
            continue
        env = proc_env(pid)
        rollouts: list[Path] = []
        try:
            for fd in Path(f"/proc/{pid}/fd").iterdir():
                target = os.readlink(fd)
                if target.startswith(str(CODEX_SESSIONS)) and target.endswith(".jsonl"):
                    rollouts.append(Path(target))
        except OSError:
            pass
        top = []
        for rollout in rollouts:
            meta = codex_rollout_meta(rollout)
            if meta.get("thread_source", "user") == "user" and not meta.get("parent_thread_id"):
                top.append((rollout, meta))
        if not top:
            # `codex resume <id>` may not have opened its rollout yet; the ID is still in argv.
            sid = argv_resume_sid(args)
            rollout = next(CODEX_SESSIONS.rglob(f"*{sid}.jsonl"), None) if sid else None
            if not sid or not rollout:
                sessions[f"pid:{pid}"] = {"sid": None, "cwd": proc_cwd(pid), "pids": [pid],
                                          "orca": env.get("ORCA_TERMINAL_HANDLE"), "hint": ""}
                continue
            top = [(rollout, {**codex_rollout_meta(rollout), "id": sid})]
        for rollout, meta in top:
            sid = cast(str, meta.get("id"))  # annotation only: a rollout without an id is keyed None, as before
            entry = sessions.setdefault(sid, {
                "sid": sid, "name": names.get(sid), "cwd": meta.get("cwd") or proc_cwd(pid),
                "pids": [], "orca": env.get("ORCA_TERMINAL_HANDLE"), "rollout": rollout, "args": args,
            })
            entry["first"], entry["hint"] = codex_user_msgs(rollout)
            entry["pids"].append(pid)
    return sessions


def collect_tmux() -> dict[str, list[str]]:
    groups: dict[str, list[str]] = defaultdict(list)
    fmt = "#{session_name}\t#{pane_id}\t#{pane_current_command}\t#{pane_current_path}"
    for line in run(["tmux", "list-panes", "-a", "-F", fmt]).splitlines():
        parts = line.split("\t")
        if len(parts) == 4:
            groups[parts[3]].append(f"{parts[0]} {parts[1]} ({parts[2]})")
    return groups


def collect_orca(agent_handles: set[str]) -> tuple[dict[str, list[dict]], str]:
    exe = orca_exe()
    if not exe:
        return {}, "Orca CLI（orca-ide；Windows 為 orca.exe）不在 PATH（尚未驗證）"
    out, err = run_full([exe, "terminal", "list", "--json"], timeout=30)
    try:
        terms = json.loads(out)["result"]["terminals"]
    except (json.JSONDecodeError, KeyError, TypeError):
        out = f"{out} {err}".strip()
        return {}, f"Orca CLI 失敗：{truncate(out) or '無輸出'}"
    groups: dict[str, list[dict]] = defaultdict(list)
    for term in terms:
        if term.get("handle") in agent_handles:
            continue
        path = term.get("worktreePath")
        groups[normalize_path(path) if path else "(無 worktree)"].append(term)
    return groups, f"Orca CLI OK（{len(terms)} 個 terminal，其中非 Claude/Codex 的列在 Orca 區）"


CHAT_MISSED = "Agent 對話分頁這次沒查到，原因是"


def orca_chat_handles(orca_ids: list[str], db: Path | None = None) -> dict[str, tuple[str, str]]:
    """Orca chat ID → (provider, the provider's own session ID), from the last handle Orca recorded for it.
    The store is opened read-only (Orca is writing to it). Raises OSError / sqlite3.Error / ValueError when
    it is missing, locked or shaped differently from what this reads."""
    db = db or ORCA_AGENT_DB
    if not db.is_file():
        raise FileNotFoundError(f"找不到 {db}")
    con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=2)
    try:
        found: dict[str, tuple[str, str]] = {}
        for oid in orca_ids:
            row = con.execute("SELECT record_json FROM agent_session_records WHERE session_id = ?", (oid,)).fetchone()
            record = json.loads(row[0]) if row else None
            if not isinstance(record, dict):
                continue
            chain = record.get("providerHandleChain")
            last: dict = chain[-1] if isinstance(chain, list) and chain and isinstance(chain[-1], dict) else {}
            handle: dict = last["handle"] if isinstance(last.get("handle"), dict) else {}
            native = handle.get("sessionId") or handle.get("nativeId") or handle.get("threadId")
            if isinstance(native, str) and native:
                found[oid] = (str(record.get("provider") or handle.get("provider") or ""), native)
        return found
    finally:
        con.close()


def transcript_cwd(transcript: Path | None) -> str:
    """The first working directory a Claude transcript records."""
    if not transcript:
        return ""
    try:
        with transcript.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"cwd"' not in line:
                    continue
                try:
                    cwd = json.loads(line).get("cwd")
                except (json.JSONDecodeError, AttributeError):
                    continue
                if isinstance(cwd, str) and cwd:
                    return cwd
    except OSError:
        pass
    return ""


def collect_orca_chats() -> tuple[list[dict], str]:
    """Claude sessions held open by Orca Agent chat tabs, plus a one-line note for the report.
    A chat tab runs no process while it waits for the user, so the process scan misses it. Which tabs are
    open comes from `orca agent list` (kind "chat"); the Claude session ID behind each comes from Orca's
    store. Orca bots (under ~/.orca/bots) are left out. Any failure returns no chats and says why."""
    if IS_WINDOWS:
        return [], f"{CHAT_MISSED} Windows 版不讀 Orca 的 Agent 對話資料"
    exe = orca_exe()
    if not exe:
        return [], f"{CHAT_MISSED}找不到 Orca CLI（不在 Orca 環境）"
    out, err = run_full([exe, "agent", "list", "--json"], timeout=30)
    try:
        result = json.loads(out)["result"]
        agents = result["agents"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return [], f"{CHAT_MISSED} `agent list` 失敗：{truncate(f'{out} {err}'.strip()) or '無輸出'}"
    chats = [a for a in agents if isinstance(a, dict) and a.get("kind") == "chat"
             and isinstance(a.get("orcaSessionId"), str)]
    try:
        handles = orca_chat_handles([c["orcaSessionId"] for c in chats])
    except (OSError, sqlite3.Error, ValueError) as exc:
        return [], f"{CHAT_MISSED}讀不到 Orca 的 Agent 對話資料（{type(exc).__name__}: {truncate(str(exc))}）"
    found: list[dict] = []
    bots = others = 0
    for chat in chats:
        provider, sid = handles.get(chat["orcaSessionId"], ("", ""))
        transcript = next(CLAUDE_PROJECTS.glob(f"*/{sid}.jsonl"), None) if provider == "claude" else None
        if not transcript:
            others += 1  # Codex chats, and chats with nothing to resume yet
            continue
        workspace = str(chat.get("worktreeId") or "")
        cwd = transcript_cwd(transcript) or (workspace.split("::", 1)[1] if "::" in workspace else "")
        if cwd and Path(cwd).is_relative_to(ORCA_BOTS_DIR):
            bots += 1
            continue
        first, hint = claude_user_msgs(transcript)
        found.append({"sid": sid, "orca_id": chat["orcaSessionId"], "cwd": cwd, "state": chat.get("state"),
                      "name": claude_title(transcript) or chat.get("title"),
                      "transcript": transcript, "first": first, "hint": hint})
    skipped = "、".join(s for s in (f"bot {bots} 個" if bots else "",
                                    f"Codex 或沒有對話紀錄的 {others} 個" if others else "") if s)
    note = f"Orca Agent 對話分頁 {len(found)} 個" + (f"（另有 {skipped}，不列）" if skipped else "")
    if result.get("truncated"):
        note += "；Orca 回報清單被截斷，可能不完整"
    return found, note


def open_chat_sids() -> set[str]:
    """Claude session IDs held by open Orca Agent chat tabs (empty when they cannot be read)."""
    return {c["sid"] for c in collect_orca_chats()[0]}


def chat_records(chats: list[dict], prior: dict[str, dict]) -> list[dict]:
    """Snapshot records for open chat tabs. Orca launches these itself, so launch flags are known only from
    an earlier snapshot of the same session; none are guessed."""
    records: list[dict] = []
    for c in chats:
        known = prior.get(c["sid"]) or {}
        records.append({
            "runtime": "claude", "sid": c["sid"], "name": c["name"], "cwd": c["cwd"],
            "status": "busy" if c.get("state") == "working" else "idle",
            "flags": list(known.get("flags") or []), "dropped": list(known.get("dropped") or []),
            "in_orca": True, "resumable": bool(c.get("transcript") and Path(c["transcript"]).exists()),
            "hint": c.get("hint", ""), "orca_chat": c["orca_id"],
        })
    return records


def work_hint(entry: dict) -> str:
    first, last = entry.get("first", ""), entry.get("hint", "")
    if not last:
        return "尚未驗證（無可讀的使用者訊息）"
    return last if first == last else f"起頭：{first}／最新：{last}"


def sort_named(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda e: (e.get("name") is None, e.get("name") or "", e.get("sid") or ""))


def snapshot_entries(claude: dict[str, dict], codex: dict[str, dict]) -> list[dict]:
    """Flatten live sessions into the JSON records restore.py consumes."""
    alive = set(live_pids())
    records: list[dict] = []
    for runtime, sessions in (("claude", claude), ("codex", codex)):
        for e in sessions.values():
            if not any(p in alive for p in e["pids"]):
                continue
            flags, dropped = restore_flags(runtime, e.get("args") or [runtime])
            record_file = e.get("transcript") if runtime == "claude" else e.get("rollout")
            records.append({
                "runtime": runtime, "sid": e.get("sid"), "name": e.get("name"), "cwd": e["cwd"],
                "status": e.get("status", "open" if e.get("sid") else "empty"),
                "flags": flags, "dropped": dropped,
                "in_orca": bool(e.get("orca")),
                "resumable": bool(e.get("sid") and record_file and Path(record_file).exists()),
                "hint": e.get("hint", ""),
            })
    return records


# ---- Wrap-up checks: shared by restore (do not reopen) and save (do not recover). ----
REASON_CLOSED = "下過 /session-close"
REASON_INVENTORY_ONLY = "只做 session 盤點／存快照／復原"
# A real slash-command record starts with these tags; the same tags inside pasted text are just text.
COMMAND_RECORD_TAGS = ("<command-message>", "<command-name>")
INVENTORY_SKILL = "session-resume-inventory"
INVENTORY_SCRIPTS = ("inventory.py", "restore.py")
# Injected user records that are not something the user typed. Other `<...>` records (pasted text,
# `!` shell input, slash commands outside IGNORED_COMMANDS) count as real work.
INJECTED_PREFIXES = ("Stop hook feedback", "Another Claude session sent a message",
                     "The ctx-handoff plugin sent a message", "Base directory for this skill:", "[Image")
INJECTED_TAGS = ("<task-notification", "<local-command-", "<system-reminder", "<bash-stdout", "<bash-stderr")
COMMAND_NAME = re.compile(r"<command-name>(/[^<\s]+)</command-name>")
IGNORED_COMMANDS = {"/model", "/clear", "/compact"}
# Codex: user-role records Codex itself injects. Other prompts starting with "<" (pasted XML/HTML) are work.
CODEX_INJECTED_PREFIXES = ("# AGENTS.md instructions", "<environment_context", "<user_instructions", "<user_action",
                           "<turn_aborted", "<permissions", "<no retained transcript")
CODEX_TOOL_CALLS = {"function_call", "custom_tool_call", "local_shell_call"}
# Short prompts made only of session-management words (存session / 復原 session / resume).
SESSION_MGMT_WORDS = re.compile(r"存|記錄|盤點|清單|復原|回復|恢復|還原|開回來|開回|開著|在跑|resume|restore|inventory", re.I)
# The skill's own trigger phrases (關機前記錄 / 重開機前清單 / 開著哪些 session / 有哪些 claude/codex 在跑 /
# resume 指令) carry these as context words.
SESSION_MGMT_FILLER = re.compile(r"session|claude|codex|重開機前|關機前|開機後|重開機|關機|開機|有哪些|哪些|指令|"
                                 r"一下|幫我|請|把|的|吧|[\W_]", re.I)
SESSION_MGMT_MAX_LEN = 20


def is_session_mgmt_prompt(text: str) -> bool:
    compact = re.sub(r"\s+", "", text).lower()
    if len(compact) > SESSION_MGMT_MAX_LEN or not SESSION_MGMT_WORDS.search(compact):
        return False
    return not SESSION_MGMT_FILLER.sub("", SESSION_MGMT_WORDS.sub("", compact))


def record_text(content) -> str:
    if isinstance(content, list):
        return " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return content if isinstance(content, str) else ""


def claude_skip_reason(transcript: Path) -> str | None:
    """Why a Claude session needs no reopening: it ran /session-close, or the user only asked it to
    save / list / restore sessions. A session that also did any other work is reopened."""
    used_inventory = False
    prompts: list[str] = []
    try:
        with transcript.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"type":"user"' not in line and '"type":"assistant"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("isSidechain"):
                    continue
                content = (rec.get("message") or {}).get("content")
                if rec.get("type") == "assistant":
                    for c in content if isinstance(content, list) else []:
                        if not isinstance(c, dict) or c.get("type") != "tool_use":
                            continue
                        args = c.get("input") or {}
                        if c.get("name") == "Skill":
                            skill = str(args.get("skill", ""))
                            if skill.split(":")[-1] == "session-close":
                                return REASON_CLOSED
                            used_inventory |= INVENTORY_SKILL in skill
                        elif c.get("name") == "Bash":
                            used_inventory |= any(s in str(args.get("command", "")) for s in INVENTORY_SCRIPTS)
                    continue
                if rec.get("type") != "user" or rec.get("isMeta"):
                    continue
                text = record_text(content)
                stripped = text.lstrip()
                if not stripped or stripped.startswith(INJECTED_PREFIXES):
                    continue
                command = COMMAND_NAME.search(text) if stripped.startswith(COMMAND_RECORD_TAGS) else None
                if command:
                    name = command.group(1)
                    if name.split(":")[-1] == "/session-close" or name.endswith(":session-close"):
                        return REASON_CLOSED
                    if name.split(":")[0] == f"/{INVENTORY_SKILL}":
                        used_inventory = True
                    elif name not in IGNORED_COMMANDS:
                        prompts.append(text)
                    continue
                if not stripped.startswith(INJECTED_TAGS):
                    prompts.append(text)
    except OSError:
        return None
    if used_inventory and all(is_session_mgmt_prompt(p) for p in prompts):
        return REASON_INVENTORY_ONLY
    return None


def codex_skip_reason(rollout: Path) -> str | None:
    """Why a Codex session needs no reopening: the user invoked $session-close (or /session-close), or
    the session only ran the inventory/restore scripts for session-management prompts. Any other user
    prompt means real work, and the session is reopened."""
    used_inventory = False
    prompts: list[str] = []
    try:
        with rollout.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    payload = json.loads(line).get("payload") or {}
                except (json.JSONDecodeError, AttributeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                kind = payload.get("type")
                if kind in CODEX_TOOL_CALLS:
                    call = json.dumps(payload, ensure_ascii=False)
                    used_inventory |= INVENTORY_SKILL in call or any(s in call for s in INVENTORY_SCRIPTS)
                    continue
                if payload.get("role") != "user" or kind not in (None, "message"):
                    continue
                for c in payload.get("content") or []:
                    text = (c.get("text", "") if isinstance(c, dict) else "").strip()
                    if text.startswith(("$session-close", "/session-close")):
                        return REASON_CLOSED
                    if not text or text.startswith(CODEX_INJECTED_PREFIXES):
                        continue
                    if text.startswith((f"${INVENTORY_SKILL}", f"/{INVENTORY_SKILL}")):
                        used_inventory = True
                        continue
                    prompts.append(text)
    except OSError:
        return None
    if used_inventory and all(is_session_mgmt_prompt(p) for p in prompts):
        return REASON_INVENTORY_ONLY
    return None


def not_needed_sessions(sessions: list[dict], projects: Path | None = None,
                        codex_root: Path | None = None) -> dict[str, str]:
    """Session ID → why it needs no reopening (wrapped up), for the sessions whose record says so."""
    reasons: dict[str, str] = {}
    for s in sessions:
        sid = s.get("sid")
        if not sid or sid in reasons:
            continue
        try:
            if s.get("runtime") == "claude":
                record = next((projects or CLAUDE_PROJECTS).glob(f"*/{sid}.jsonl"), None)
                reason = claude_skip_reason(record) if record else None
            else:
                record = next((codex_root or CODEX_SESSIONS).rglob(f"*{sid}.jsonl"), None)
                reason = codex_skip_reason(record) if record else None
        except Exception:  # noqa: BLE001 — an odd transcript must not block a restore or a save; keep it
            reason = None
        if reason:
            reasons[sid] = reason
    return reasons


def running_claude_sids() -> set[str]:
    """Claude session IDs running right now: state files of live processes plus `--resume <id>` argv."""
    pids = live_pids()
    alive = set(pids)
    sids = {e["sid"] for e in collect_claude(pids).values() if e.get("sid") and any(p in alive for p in e["pids"])}
    for pid in pids:
        args = proc_args(pid)
        if is_claude_main(args) and (sid := argv_resume_sid(args)):
            sids.add(sid)
    return sids


def now() -> datetime:
    return datetime.now().astimezone()


def parse_time(value: object) -> datetime | None:
    """An ISO time that carries a zone; anything else (missing, malformed, no zone) is None."""
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def latest_snapshot(snap_dir: Path | None = None) -> Path | None:
    """The snapshot at the top of `snap_dir` with the latest valid saved_at. Save, restore and the picker all
    use this, so a later save whose file name sorts earlier (e.g. after a time zone change) still wins.
    Only when no snapshot has a valid saved_at does file-name order decide, as before."""
    snap_dir = snap_dir or SNAPSHOT_DIR
    candidates = sorted(snap_dir.glob("*.json")) if snap_dir.is_dir() else []
    dated = [(stamp, path.name, path) for path in candidates
             if (stamp := parse_time(read_json(path).get("saved_at"))) is not None]
    if dated:
        return max(dated)[2]
    return candidates[-1] if candidates else None


def previous_snapshot(snap_dir: Path | None = None) -> tuple[datetime, dict[str, dict]] | None:
    """The snapshot in the default folder with the latest valid saved_at, plus its records by session ID.
    A snapshot the picker filtered keeps its unticked sessions in full/<same name>; that backup is used only
    when the snapshot names itself in picked_from and both carry the same saved_at, so a stale backup left
    under a reused name never lends old launch flags (e.g. a dropped --dangerously-skip-permissions)."""
    path = latest_snapshot(snap_dir)
    data = read_json(path) if path else {}
    saved_at = parse_time(data.get("saved_at"))
    if path is None or saved_at is None:
        return None
    backup = read_json(path.parent / "full" / path.name)
    if data.get("picked_from") == path.name and parse_time(backup.get("saved_at")) == saved_at:
        data = backup
    sessions = data.get("sessions")
    rows = sessions if isinstance(sessions, list) else []
    return saved_at, {s["sid"]: s for s in rows if isinstance(s, dict) and isinstance(s.get("sid"), str)}


# Turn origins that are not the user at the keyboard, as recorded in real transcripts. A row carries
# `turnOrigin` (task_notification), `origin.kind` (task-notification), or both; the two fields spell the same
# origin with `_` and `-`, so both are read and folded to `_`. system / plugin: messages a plugin or another
# session submits (ctx-handoff, the /clear it triggers); scheduled: /loop; host_synthetic / unclassified:
# Claude Code's own observer turns. Every other origin counts (human, unknown, and sdk from an interactive
# front end such as Orca's chat view): missing a closed session costs more than an extra row the user can
# untick on the picker page.
NOT_TYPED_ORIGINS = {"task_notification", "peer", "auto_continuation", "system", "plugin", "scheduled",
                     "host_synthetic", "unclassified"}
# Orca's own restart nudge is recorded as `turnOrigin: sdk`, the same as a prompt typed in its chat view,
# so only its text tells it apart.
NOT_TYPED_PREFIXES = ("Orca restarted. Resume",)
# Rows without a recorded origin (older Claude Code) fall back to the report filter plus these markers.
UNTYPED_PREFIXES = ("<", "Another Claude session sent a message", "[Request interrupted",
                    "This session is being continued")


def turn_origins(rec: dict) -> set[str]:
    """Every origin a transcript row records, folded to the `_` spelling."""
    origin = rec.get("origin")
    kinds = (rec.get("turnOrigin"), origin.get("kind") if isinstance(origin, dict) else None)
    return {k.replace("-", "_") for k in kinds if isinstance(k, str) and k}


_TYPED_CACHE: dict[tuple[str, int, int], list[dict]] = {}


def claude_typed_prompts(transcript: Path) -> list[dict]:
    """Prompts that show the user working in the session, oldest first, each as its record plus `text`.
    Rows that record a turn origin are judged by it, so pasted `<...>` text, slash commands and `!` shell
    input count; `claude -p` runs (`sdk-*` entrypoint) and compaction summaries never do.
    A save reads the same transcript for recovery and for forks; an unchanged file is parsed once."""
    st = transcript.stat()
    key = (str(transcript), st.st_mtime_ns, st.st_size)
    if key not in _TYPED_CACHE:
        _TYPED_CACHE[key] = _parse_typed_prompts(transcript)
    return list(_TYPED_CACHE[key])


def _parse_typed_prompts(transcript: Path) -> list[dict]:
    prompts: list[dict] = []
    with transcript.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"type":"user"' not in line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict) or rec.get("type") != "user" or rec.get("isMeta") \
                    or rec.get("isSidechain") or rec.get("isCompactSummary"):
                continue
            message = rec.get("message")
            text = record_text(message.get("content") if isinstance(message, dict) else None).strip()
            if not text:
                continue
            origins = turn_origins(rec)
            if text.startswith(NOT_TYPED_PREFIXES):
                typed = False
            elif origins:
                headless = "sdk" in origins and str(rec.get("entrypoint", "")).startswith("sdk")
                typed = not origins & NOT_TYPED_ORIGINS and not headless
            else:
                typed = not text.startswith(UNTYPED_PREFIXES + INJECTED_PREFIXES)
            if typed:
                prompts.append({**rec, "text": text})
    return prompts


def recovered_record(transcript: Path, cutoff: datetime, known: dict) -> dict | None:
    """Snapshot record for a closed Claude session with a typed prompt after `cutoff`, or None."""
    if transcript.stat().st_mtime < cutoff.timestamp():
        return None
    typed = claude_typed_prompts(transcript)
    dated = [(stamp, p) for p in typed if (stamp := parse_time(p.get("timestamp"))) is not None]
    if not dated:
        return None
    last_at, last = max(dated, key=lambda item: item[0])
    cwds = [p["cwd"] for p in typed if isinstance(p.get("cwd"), str) and p["cwd"]]
    cwd = cwds[0] if cwds else known.get("cwd") if isinstance(known.get("cwd"), str) else ""
    if last_at <= cutoff or (cwd and Path(cwd).is_relative_to(ORCA_BOTS_DIR)) or claude_skip_reason(transcript):
        return None  # Orca bots run scheduled prompts in their own workspace; nobody reopens those
    return {
        "runtime": "claude", "sid": transcript.stem, "name": known.get("name") or claude_title(transcript),
        "cwd": cwd, "status": "closed",
        "flags": list(known.get("flags") or []), "dropped": list(known.get("dropped") or []),
        # Without the process its Orca environment is gone; only an earlier snapshot can say.
        "in_orca": known.get("in_orca"),
        "resumable": True, "hint": truncate(last["text"]), "recovered_from": "transcript",
    }


def closed_since_snapshot(cutoff: datetime, live_sids: set[str], prior: dict[str, dict],
                          projects: Path | None = None) -> list[dict]:
    """Claude sessions not saved as live that got a typed prompt after `cutoff` and were not wrapped up, as
    snapshot records. Without these, a session opened and closed between two saves would silently drop out
    of the snapshot. Sidechain (subagent) transcripts live one level deeper and are never matched."""
    records: list[dict] = []
    for transcript in sorted((projects or CLAUDE_PROJECTS).glob("*/*.jsonl")):
        if transcript.stem in live_sids:
            continue
        try:
            record = recovered_record(transcript, cutoff, prior.get(transcript.stem) or {})
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            continue  # one unreadable transcript must not fail the whole save
        if record:
            records.append(record)
    return records


def pending_rows(snap_dir: Path | None = None) -> list[dict]:
    """Rows of the latest snapshot as the user left it. A snapshot filtered on the picker page keeps only the
    ticked sessions; its full/ backup is never read here, so an unticked session stays dropped."""
    path = latest_snapshot(snap_dir)
    sessions = read_json(path).get("sessions") if path else None
    return [s for s in sessions if isinstance(s, dict)] if isinstance(sessions, list) else []


def record_file(row: dict, projects: Path | None = None, codex_root: Path | None = None) -> Path | None:
    """The transcript (Claude) or rollout (Codex) a snapshot row resumes from, if it still exists."""
    sid = row.get("sid")
    if not isinstance(sid, str) or not sid:
        return None
    if row.get("runtime") == "codex":
        return next((codex_root or CODEX_SESSIONS).rglob(f"*{sid}.jsonl"), None)
    return next((projects or CLAUDE_PROJECTS).glob(f"*/{sid}.jsonl"), None)


def carried_records(rows: list[dict], open_sids: set[str], since: datetime,
                    projects: Path | None = None, codex_root: Path | None = None) -> tuple[list[dict], list[dict]]:
    """Sessions in the previous snapshot that are not open now, carried into the new one so a session the
    user has not reopened yet survives any number of saves ("還沒開起來的繼續保留"). A session leaves the
    list when it is open at save time (then it is saved as open), when it was wrapped up (/session-close, or
    only session management), or when the user unticks it on the picker page.
    Returns (carried, gone): `gone` are rows whose transcript or rollout no longer exists; they are not carried,
    since `--resume` could not open them, and the caller reports them by name."""
    candidates: dict[str, dict] = {}
    gone: list[dict] = []
    for row in rows:
        sid = row.get("sid")
        if not (isinstance(sid, str) and sid and row.get("resumable") and sid not in open_sids) or sid in candidates:
            continue
        if record_file(row, projects, codex_root) is None:
            gone.append(row)
        else:
            candidates[sid] = row
    wrapped = not_needed_sessions(list(candidates.values()), projects, codex_root)
    return [{**row, "status": "closed",
             "carried_since": row.get("carried_since") or since.isoformat(timespec="seconds")}
            for sid, row in candidates.items() if sid not in wrapped], gone


# A forked transcript (Claude Code continuing a long conversation under a new session ID, or `--fork-session`)
# starts with records copied from the old one, each carrying `forkedFrom: {sessionId, messageUuid}`. In the
# real transcripts (2026-12-11, 55 forks) the first such record is always within the first 4 lines.
FORK_HEAD_LINES = 10


def fork_parent(transcript: Path) -> str | None:
    """The session a transcript was forked from, read from its first few lines only."""
    try:
        with transcript.open(encoding="utf-8", errors="replace") as fh:
            for _, line in zip(range(FORK_HEAD_LINES), fh):
                if '"forkedFrom"' not in line:
                    continue
                try:
                    fork = json.loads(line).get("forkedFrom")
                except (json.JSONDecodeError, AttributeError):
                    continue
                parent = fork.get("sessionId") if isinstance(fork, dict) else None
                if isinstance(parent, str) and parent and parent != transcript.stem:
                    return parent
    except OSError:
        pass
    return None


def fork_children(since: float, projects: Path | None = None) -> dict[str, set[str]]:
    """Parent session ID → the sessions forked from it, among Claude transcripts last written at or after
    `since`. Pass the moment the oldest session asked about began: its forks were all written after that."""
    children: dict[str, set[str]] = defaultdict(set)
    for transcript in (projects or CLAUDE_PROJECTS).glob("*/*.jsonl"):
        try:
            if transcript.stat().st_mtime < since:
                continue
        except OSError:
            continue
        parent = fork_parent(transcript)
        if parent:
            children[parent].add(transcript.stem)
    return children


def transcript_started(transcript: Path) -> float:
    """When a transcript began (its first timestamp, as epoch seconds); 0 if unreadable. A session forked from
    it is written after this moment, while the old file itself may be written again later."""
    try:
        with transcript.open(encoding="utf-8", errors="replace") as fh:
            for _, line in zip(range(50), fh):
                try:
                    ts = json.loads(line).get("timestamp")
                except (json.JSONDecodeError, AttributeError):
                    continue
                if (stamp := parse_time(ts)) is not None:
                    return stamp.timestamp()
    except OSError:
        pass
    return 0.0


def own_first_timestamp(transcript: Path) -> str | None:
    """Timestamp of the first record a forked session wrote itself (not copied from the old session)."""
    try:
        with transcript.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"timestamp"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not rec.get("forkedFrom") and isinstance(rec.get("timestamp"), str):
                    return rec["timestamp"]
    except OSError:
        pass
    return None


def fork_successors(rows: list[dict], projects: Path | None = None) -> dict[str, set[str]]:
    """Parent → the forks that took over from it, for the Claude rows given and their forks of forks.
    A fork takes over only if the user typed nothing more in the old session after the fork began; an old
    session still used after that (e.g. a deliberate `--fork-session`) stays a session of its own."""
    files = [f for r in rows if r.get("runtime") == "claude" and (f := record_file(r, projects))]
    if not files:
        return {}
    children = fork_children(min(transcript_started(f) for f in files) - 60, projects)
    root = projects or CLAUDE_PROJECTS
    successors: dict[str, set[str]] = {}
    todo = [f.stem for f in files]
    seen: set[str] = set()
    while todo:
        parent = todo.pop()
        if parent in seen or parent not in children:
            continue
        seen.add(parent)
        parent_file = next(root.glob(f"*/{parent}.jsonl"), None)
        typed = claude_typed_prompts(parent_file) if parent_file else []
        last_typed = typed[-1]["timestamp"] if typed else ""
        took_over: dict[str, tuple[datetime, Path]] = {}
        for child in children[parent]:
            child_file = next(root.glob(f"*/{child}.jsonl"), None)
            if child_file is None:
                continue
            start = parse_time(own_first_timestamp(child_file))
            if start is not None and (not last_typed or (parse_time(last_typed) or start) <= start):
                took_over[child] = (start, child_file)
        # Two forks of one session (seen twice in real transcripts): a fork the user typed in is a line of its own;
        # forks nobody typed in are the same conversation reopened, so only the newest of them counts, and only
        # when no fork was typed in.
        used = {c for c, (start, path) in took_over.items() if len(took_over) > 1 and any(
            (parse_time(p["timestamp"]) or start) >= start for p in claude_typed_prompts(path))}
        keep = used or ({max(took_over, key=lambda c: took_over[c][0])} if took_over else set())
        if keep:
            successors[parent] = keep
            todo.extend(keep)
    return successors


def latest_forks(sid: str, children: dict[str, set[str]]) -> list[str]:
    """The newest generation(s) a session was forked into, following forks of forks. A session forked twice
    has two newest branches; each is a session of its own."""
    leaves: list[str] = []
    seen = {sid}
    todo = sorted(children.get(sid, ()))
    while todo:
        cur = todo.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        nxt = sorted(c for c in children.get(cur, ()) if c not in seen)
        if nxt:
            todo += nxt
        else:
            leaves.append(cur)
    return leaves


def resolve_forks(candidates: list[dict], open_sids: set[str], taken: set[str],
                  projects: Path | None = None) -> tuple[list[dict], dict[str, list[str]]]:
    """Replace closed Claude sessions that were forked into newer ones by their newest generation.
    A forked-off session is never kept itself: reopening it would bring back the conversation from before the
    fork next to the one that continued. For each newest generation: open → already saved as open; wrapped up
    or an Orca bot → nothing is kept; closed and not wrapped up → kept once, in place of the old one.
    Returns (records to keep, old session ID → newest generations it was replaced by)."""
    children = fork_successors(candidates, projects)
    if not children:
        return candidates, {}
    kept: list[dict] = []
    replaced: dict[str, list[str]] = {}
    taken = set(taken) | {r["sid"] for r in candidates}
    for row in candidates:
        leaves = latest_forks(row["sid"], children) if row.get("runtime") == "claude" else []
        if not leaves:
            kept.append(row)
            continue
        replaced[row["sid"]] = leaves
        for leaf in leaves:
            if leaf in open_sids or leaf in taken:
                continue
            transcript = next((projects or CLAUDE_PROJECTS).glob(f"*/{leaf}.jsonl"), None)
            if transcript is None or claude_skip_reason(transcript):
                continue
            typed = claude_typed_prompts(transcript)
            cwd = transcript_cwd(transcript) or row.get("cwd") or ""
            if cwd and Path(cwd).is_relative_to(ORCA_BOTS_DIR):
                continue
            taken.add(leaf)
            kept.append({
                **{k: v for k, v in row.items() if k not in ("recovered_from", "orca_chat")},
                "sid": leaf, "name": claude_title(transcript) or row.get("name"), "cwd": cwd, "status": "closed",
                "resumable": True, "hint": truncate(typed[-1]["text"]) if typed else row.get("hint", ""),
                "forked_from": row["sid"],
                **({"carried_since": row["carried_since"]} if row.get("carried_since") else {"recovered_from": "transcript"}),
            })
    return kept, replaced


def claude_title(transcript: Path) -> str | None:
    """The latest name the user gave the session (`/rename` or agent name), if any."""
    title = None
    try:
        with transcript.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"custom-title"' not in line and '"agent-name"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                title = rec.get("customTitle") or rec.get("agentName") or title
    except OSError:
        return None
    return title


def save_snapshot(records: list[dict], out: Path | None, saved_at: datetime | None = None) -> Path:
    stamp = saved_at or now()
    path = out or SNAPSHOT_DIR / f"{stamp:%Y%m%d-%H%M%S}.json"
    if out is None:
        # Only the dedicated default directory is locked down; a user-chosen parent is left as is.
        SNAPSHOT_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        SNAPSHOT_DIR.chmod(0o700)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"saved_at": stamp.isoformat(timespec="seconds"), "sessions": records}
    # Launch arguments can carry private values, so the snapshot is owner-only from creation.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
    path.chmod(0o600)
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="唯讀盤點開著的 Claude Code／Codex／tmux／Orca session")
    parser.add_argument("--save", nargs="?", const="", metavar="PATH",
                        help="另存快照 JSON 供 restore.py 使用（預設 ~/.claude/session-snapshots/<時間>.json）")
    opts = parser.parse_args()
    utf8_stdout()
    # A saved snapshot covers what happened up to the start of this scan; the next save recovers from here.
    started = now()
    pids = live_pids()
    claude = collect_claude(pids)
    codex = collect_codex(pids)
    tmux = collect_tmux()
    handles = {h for e in claude.values() for h in e["orca"]} | {e["orca"] for e in codex.values() if e.get("orca")}
    orca, orca_note = collect_orca(handles)
    all_chats, chat_note = collect_orca_chats()
    # A chat tab mid-turn also has a process; the process scan already lists that one.
    chats = [c for c in all_chats if c["sid"] not in {e["sid"] for e in claude.values() if e.get("sid")}]

    # Group on the normalized path so `D:\X` and Orca's `d:/x` land in one section; show the first
    # spelling seen (on POSIX normalization only strips a trailing slash).
    by_path: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    shown: dict[str, str] = {}

    def key_of(path: str) -> str:
        key = normalize_path(path)
        shown.setdefault(key, path.rstrip("/\\") or path)
        return key

    for e in claude.values():
        by_path[key_of(e["cwd"])]["claude"].append(e)
    for e in codex.values():
        by_path[key_of(e["cwd"])]["codex"].append(e)
    for path, panes in tmux.items():
        by_path[key_of(path)]["tmux"] = panes
    for path, terms in orca.items():
        by_path[key_of(path)]["orca"] = terms
    for c in chats:
        by_path[key_of(c["cwd"] or "(無 worktree)")]["chat"].append(c)

    # Fresh existence check right before reporting; drop sessions whose processes exited.
    alive = set(live_pids())
    for group in by_path.values():
        for rt in ("claude", "codex"):
            group[rt] = [e for e in group[rt] if any(p in alive for p in e["pids"])]
    counts = defaultdict(int)
    lines: list[str] = []
    for key in sorted(by_path):
        group = by_path[key]
        path = shown[key]
        branch, kind = git_info(path)
        lines += [f"# {path}", "", f"Branch: {branch}" + (f"（{kind}）" if kind == "linked worktree" else ""), ""]
        if group["claude"]:
            lines += ["## Claude Code", ""]
            for e in sort_named(group["claude"]):
                live = [p for p in e["pids"] if p in alive]
                if not live:
                    continue
                counts["claude"] += 1
                counts[f"claude_{e['status']}"] += 1
                lines.append(f"- {e.get('name') or '(未命名)'} — {e['status']}")
                lines.append(f"  - session ID: {e['sid'] or '尚未驗證'}")
                if e["sid"] and e["transcript"] and e["transcript"].exists():
                    lines.append(f"  - resume: claude --resume {e['sid']}")
                else:
                    lines.append("  - resume: 無（找不到 transcript，不提供指令）")
                lines.append(f"  - work: {work_hint(e)}")
                notes = [f"PID {', '.join(map(str, live))}"]
                if len(live) > 1:
                    notes.append("多個 process 共用同一 session")
                if e["orca"]:
                    notes.append(f"Orca {', '.join(sorted(e['orca']))}")
                lines += [f"  - note: {'；'.join(notes)}", ""]
        if group["chat"]:
            lines += ["## Orca Agent 對話分頁（Claude）", ""]
            for c in sort_named(group["chat"]):
                counts["orca_chat"] += 1
                lines.append(f"- {c.get('name') or '(未命名)'} — {c.get('state') or '尚未驗證'}")
                lines.append(f"  - session ID: {c['sid']}")
                lines.append(f"  - resume: claude --resume {c['sid']}" if c.get("transcript")
                             else "  - resume: 無（找不到 transcript，不提供指令）")
                lines.append(f"  - work: {work_hint(c)}")
                lines += [f"  - note: 分頁開著、沒有常駐程式；Orca 編號 {c['orca_id']}", ""]
        if group["codex"]:
            lines += ["## Codex", ""]
            for e in sort_named(group["codex"]):
                if not any(p in alive for p in e["pids"]):
                    continue
                counts["codex"] += 1
                if not e["sid"]:
                    orca_bit = f"；Orca {e['orca']}" if e.get("orca") else ""
                    lines += ["- (空 TUI) — empty / not resumable", f"  - note: PID {e['pids'][0]}{orca_bit}", ""]
                    continue
                ok = e.get("rollout") and e["rollout"].exists()
                lines.append(f"- {e.get('name') or '(未命名)'} — {'open' if ok else '尚未驗證'}")
                lines.append(f"  - session ID: {e['sid']}")
                lines.append(f"  - resume: codex resume {e['sid']}" if ok else "  - resume: 無（找不到 rollout）")
                lines.append(f"  - work: {work_hint(e)}")
                note = f"PID {', '.join(map(str, e['pids']))}" + (f"；Orca {e['orca']}" if e.get("orca") else "")
                lines += [f"  - note: {note}", ""]
        if group["tmux"]:
            counts["tmux_panes"] += len(group["tmux"])
            lines += ["## tmux", ""] + [f"- {p}" for p in group["tmux"]] + [""]
        if group["orca"]:
            lines += ["## Orca", ""]
            for t in sorted(group["orca"], key=lambda t: (t.get("title") or "", t["handle"])):
                counts["orca_other"] += 1
                state = "connected" if t.get("connected") else "disconnected"
                lines.append(f"- {t.get('title') or '(無標題)'} — {state}")
                lines.append(f"  - handle: {t['handle']}")
                lines.append(f"  - work: {t.get('agentIdentity') or 'shell'}；{truncate(t.get('preview') or '') or 'empty / not resumable'}")
            lines.append("")

    status_bits = "、".join(f"{k.removeprefix('claude_')} {v}" for k, v in sorted(counts.items()) if k.startswith("claude_"))
    header = [
        f"Snapshot: {datetime.now().astimezone():%Y-%m-%d %H:%M:%S %Z}",
        f"Counts: Claude Code {counts['claude']}（{status_bits}）／Orca Agent 對話分頁 {counts['orca_chat']}／"
        f"Codex {counts['codex']}／tmux pane {counts['tmux_panes']}／其他 Orca terminal {counts['orca_other']}",
        f"Evidence: {PROCESS_EVIDENCE}{win_procs_note}、~/.claude/sessions/<pid>.json＋transcript、"
        + ("Codex 只認 `codex resume <id>` 參數（Windows 讀不到開啟中的 rollout）" if IS_WINDOWS
           else "Codex 開啟中的 rollout fd")
        + "、git metadata、" + orca_note + "、" + chat_note,
        "",
    ]
    risky = [f"{e.get('name') or e['sid']}（{e['status']}）" for e in claude.values() if e["status"] in ("busy", "shell")]
    risky += [f"{c.get('name') or c['sid']}（Orca 對話分頁 working）" for c in chats if c.get("state") == "working"]
    # Codex exposes no busy/idle state, so every live Codex session is flagged conservatively.
    risky += [f"Codex {e.get('name') or e['sid']}（狀態無法判斷）" for e in codex.values()
              if e.get("sid") and any(p in alive for p in e["pids"])]
    footer = ["重開機警告：" + ("、".join(risky) + " 正在執行中，重開會中斷當前 turn／shell 指令，重開後要檢查結果或重跑。" if risky
                              else "目前沒有 busy／shell 的 Claude session，也沒有開著的 Codex session；idle 不代表任務已完成。")]
    if chat_note.startswith(CHAT_MISSED):
        # Never fail the inventory over it, but say the chat tabs were not covered.
        footer.append(f"⚠️ {chat_note}。只盤到有程式在跑的 session" + ("，這類分頁沒存進快照。" if opts.save is not None else "。"))
    if opts.save is not None:
        previous = previous_snapshot()  # read before saving, or the new file would be "previous"
        pending = pending_rows() if previous else []
        records = snapshot_entries(claude, codex) + chat_records(chats, previous[1] if previous else {})
        tabs = {c["sid"]: c["orca_id"] for c in all_chats}
        for r in records:  # a chat tab caught mid-turn: its process row still came from an Orca chat tab
            if r["sid"] in tabs:
                r.update(in_orca=True, orca_chat=tabs[r["sid"]])
        # Skip exactly the sessions just saved as open: one that exited after the first process scan is in
        # neither list otherwise, and the next save would start after it.
        saved_live = {r["sid"] for r in records if r["sid"]}
        # Re-read the process list too: a session started after the first scan and still running is not closed.
        running = saved_live | running_claude_sids() if previous else saved_live
        recovered = closed_since_snapshot(previous[0], running, previous[1]) if previous else []
        carried, gone = carried_records(pending, running | {r["sid"] for r in recovered},
                                        previous[0]) if previous else ([], [])
        # A closed session that Claude Code forked into a newer one is represented by its newest generation.
        kept, replaced = resolve_forks(recovered + carried, running, saved_live)
        recovered = [r for r in kept if r.get("recovered_from") and not r.get("carried_since")]
        carried = [r for r in kept if r.get("carried_since")]
        records += recovered + carried
        saved = save_snapshot(records, Path(opts.save).expanduser() if opts.save else None, started)
        footer.append(f"已存快照：{saved}（{len(records)} 個 session，其中可復原 "
                      f"{sum(r['resumable'] for r in records)} 個）")
        if not chat_note.startswith(CHAT_MISSED):
            footer.append(f"{chat_note}，已存進快照（標 orca_chat）")
        if previous:
            footer.append(f"已關但沒收尾的 session：從對話紀錄補收 {len(recovered)} 個"
                          f"（上次快照 {previous[0]:%Y-%m-%d %H:%M} 之後有使用者訊息、沒下 /session-close）"
                          + ("：" + "、".join(r["name"] or r["sid"][:8] for r in recovered) if recovered else ""))
            footer.append(f"上一份快照裡還沒開回的 session：帶進這份 {len(carried)} 個"
                          "（不想再帶就在勾選頁取消勾選，或在該 session 下 /session-close）")
            if replaced:
                footer.append(f"已分叉成新 session 的舊 session：不收 {len(replaced)} 個，改看最新一代"
                              "（最新一代開著就照開著存、收尾了就都不收、關著沒收尾就只收最新一代）：" + "、".join(
                                  f"{old[:8]}→{'/'.join(n[:8] for n in new)}" for old, new in replaced.items()))
            if gone:
                footer.append(f"對話紀錄檔已不在、不再帶下去的 session：{len(gone)} 個（--resume 接不回）："
                              + "、".join(r.get("name") or r["sid"][:8] for r in gone))
    print("\n".join(header + lines + footer))


if __name__ == "__main__":
    main()

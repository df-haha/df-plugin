"""om-daily-work-log send_coaching_cards 純函式測試（Phase 3 directive contract + bug 修正）。

鎖住四項修正：
1. directive marker 契約（compose/reply 共用，屬下端可搜）
2. render_card_html 用 target_date（去寫死 "5/6"）+ 嵌 marker
3. build_reply_ps 嚴格 email 比對、**無** GetFirst 串錯人 fallback、找不到回 not_found
4. compose 路徑（CreateItem 新信）
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import send_coaching_cards as scc  # noqa: E402


CARD = {
    "yaml": {
        "card_id": "card-abc-123",
        "target_work_date": "2026-06-02",
        "employee": {"name": "A Chen", "email": "a.chen@acme.example", "member_id": "a-chen"},
    },
    "body_md": "## Q1\n問題內容\n- 重點",
}


# --- directive marker 契約 ----------------------------------------------

def test_build_directive_marker_parseable():
    marker = scc.build_directive_marker("card-abc-123", "2026-06-02", "a-chen", "compose")
    m = scc.DIRECTIVE_MARKER_RE.search(marker)
    assert m is not None
    meta = dict(re.findall(r"(\w+)=(\S+)", m.group("meta")))
    assert meta["directive_id"] == "card-abc-123"
    assert meta["target_date"] == "2026-06-02"
    assert meta["employee_id"] == "a-chen"
    assert meta["source"] == "compose"


def test_build_compose_subject():
    subj = scc.build_compose_subject("【每日追蹤】", "A Chen", "2026-06-02")
    assert subj == "【每日追蹤】 A Chen 2026-06-02"


# --- render_card_html ---------------------------------------------------

def test_render_uses_target_date_not_hardcoded():
    html = scc.render_card_html(CARD, CARD["body_md"], "2026-06-02", source="reply")
    assert "2026-06-02" in html
    assert "5/6" not in html               # 去寫死


def test_render_embeds_marker_with_source():
    html = scc.render_card_html(CARD, CARD["body_md"], "2026-06-02", source="compose")
    m = scc.DIRECTIVE_MARKER_RE.search(html)
    assert m is not None
    assert "source=compose" in m.group(0)
    assert "directive_id=card-abc-123" in m.group(0)


# --- build_reply_ps：strict email、無 GetFirst、not_found ----------------

def test_reply_ps_strict_email_no_getfirst():
    ps = scc.build_reply_ps(
        "A Chen", "a.chen@acme.example", "每日工作報告 2026/06/02",
        "Daily Reports", "<b>hi</b>", "", "$reply.Display()", "draft",
    )
    assert "SenderEmailAddress" in ps              # 嚴格 email 比對
    assert "-ieq $email" in ps
    assert "GetFirst()" not in ps                  # 串錯人 fallback 已移除
    assert "not_found" in ps                       # 找不到回 not_found 供轉 compose


def test_reply_ps_honors_custom_folder_and_subject():
    """Codex F2：自訂 report folder / subject 須被嵌入 PS（非預設 tenant 才找得到原日報）。"""
    ps = scc.build_reply_ps(
        "A Chen", "a.chen@acme.example", "Daily Report 2026/06/02",
        "Custom Folder", "<b>hi</b>", "", "$reply.Display()", "draft",
    )
    assert "Custom Folder" in ps
    assert "Daily Report 2026/06/02" in _decoded_b64_literals(ps)   # 主旨以 base64 嵌入
    assert "每日工作報告" not in ps          # 不應殘留中文預設


def test_reply_ps_navigates_configured_account():
    """Codex R2-F3：有 outlook_account → 導覽該帳號 store inbox（非只看 GetDefaultFolder）。"""
    ps = scc.build_reply_ps(
        "A", "a@x.example", "Sub", "Folder", "h", "", "$reply.Display()", "draft",
        outlook_account="boss@acme.example", inbox_name="收件匣",
    )
    assert "boss@acme.example" in ps
    assert "$namespace.Folders.Item($account)" in ps
    assert "GetDefaultFolder(6)" in ps          # 仍保留 fallback


def test_reply_ps_default_account_when_empty():
    ps = scc.build_reply_ps(
        "A", "a@x.example", "Sub", "Folder", "h", "", "$reply.Display()", "draft",
    )
    assert "GetDefaultFolder(6)" in ps


def test_reply_ps_name_fallback_when_no_email():
    """無 email 時退回 EndsWith 精確比對，仍不可用 *name* 子字串。"""
    ps = scc.build_reply_ps(
        "A Chen", "", "每日工作報告 2026/06/02", "Daily Reports",
        "x", "", "$reply.Display()", "draft",
    )
    assert ".EndsWith($name)" in ps
    assert "-like '*" not in ps                    # 不用危險子字串比對


# --- build_compose_ps ---------------------------------------------------

def test_reply_ps_escapes_single_quotes():
    """Codex R3-F3：含單引號的值不破壞 PS 語法（' → '')。"""
    ps = scc.build_reply_ps(
        "O'Connor", "a@x.example", "Sub's", "Fol'der", "h", "", "$reply.Display()", "draft",
        outlook_account="boss@acme.example", inbox_name="收件匣",
    )
    assert "O''Connor" in ps
    # 主旨以 base64 嵌入，PS 端再把 ' 變 ''：Outlook 收到 [Subject] = 'Sub''s'（與修改前相同）
    assert "Sub's" in _decoded_b64_literals(ps)
    assert _SUBJECT_FILTER_LINE in ps
    assert "Fol''der" in ps


def test_reply_ps_resolves_exchange_smtp():
    """Codex R3-F1：Exchange legacyDN → 多解 PrimarySmtpAddress 再比。"""
    ps = scc.build_reply_ps(
        "A", "a@x.example", "S", "F", "h", "", "$reply.Display()", "draft",
    )
    assert "GetExchangeUser().PrimarySmtpAddress" in ps
    assert "SenderEmailType" in ps


def test_compose_ps_escapes_single_quotes():
    """Codex R3-F3：compose 的 email/subject 含單引號也不破壞。"""
    ps = scc.build_compose_ps(
        "o'brien@x.example", "Today's Follow-up", "h", "", "$mail.Display()", "draft",
    )
    assert "o''brien@x.example" in ps
    assert "Today''s Follow-up" in ps


def test_resolve_report_subject_placeholders():
    """Codex R3-F2：{date}=ISO、{date_slash}=slash，兩種日期格式都精確。"""
    assert scc.resolve_report_subject("Daily Report {date}", "2026-06-02") == "Daily Report 2026-06-02"
    assert scc.resolve_report_subject("每日工作報告 {date_slash}", "2026-06-02") == "每日工作報告 2026/06/02"
    assert scc.resolve_report_subject(None, "2026-06-02") is None


def test_compose_ps_creates_new_mail():
    ps = scc.build_compose_ps(
        "a.chen@acme.example", "【每日追蹤】 A Chen 2026-06-02",
        "<b>hi</b>", "", "$mail.Display()", "draft",
    )
    assert "CreateItem(0)" in ps                   # olMailItem 新信
    assert "$mail.To = 'a.chen@acme.example'" in ps
    assert "$mail.Subject = '【每日追蹤】 A Chen 2026-06-02'" in ps


def test_compose_ps_sets_send_using_account():
    """Codex R4-F3：有 account → 設 SendUsingAccount（多帳號從正確信箱寄）。"""
    ps = scc.build_compose_ps(
        "a@x.example", "S", "h", "", "$mail.Send()", "sent",
        outlook_account="boss@acme.example",
    )
    assert "SendUsingAccount" in ps
    assert "boss@acme.example" in ps


def test_compose_ps_account_guarded_when_empty():
    ps = scc.build_compose_ps("a@x.example", "S", "h", "", "$mail.Display()", "draft")
    assert "$account = ''" in ps   # 空 account → if guard 不誤設


# --- HTML 內文不得被 PowerShell 展開或提早結束 -------------------------
# 舊寫法把 HTML 塞進雙引號 here-string（@" … "@）：$1,200 / $name 被當變數展開，
# 行首 "@ 會提早結束字串。內文須以 PS 不解讀的形式嵌入，且還原後逐字相同。

_B64_LITERAL_RE = re.compile(r"FromBase64String\('([A-Za-z0-9+/=]*)'\)")
_BODY_B64_RE = re.compile(r"\$body = [^\n]*FromBase64String\('([A-Za-z0-9+/=]*)'\)")
_SUBJECT_FILTER_LINE = "$filter = \"[Subject] = '\" + $subjectText.Replace(\"'\", \"''\") + \"'\""


def _decoded_b64_literals(ps: str) -> list[str]:
    return [base64.b64decode(x).decode("utf-8") for x in _B64_LITERAL_RE.findall(ps)]

TRICKY_BODIES = {
    "dollar_amount": "<p>本月獎金 $1,200，另補 $300.50</p>",
    "dollar_var": "<p>請 $name 確認 $zzSentinel 與 $env:USERNAME</p>",
    "subexpression": "<p>時間 $(Get-Date) 與 ${x} 與 $($a + 1)</p>",
    "terminator_double": '<p>前一行</p>\n"@\n<p>後一行 $zzSentinel</p>',
    "terminator_single": "<p>前一行</p>\n'@\n<p>後一行</p>",
    "terminator_curly": "<p>前</p>\n”@\n’@\n<p>後</p>",
    "quotes_backtick_cjk": (
        "<p style=\"color: #333;\">它's `code` 與 ``雙反引號`` "
        "「中文」‘彎單引號’“彎雙引號” 🙂</p>"
    ),
}


def _build(kind: str, html_body: str) -> str:
    if kind == "reply":
        return scc.build_reply_ps(
            "A Chen", "a.chen@acme.example", "每日工作報告 2026/06/02",
            "Daily Reports", html_body, "", "$reply.Display()", "draft",
        )
    return scc.build_compose_ps(
        "a.chen@acme.example", "【每日追蹤】 A Chen 2026-06-02",
        html_body, "", "$mail.Display()", "draft",
    )


@pytest.mark.parametrize("kind", ["reply", "compose"])
@pytest.mark.parametrize("body_key", sorted(TRICKY_BODIES))
def test_ps_html_body_roundtrips_exactly(kind: str, body_key: str) -> None:
    """內文以 base64 嵌入：解回來與原文逐字相同。"""
    html_body = TRICKY_BODIES[body_key]
    ps = _build(kind, html_body)
    literals = _BODY_B64_RE.findall(ps)
    assert len(literals) == 1, "內文應以單一 base64 字面值嵌入"
    assert base64.b64decode(literals[0]).decode("utf-8") == html_body


@pytest.mark.parametrize("kind", ["reply", "compose"])
@pytest.mark.parametrize("body_key", sorted(TRICKY_BODIES))
def test_ps_html_body_not_in_expandable_position(kind: str, body_key: str) -> None:
    """內文原文不可出現在 PS 腳本裡，也不可再用 here-string。"""
    ps = _build(kind, TRICKY_BODIES[body_key])
    assert '@"' not in ps and "@'" not in ps
    for token in ("$zzSentinel", "$1,200", "$(Get-Date)", "${x}"):
        assert token not in ps


def test_open_compose_requires_email():
    """缺 email 不可開新信（防寄到空地址）。"""
    res = scc.open_compose_draft("", "subj", "<b>x</b>", None, False)
    assert res["status"] == "failed"
    assert "email" in res["error"]


# --- 腳本太長：送出前擋下，不呼叫 PowerShell ------------------------------
# 整段腳本當命令列參數傳給 powershell.exe，Windows 命令列上限約 32,767 字元；
# 超過時 subprocess 只丟看不懂的系統錯誤，要改成白話訊息。

def _forbid_subprocess(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def fake_run(*args, **kwargs):
        calls.append(args)
        raise AssertionError("腳本太長時不應呼叫 PowerShell")

    monkeypatch.setattr(scc.subprocess, "run", fake_run)
    return calls


@pytest.mark.parametrize("kind", ["reply", "compose"])
def test_too_long_script_fails_without_calling_powershell(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    calls = _forbid_subprocess(monkeypatch)
    huge_body = "<p>" + "很長的內文" * 6000 + "</p>"
    if kind == "reply":
        res = scc.open_reply_draft(
            "A Chen", "a.chen@acme.example", "2026-06-02", huge_body, None,
        )
    else:
        res = scc.open_compose_draft("a.chen@acme.example", "S", huge_body, None)
    assert calls == []
    assert res["status"] == "failed"
    assert set(res) == {"status", "error"}
    m = re.search(r"目前命令列長度 ([\d,]+) 字元", res["error"])
    assert m is not None
    assert int(m.group(1).replace(",", "")) > scc.MAX_PS_COMMAND_CHARS
    assert f"{scc.MAX_PS_COMMAND_CHARS:,}" in res["error"]
    assert "太長" in res["error"]


def test_normal_script_still_calls_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    class Done:
        stdout = '{"status":"draft","entry_id":"E","conversation_id":""}'
        stderr = ""

    calls: list = []
    monkeypatch.setattr(scc.subprocess, "run", lambda *a, **k: calls.append(a) or Done())
    res = scc.open_compose_draft("a.chen@acme.example", "S", "<p>短內文</p>", None)
    assert len(calls) == 1
    assert res["status"] == "draft"


# --- 主旨進 Outlook 篩選條件：PowerShell 不展開、不壞語法 ----------------
# 舊寫法把主旨塞進 PS 雙引號字串：$name / $(...) 被展開，" 提早結束字串。
# 主旨改以 base64 嵌入，PS 端還原後依 Microsoft 文件把 ' 變 ''（Restrict 單引號值的跳脫）。
# 彎引號也要測：PowerShell 把 ‘ ’ ‚ ‛ 當單引號、“ ” „ 當雙引號。

TRICKY_SUBJECTS = {
    "dollar_var": "每日工作報告 $zzSentinel",
    "subexpression": "每日工作報告 $(Get-Date)",
    "double_quote": '每日工作報告 "重要" 2026/06/02',
    "single_quote": "Today's 每日工作報告",
    "curly_quotes": "Today’s ‘彎單’ “彎雙” a‚b‛c„d",
    "mixed": "它's \"$zzSentinel\" $(Get-Date) 中文",
}


@pytest.mark.parametrize("subj_key", sorted(TRICKY_SUBJECTS))
def test_reply_subject_embedded_as_base64(subj_key: str) -> None:
    subject = TRICKY_SUBJECTS[subj_key]
    ps = scc.build_reply_ps(
        "A Chen", "a.chen@acme.example", subject, "Daily Reports",
        "<b>hi</b>", "", "$reply.Display()", "draft",
    )
    assert subject in _decoded_b64_literals(ps)
    assert _SUBJECT_FILTER_LINE in ps
    assert subject not in ps
    for token in ("$zzSentinel", "$(Get-Date)", "’", "“", "‚"):
        assert token not in ps


# --- 寄出後寫回卡片檔 ------------------------------------------------------
# 舊寫法切內文時取 split("```\n", 2)[2]，一般卡只切得出 2 段 → IndexError；
# 信已寄出才當掉、檔案沒寫回，重跑就同一封信寄兩次。寫回只能改 yaml，內文與其他文字逐字不變。

_FRONT = "---\ntarget_work_date: 2026-06-02\nfile_type: runtime_cards\n---\n"


def _card_yaml(card_id: str, name: str, extra: str = "") -> str:
    return (
        "```yaml\n"
        "# Card\n"
        f"card_id: {card_id}\n"
        "card_version: 1\n"
        "target_work_date: 2026-06-02\n"
        "employee:\n"
        f"  name: {name}\n"
        f"  email: {name.lower()}@acme.example\n"
        f"review_status: draft\n{extra}"
        "sent_at: null\n"
        "```\n"
    )


BUNDLES = {
    "plain_bodies": (
        _FRONT + "\n# 標題\n\n> 前言\n\n---\n\n"
        + _card_yaml("c-1", "Alpha") + "\n## 卡 1 — Alpha\n\n- 第一點\n\n---\n\n"
        + _card_yaml("c-2", "Beta") + "\n## 卡 2 — Beta\n\n#### Q1. 題目\n內容\n"
    ),
    "fenced_bodies": (
        _FRONT + "\n前言文字\n\n"
        + _card_yaml("c-1", "Alpha")
        + "\n圍欄前的內文\n\n```python\nprint('x')\n```\n\n圍欄後\n\n```\nbare fence\n```\n\n"
        + _card_yaml("c-2", "Beta")
        + "\n```text\n只有圍欄\n```\n"
        + _card_yaml("c-3", "Gamma") + "\n第三張\n"
    ),
    "empty_body_and_blank_lines": (
        _FRONT
        + _card_yaml("c-1", "Alpha") + "\n\n\n"
        + _card_yaml("c-2", "Beta") + "\n\n\n\n## 卡 2\n\n\n\n"
        + _card_yaml("c-3", "Gamma") + "\n"
    ),
    "no_frontmatter_no_trailing_newline": (
        "沒有前置資料的檔\n\n"
        + _card_yaml("c-1", "Alpha") + "\n內文一\n\n"
        + _card_yaml("c-2", "Beta") + "\n內文二，結尾沒有換行"
    ),
}


def _skeleton(text: str) -> str:
    """把每個卡片 yaml 區塊的內容換成佔位字，剩下的就是「不該被改」的部分。"""
    return re.sub(r"(?ms)^```yaml\n.*?\n```\n", "```yaml\n<YAML>\n```\n", text)


def _card_yamls(text: str) -> list[dict]:
    _, cards = scc.parse_bundle_text(text)
    return [c["yaml"] for c in cards]


@pytest.mark.parametrize("key", sorted(BUNDLES))
def test_update_card_only_touches_that_yaml(key: str) -> None:
    text = BUNDLES[key]
    before = _card_yamls(text)
    for idx in range(len(before)):
        new_text = scc.update_card_in_bundle(
            text, idx, before[idx]["card_id"], {"review_status": "sent", "review_message_id": f"E{idx}"}
        )
        assert _skeleton(new_text) == _skeleton(text)
        after = _card_yamls(new_text)
        assert len(after) == len(before)
        for j, (b, a) in enumerate(zip(before, after)):
            if j == idx:
                assert a == {**b, "review_status": "sent", "review_message_id": f"E{idx}"}
            else:
                assert a == b


@pytest.mark.parametrize("key", sorted(BUNDLES))
def test_update_cards_in_sequence_keeps_positions_right(key: str) -> None:
    """前一張卡寫回後全文長度變了，後一張卡仍要改到對的位置。"""
    text = BUNDLES[key]
    ids = [y["card_id"] for y in _card_yamls(text)]
    new_text = text
    for idx, cid in enumerate(ids):
        new_text = scc.update_card_in_bundle(
            new_text, idx, cid,
            {"review_status": "sent", "review_message_id": "很長的訊息編號" * (idx + 3)},
        )
    assert _skeleton(new_text) == _skeleton(text)
    after = _card_yamls(new_text)
    assert [y["card_id"] for y in after] == ids
    assert all(y["review_status"] == "sent" for y in after)
    assert [y["review_message_id"] for y in after] == [
        "很長的訊息編號" * (i + 3) for i in range(len(ids))
    ]


def test_update_card_refuses_when_card_id_does_not_match() -> None:
    with pytest.raises(ValueError):
        scc.update_card_in_bundle(BUNDLES["plain_bodies"], 1, "c-1", {"review_status": "sent"})


def test_update_card_does_not_mutate_inputs() -> None:
    fields = {"review_status": "sent"}
    scc.update_card_in_bundle(BUNDLES["plain_bodies"], 0, "c-1", fields)
    assert fields == {"review_status": "sent"}


# --- 走 main()：假的 PowerShell 回 sent／draft --------------------------------

class _FakePS:
    def __init__(self, status: str) -> None:
        self.status = status
        self.ps_calls: list[str] = []

    def __call__(self, args, *a, **k):
        class R:
            stdout = ""
            stderr = ""
        r = R()
        if args[0] == "wslpath":
            r.stdout = "C:\\fake\\slice.md\n"
            return r
        assert args[0] == "powershell.exe"
        self.ps_calls.append(args[-1])
        n = len(self.ps_calls)
        r.stdout = json.dumps({"status": self.status, "entry_id": f"ENTRY{n}", "conversation_id": f"CONV{n}"})
        return r


def _run_main(monkeypatch: pytest.MonkeyPatch, md: Path, fake: _FakePS, *flags: str) -> None:
    monkeypatch.setattr(scc.subprocess, "run", fake)
    monkeypatch.setattr(sys, "argv", ["send_coaching_cards.py", str(md), *flags])
    scc.main()


@pytest.mark.parametrize("key", sorted(BUNDLES))
@pytest.mark.parametrize("mode", ["reply", "compose"])
def test_main_auto_send_writes_back_every_card(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str, mode: str
) -> None:
    text = BUNDLES[key]
    md = tmp_path / "team_coaching_cards_2026-06-02.md"
    md.write_text(text, encoding="utf-8")
    fake = _FakePS("sent")
    date_flags = () if text.startswith("---\n") else ("--target-date", "2026-06-02")
    _run_main(monkeypatch, md, fake, "--auto-send", "--mode", mode, *date_flags)

    n = len(_card_yamls(text))
    assert len(fake.ps_calls) == n
    new_text = md.read_text(encoding="utf-8")
    assert _skeleton(new_text) == _skeleton(text)
    after = _card_yamls(new_text)
    assert [y["review_status"] for y in after] == ["sent"] * n
    assert [y["review_message_id"] for y in after] == [f"ENTRY{i + 1}" for i in range(n)]
    assert all(y["sent_at"] for y in after)
    assert not list(tmp_path.glob("*.tmp")) and not list(tmp_path.glob(".*.tmp"))


def test_main_rerun_does_not_send_same_card_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    md = tmp_path / "team_coaching_cards_2026-06-02.md"
    md.write_text(BUNDLES["fenced_bodies"], encoding="utf-8")
    fake = _FakePS("sent")
    _run_main(monkeypatch, md, fake, "--auto-send")
    first = md.read_text(encoding="utf-8")
    assert len(fake.ps_calls) == 3

    _run_main(monkeypatch, md, fake, "--auto-send")
    assert len(fake.ps_calls) == 3, "已寄出的卡重跑時不可再呼叫 PowerShell"
    assert md.read_text(encoding="utf-8") == first


def test_main_draft_writes_draft_status(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    md = tmp_path / "team_coaching_cards_2026-06-02.md"
    md.write_text(BUNDLES["plain_bodies"], encoding="utf-8")
    fake = _FakePS("draft")
    _run_main(monkeypatch, md, fake)
    after = _card_yamls(md.read_text(encoding="utf-8"))
    assert [y["review_status"] for y in after] == ["draft", "draft"]
    assert [y["sent_at"] for y in after] == [None, None]
    assert [y["review_message_id"] for y in after] == ["ENTRY1", "ENTRY2"]


def test_main_writes_file_after_each_card(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """第二張卡寄送時，第一張卡的結果必須已經在磁碟上。"""
    md = tmp_path / "team_coaching_cards_2026-06-02.md"
    md.write_text(BUNDLES["plain_bodies"], encoding="utf-8")
    fake = _FakePS("sent")
    seen: list[list[str]] = []
    inner = fake.__call__

    def spy(args, *a, **k):
        if args[0] == "powershell.exe":
            seen.append([y["review_status"] for y in _card_yamls(md.read_text(encoding="utf-8"))])
        return inner(args, *a, **k)

    _run_main(monkeypatch, md, spy, "--auto-send")
    assert seen == [["draft", "draft"], ["sent", "draft"]]


def test_main_stops_and_warns_when_writeback_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    md = tmp_path / "team_coaching_cards_2026-06-02.md"
    md.write_text(BUNDLES["plain_bodies"], encoding="utf-8")
    fake = _FakePS("sent")

    def broken_replace(self, target):
        raise OSError("磁碟寫不進去")

    monkeypatch.setattr(Path, "replace", broken_replace)
    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch, md, fake, "--auto-send")
    assert exc.value.code not in (0, None)
    assert len(fake.ps_calls) == 1, "寫回失敗後不可繼續處理後面的卡"
    err = capsys.readouterr().err
    assert "已寄出" in err and "沒記錄到檔案" in err and "重跑前" in err
    assert md.read_text(encoding="utf-8") == BUNDLES["plain_bodies"]
    assert not list(tmp_path.glob("*.tmp")) and not list(tmp_path.glob(".*.tmp"))


# --- 命令列長度：量 Windows 實際會收到的長度 -----------------------------------
# 實測（WSL 呼叫 powershell.exe，印 [Environment]::CommandLine.Length）：
# 長度 = UTF-16 單位數 + 前綴 "powershell.exe -NoProfile -Command " 與外層引號（37）
#        + 每個雙引號多 1 + 緊接雙引號前的反斜線加倍；32,766 可執行、32,767 被拒。

def _script_with_cmdline_len(total: int, filler: str) -> str:
    head, tail = "$x = '", "'"
    base = scc.windows_command_line_length(head + tail)
    unit = scc.windows_command_line_length(head + filler + tail) - base
    n = (total - base) // unit
    s = head + filler * n + tail
    s = head + filler * n + "a" * (total - scc.windows_command_line_length(s)) + tail
    assert scc.windows_command_line_length(s) == total
    return s


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("$x = 'abc'", 10 + 37),
        ("$x = '" + '"' * 10 + "'", 17 + 37 + 10),
        ("$x = '" + "🙂" * 10 + "'", 7 + 20 + 37),
        ("$x = '" + "\\" * 10 + "'", 17 + 37),
        ("$x = '\\\\\\\"'", 11 + 37 + 1 + 3),
    ],
)
def test_windows_command_line_length_matches_measured(script: str, expected: int) -> None:
    assert scc.windows_command_line_length(script) == expected


def test_limit_is_windows_limit() -> None:
    assert scc.MAX_PS_COMMAND_CHARS == 32_766


@pytest.mark.parametrize("filler", ["a", '"', "🙂", "中"])
def test_length_boundary(monkeypatch: pytest.MonkeyPatch, filler: str) -> None:
    calls: list = []

    class Done:
        stdout = '{"status":"draft"}'
        stderr = ""

    monkeypatch.setattr(scc.subprocess, "run", lambda *a, **k: calls.append(a) or Done())
    assert scc._run_ps(_script_with_cmdline_len(32_766, filler))["status"] == "draft"
    assert len(calls) == 1
    res = scc._run_ps(_script_with_cmdline_len(32_767, filler))
    assert res["status"] == "failed" and "太長" in res["error"]
    assert len(calls) == 1


def test_reviewer_case_30000_chars_with_quotes_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _forbid_subprocess(monkeypatch)
    script = "$x = '" + '"' * 2_730 + "a" * (30_000 - 2_730 - 7) + "'"
    assert len(script) == 30_000
    assert scc._run_ps(script)["status"] == "failed"
    assert calls == []


# --- 主旨篩選：腳本裡用到的變數都要先定義 --------------------------------------

_PS_AUTOMATIC = {"_", "true", "false", "null"}


def _undefined_ps_vars(ps: str) -> set[str]:
    used = set(re.findall(r"\$([A-Za-z_]\w*)", ps))
    assigned = set(re.findall(r"\$([A-Za-z_]\w*)\s*=(?!=)", ps))
    assigned |= set(re.findall(r"foreach\s*\(\s*\$([A-Za-z_]\w*)\s+in\b", ps))
    return used - assigned - _PS_AUTOMATIC


@pytest.mark.parametrize("kind", ["reply", "compose"])
def test_ps_has_no_undefined_variables(kind: str) -> None:
    assert _undefined_ps_vars(_build(kind, "<p>x</p>")) == set()


def test_undefined_var_check_catches_renamed_subject_var() -> None:
    ps = _build("reply", "<p>x</p>").replace("$subjectText.Replace", "$subjectTxt.Replace")
    assert _undefined_ps_vars(ps) == {"subjectTxt"}


@pytest.mark.skipif(shutil.which("powershell.exe") is None, reason="需要 powershell.exe")
def test_subject_filter_runs_in_powershell() -> None:
    subject = TRICKY_SUBJECTS["mixed"] + " Today's"
    script = scc._ps_subject_filter_lines(subject) + "\nWrite-Output $filter"
    expected = "[Subject] = '" + subject.replace("'", "''") + "'"
    out = ""
    for _ in range(3):  # WSL 呼叫 Windows 偶爾逾時，重試
        try:
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command",
                 "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n" + script],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        out = r.stdout.strip()
        if out:
            break
    if not out:
        pytest.skip("powershell.exe 沒有回應（WSL 呼叫 Windows 逾時，或這個環境不能執行它）")
    assert out == expected


def test_main_keeps_text_added_to_file_while_sending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """寄送期間有人往卡片檔加字：寫回時從磁碟重讀，不拿舊內容蓋掉。"""
    md = tmp_path / "team_coaching_cards_2026-06-02.md"
    md.write_text(BUNDLES["plain_bodies"], encoding="utf-8")
    fake = _FakePS("sent")
    inner = fake.__call__
    added = "\n\n外部在寄送期間加的一段字\n"

    def editing_ps(args, *a, **k):
        if args[0] == "powershell.exe" and not fake.ps_calls:
            md.write_text(md.read_text(encoding="utf-8") + added, encoding="utf-8")
        return inner(args, *a, **k)

    _run_main(monkeypatch, md, editing_ps, "--auto-send")
    new_text = md.read_text(encoding="utf-8")
    assert new_text.endswith(added)
    assert _skeleton(new_text) == _skeleton(BUNDLES["plain_bodies"] + added)
    assert [y["review_status"] for y in _card_yamls(new_text)] == ["sent", "sent"]


def test_main_stops_when_card_removed_from_file_while_sending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """寄送期間卡片被從檔案刪掉：不把它寫回來，停下並告知信已寄出。"""
    md = tmp_path / "team_coaching_cards_2026-06-02.md"
    md.write_text(BUNDLES["plain_bodies"], encoding="utf-8")
    fake = _FakePS("sent")
    inner = fake.__call__
    without_first = _FRONT + _card_yaml("c-2", "Beta") + "\n## 卡 2 — Beta\n"

    def deleting_ps(args, *a, **k):
        if args[0] == "powershell.exe" and not fake.ps_calls:
            md.write_text(without_first, encoding="utf-8")
        return inner(args, *a, **k)

    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch, md, deleting_ps, "--auto-send")
    assert exc.value.code == 3
    assert len(fake.ps_calls) == 1
    assert md.read_text(encoding="utf-8") == without_first
    assert "沒記錄到檔案" in capsys.readouterr().err


def test_main_writes_back_when_powershell_returns_null_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PowerShell 回 sent 但 entry_id／conversation_id 是 null：仍要寫回，不可在寫回前當掉。"""
    md = tmp_path / "team_coaching_cards_2026-06-02.md"
    md.write_text(BUNDLES["plain_bodies"], encoding="utf-8")
    calls: list[str] = []

    class R:
        stdout = ""
        stderr = ""

    def fake(args, *a, **k):
        r = R()
        if args[0] == "wslpath":
            r.stdout = "C:\\fake.md"
            return r
        calls.append(args[-1])
        r.stdout = json.dumps({"status": "sent", "entry_id": None, "conversation_id": None})
        return r

    _run_main(monkeypatch, md, fake, "--auto-send")
    assert len(calls) == 2
    after = _card_yamls(md.read_text(encoding="utf-8"))
    assert [y["review_status"] for y in after] == ["sent", "sent"]
    _run_main(monkeypatch, md, fake, "--auto-send")
    assert len(calls) == 2

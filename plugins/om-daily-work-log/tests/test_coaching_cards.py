"""om-daily-work-log send_coaching_cards 純函式測試（Phase 3 directive contract + bug 修正）。

鎖住四項修正：
1. directive marker 契約（compose/reply 共用，屬下端可搜）
2. render_card_html 用 target_date（去寫死 "5/6"）+ 嵌 marker
3. build_reply_ps 嚴格 email 比對、**無** GetFirst 串錯人 fallback、找不到回 not_found
4. compose 路徑（CreateItem 新信）
"""

from __future__ import annotations

import base64
import re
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
    m = re.search(r"目前腳本長度 ([\d,]+) 字元", res["error"])
    assert m is not None
    assert int(m.group(1).replace(",", "")) > scc.MAX_PS_COMMAND_CHARS
    assert f"{scc.MAX_PS_COMMAND_CHARS:,}" in res["error"]
    assert "太長" in res["error"]


def test_length_limit_leaves_margin_below_windows_limit() -> None:
    assert scc.MAX_PS_COMMAND_CHARS < 32_767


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

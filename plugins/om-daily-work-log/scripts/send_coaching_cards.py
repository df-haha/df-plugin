#!/usr/bin/env python3
"""
send_coaching_cards.py — 主管端：reply 屬下原日報寄出澄清問題卡

讀取 daily_proposal/team_coaching_cards_{date}.md（multi-document YAML + markdown），
切分成 N 張卡片，對每張卡：
  1. 找對應屬下的 previous-workday 日報郵件（在「每日工作報告」資料夾）
  2. 用 Outlook COM 開 Reply 草稿（thread 自動串）
  3. body 帶該卡片內容（HTML 渲染）
  4. 附件帶該卡片的 .md 切片
  5. 把 EntryID + ConversationID 寫回 bundle md 的卡片 frontmatter

預設模式：reply + 開草稿（不自動發送）。
旗標：
  --mode reply | compose       (預設 reply；fallback compose 開新郵件)
  --auto-send                  (直接發送，不開草稿；預設開草稿)
  --target-date YYYY-MM-DD     (指定 previous-workday；預設從 bundle md target_work_date 取)
  --dry-run                    (只 parse + print，不開 Outlook)

Usage:
  python3 send_coaching_cards.py daily_proposal/team_coaching_cards_2026-05-06.md
  python3 send_coaching_cards.py team_coaching_cards_2026-05-06.md --dry-run
  python3 send_coaching_cards.py team_coaching_cards_2026-05-06.md --mode compose --auto-send
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    import yaml
except ImportError:
    print("[ERROR] 缺 PyYAML：pip install PyYAML", file=sys.stderr)
    sys.exit(1)


CARD_YAML_BLOCK = re.compile(
    r"^```yaml\n(?P<yaml>.*?)\n```\n+(?P<body>.*?)(?=^```yaml\n|\Z)",
    re.DOTALL | re.MULTILINE,
)
TPE = timezone(timedelta(hours=8))

# 整段 PS 腳本以命令列參數傳給 powershell.exe；Windows 命令列上限 32,767 個 UTF-16 單位（含結尾 null）。
# 比的是整條命令列（見 windows_command_line_length），不是腳本字數。
MAX_PS_COMMAND_CHARS = 32_766
PS_COMMAND_PREFIX = ["powershell.exe", "-NoProfile", "-Command"]

# --- directive 契約（主管端寫、屬下端讀的共享協定）------------------------
# subject_prefix 可由 cockpit config 經 --subject-prefix 覆寫；marker 為語言中性 HTML 註解。
DEFAULT_SUBJECT_PREFIX = "【每日追蹤】"
DIRECTIVE_MARKER_RE = re.compile(
    r"<!--\s*OM_DIRECTIVE\s+(?P<meta>[^>]+?)-->", re.DOTALL
)


def build_directive_marker(directive_id: str, target_date: str, employee_id: str, source: str) -> str:
    """組 directive anchor（屬下端用 subject 前綴/此 marker 搜當日催辦信）。

    source: "reply"（接屬下原日報）| "compose"（找不到原日報時開新信）。
    """
    return (
        f"<!-- OM_DIRECTIVE directive_id={directive_id} target_date={target_date} "
        f"employee_id={employee_id} source={source} -->"
    )


def build_compose_subject(subject_prefix: str, name: str, target_date: str) -> str:
    """compose 模式新信主旨：前綴 + 屬下名 + 目標日期。"""
    return f"{subject_prefix} {name} {target_date}"


def parse_bundle(md_path: Path) -> tuple[dict, list[dict], str]:
    """讀檔後交給 parse_bundle_text。回傳 (bundle_meta, cards[], full_text)。"""
    text = md_path.read_text(encoding="utf-8")
    bundle_meta, cards = parse_bundle_text(text)
    return bundle_meta, cards, text


def parse_bundle_text(text: str) -> tuple[dict, list[dict]]:
    """切 bundle 全文：抽 bundle frontmatter + 每張卡 (yaml + body)。

    cards[i] = {"yaml": dict, "body_md": str, "yaml_block_start": int, "yaml_block_end": int,
                "yaml_start": int, "yaml_end": int}
    位移都以傳入的 text 為準；yaml_start/yaml_end 只框住 ```yaml 與 ``` 之間的 yaml 內容。
    """
    # 抽 bundle frontmatter（檔頭 --- ... ---）
    m = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    bundle_meta: dict = {}
    offset = 0
    if m:
        bundle_meta = yaml.safe_load(m.group(1)) or {}
        offset = m.end()
    body_after_bundle = text[offset:]

    cards = []
    # 在剩餘文字找所有 ```yaml ... ``` block
    for match in CARD_YAML_BLOCK.finditer(body_after_bundle):
        yaml_text = match.group("yaml")
        try:
            card_yaml = yaml.safe_load(yaml_text) or {}
        except yaml.YAMLError as e:
            print(f"[WARN] 跳過 yaml 解析失敗的卡片：{e}", file=sys.stderr)
            continue
        if not isinstance(card_yaml, dict) or "card_id" not in card_yaml:
            continue
        cards.append(
            {
                "yaml": card_yaml,
                "body_md": match.group("body").strip(),
                "yaml_block_start": match.start() + offset,
                "yaml_block_end": match.end() + offset,
                "yaml_start": match.start("yaml") + offset,
                "yaml_end": match.end("yaml") + offset,
            }
        )
    return bundle_meta, cards


def previous_workday(date_str: str) -> str:
    """簡化版：往前 1 天（週末/連假需手動指定）。"""
    d = datetime.strptime(date_str, "%Y-%m-%d")
    return (d - timedelta(days=1)).strftime("%Y-%m-%d")


def resolve_report_subject(template: str | None, iso_date: str) -> str | None:
    """把 reply 主旨模板的日期佔位換掉：{date}=ISO 原樣、{date_slash}=YYYY/MM/DD。

    並存兩種佔位符讓 ISO 主旨與 slash 主旨團隊都能精確比對（Outlook Restrict 是 exact match）。
    """
    if not template:
        return None
    return (
        template.replace("{date_slash}", iso_date.replace("-", "/")).replace("{date}", iso_date)
    )


def render_card_html(card: dict, body_md: str, target_date: str, source: str = "reply") -> str:
    """把單張卡的 markdown body 轉 HTML，並嵌入 directive marker。

    target_date：屬下日報的目標日期（取代原寫死的 "5/6"）。
    source：reply | compose，寫入 directive marker 供屬下端辨識。
    """
    yaml_data = card["yaml"]
    employee = yaml_data.get("employee", {})
    name = employee.get("name", "屬下")
    employee_id = (
        employee.get("employee_id") or employee.get("id") or employee.get("member_id") or name
    )
    directive_id = yaml_data.get("card_id", "N/A")
    marker = build_directive_marker(directive_id, target_date, str(employee_id), source)

    # 簡單 markdown → HTML（H2/H3/H4 + bullet + paragraph）
    html_lines = [
        marker,  # directive anchor（HTML 註解，屬下端據此搜當日催辦信）
        '<div style="font-family: \'Microsoft JhengHei\', sans-serif; font-size: 14px; '
        'color: #333; line-height: 1.7; max-width: 720px;">',
        f"<p>{name} 您好，</p>",
        f'<p>看了您 {target_date} 的日報，整理幾個想了解的點。請用 Claude Code（CC）查 git/spec/tasks '
        "後組織回覆，明日日報附上即可。</p>",
        '<hr style="border: 0; border-top: 1px solid #ddd; margin: 16px 0;">',
    ]

    in_ul = False
    for line in body_md.split("\n"):
        s = line.strip()
        if not s:
            if in_ul:
                html_lines.append("</ul>")
                in_ul = False
            continue
        if s.startswith("## "):
            if in_ul:
                html_lines.append("</ul>")
                in_ul = False
            html_lines.append(
                f'<h2 style="color: #2E7D32; border-left: 4px solid #2E7D32; '
                f'padding-left: 10px;">{s[3:]}</h2>'
            )
        elif s.startswith("### "):
            if in_ul:
                html_lines.append("</ul>")
                in_ul = False
            html_lines.append(
                f'<h3 style="color: #1565C0; margin-top: 16px;">{s[4:]}</h3>'
            )
        elif s.startswith("#### "):
            if in_ul:
                html_lines.append("</ul>")
                in_ul = False
            html_lines.append(
                f'<h4 style="color: #6A1B9A; margin-top: 12px;">{s[5:]}</h4>'
            )
        elif s.startswith("- ") or s.startswith("* "):
            if not in_ul:
                html_lines.append("<ul>")
                in_ul = True
            item = s[2:]
            item = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", item)
            item = re.sub(r"`([^`]+)`", r"<code>\1</code>", item)
            html_lines.append(f"  <li>{item}</li>")
        else:
            if in_ul:
                html_lines.append("</ul>")
                in_ul = False
            paragraph = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
            paragraph = re.sub(r"`([^`]+)`", r"<code>\1</code>", paragraph)
            html_lines.append(f"<p>{paragraph}</p>")
    if in_ul:
        html_lines.append("</ul>")

    html_lines.extend(
        [
            '<hr style="border: 0; border-top: 1px solid #ddd; margin: 16px 0;">',
            '<p style="color: #666; font-size: 12px;">'
            "此卡片由 om-daily-work-log plugin 產生。"
            f"card_id: <code>{yaml_data.get('card_id', 'N/A')}</code>"
            "</p>",
            "</div>",
        ]
    )
    return "\n".join(html_lines)


def write_card_md_slice(card: dict, body_md: str, out_dir: Path) -> Path:
    """把單張卡 dump 成獨立 .md 檔（給附件用）。"""
    yaml_data = card["yaml"]
    employee = yaml_data.get("employee", {})
    name = employee.get("name", "card")
    target_date = yaml_data.get("target_work_date", "unknown")
    out_path = out_dir / f"coaching_card_{name}_{target_date}.md"
    content = (
        "---\n"
        + yaml.safe_dump(yaml_data, allow_unicode=True, sort_keys=False)
        + "---\n\n"
        + body_md
        + "\n"
    )
    out_path.write_text(content, encoding="utf-8")
    return out_path


def to_windows_path(posix_path: Path) -> str:
    abs_path = str(posix_path.resolve())
    try:
        result = subprocess.run(
            ["wslpath", "-w", abs_path],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return abs_path


def _psq(value: str) -> str:
    """PowerShell 單引號字串內值的跳脫（' → ''）。防 O'Connor / Today's 之類值破壞語法或注入。"""
    return str(value).replace("'", "''")


def _attach_ps_line(var: str, attachment_path: Path | None) -> str:
    """組附件 PS 行（找不到附件回空字串）。"""
    if attachment_path is not None and attachment_path.exists():
        ps_escaped = _psq(to_windows_path(attachment_path))
        return f"${var}.Attachments.Add('{ps_escaped}') | Out-Null"
    return ""


def _ps_utf8_from_base64(text: str) -> str:
    """組「把 UTF-8 base64 還原成原字串」的 PS 運算式。

    base64 只含 A-Za-z0-9+/=，放進單引號字串時 PowerShell 不會展開 $1,200 / $(...)，
    也不會被 "@、'@ 或彎引號（PowerShell 把 ‘ ’ ‚ ‛ 也當單引號）提早結束。
    """
    encoded = base64.b64encode(str(text).encode("utf-8")).decode("ascii")
    return f"[System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{encoded}'))"


def _ps_body_from_base64_line(html_body: str) -> str:
    """組「$body = 還原 HTML 內文」的 PS 行（內文不以原文出現在腳本裡）。"""
    return f"$body = {_ps_utf8_from_base64(html_body)}"


def _ps_subject_filter_lines(subject: str) -> str:
    """組 Outlook Items.Restrict 主旨精確比對條件的 PS 行。

    主旨經 base64 還原，PowerShell 不解讀其中的 $、"、彎引號。
    依 Microsoft 文件：值用單引號包時，值裡的單引號前面再加一個單引號跳脫；雙引號不需跳脫。
    """
    return (
        f"$subjectText = {_ps_utf8_from_base64(subject)}\n"
        "    $filter = \"[Subject] = '\" + $subjectText.Replace(\"'\", \"''\") + \"'\""
    )


def build_reply_ps(
    employee_name: str,
    employee_email: str,
    report_subject_pattern: str,
    inbox_folder: str,
    html_body: str,
    attach_line: str,
    action_line: str,
    final_status: str,
    outlook_account: str = "",
    inbox_name: str = "Inbox",
) -> str:
    """純函式：組 reply PS 腳本。

    嚴格 email 比對（有 email → 只認 SenderEmailAddress 相等，**不** fallback GetFirst，
    避免多屬下同主旨串錯人）；無 email 時退回 SenderName.EndsWith。找不到回 status='not_found'。
    多帳號：有 outlook_account 時導覽該帳號 store 的 inbox（鏡像 fetch_daily_reports.ps1），
    否則退回 GetDefaultFolder(6)；避免在非預設帳號 setup 永遠找不到原日報而退 compose。
    Exchange 內部信 SenderEmailAddress 是 legacyDN（/O=...），會多解一次 PrimarySmtpAddress 再比。
    所有內插值經 _psq 跳脫，避免單引號破壞 PS 語法。
    """
    acct, iname, folder = _psq(outlook_account), _psq(inbox_name), _psq(inbox_folder)
    filter_lines = _ps_subject_filter_lines(report_subject_pattern)
    email_q, name_q = _psq(employee_email), _psq(employee_name)
    body_line = _ps_body_from_base64_line(html_body)
    return f"""
$ErrorActionPreference = 'Stop'
try {{
    $outlook = New-Object -ComObject Outlook.Application
    $namespace = $outlook.GetNamespace('MAPI')
    $account = '{acct}'
    $inboxName = '{iname}'
    $inbox = $null
    if ($account -ne '') {{
        try {{
            $root = $namespace.Folders.Item($account)
            $inbox = $root.Folders.Item($inboxName)
        }} catch {{ $inbox = $null }}
    }}
    if ($inbox -eq $null) {{ $inbox = $namespace.GetDefaultFolder(6) }}  # fallback：預設帳號 inbox
    $targetFolder = $null
    foreach ($f in $inbox.Folders) {{
        if ($f.Name -eq '{folder}') {{ $targetFolder = $f; break }}
    }}
    if ($targetFolder -eq $null) {{ $targetFolder = $inbox }}

    {filter_lines}
    $items = $targetFolder.Items.Restrict($filter)
    $items.Sort('[ReceivedTime]', $true)

    $email = '{email_q}'
    $name = '{name_q}'
    $matchedMail = $null
    # 1) 嚴格 email 比對（首選）。Exchange 內部信會多解 PrimarySmtpAddress 再比。
    if ($email -ne '') {{
        foreach ($item in $items) {{
            try {{ $addr = [string]$item.SenderEmailAddress }} catch {{ $addr = '' }}
            if ($addr -ieq $email) {{ $matchedMail = $item; break }}
            try {{
                if ([string]$item.SenderEmailType -eq 'EX') {{
                    $smtp = [string]$item.Sender.GetExchangeUser().PrimarySmtpAddress
                    if ($smtp -ieq $email) {{ $matchedMail = $item; break }}
                }}
            }} catch {{}}
        }}
    }} else {{
        # 2) 無 email 才退回精確 name 後綴比對（不用 *name* 子字串，避免串錯）
        foreach ($item in $items) {{
            if ([string]$item.SenderName -ne '' -and ([string]$item.SenderName).EndsWith($name)) {{
                $matchedMail = $item; break
            }}
        }}
    }}
    # 注意：找不到 sender 時**不**取「第一封 subject 對的信」—— 寧可 not_found 轉 compose，不賭一把串錯人。

    if ($matchedMail -eq $null) {{
        Write-Output (ConvertTo-Json @{{ status='not_found'; error='找不到原日報（嚴格比對 email）' }} -Compress)
        exit 0
    }}

    {body_line}

    $reply = $matchedMail.Reply()
    $reply.HTMLBody = $body + $reply.HTMLBody  # prepend
    {attach_line}
    {action_line}

    $entryId = ''
    $convId = ''
    try {{ $entryId = $reply.EntryID }} catch {{}}
    try {{ $convId = $reply.ConversationID }} catch {{}}
    Write-Output (ConvertTo-Json @{{ status='{final_status}'; entry_id=$entryId; conversation_id=$convId }} -Compress)
}} catch {{
    Write-Output (ConvertTo-Json @{{ status='failed'; error=$_.Exception.Message }} -Compress)
}}
"""


def build_compose_ps(
    employee_email: str,
    subject: str,
    html_body: str,
    attach_line: str,
    action_line: str,
    final_status: str,
    outlook_account: str = "",
) -> str:
    """純函式：組 compose（開新信）PS 腳本。directive marker 已在 html_body 內。

    email / subject / account 經 _psq 跳脫。有 outlook_account 時設 SendUsingAccount，
    避免多帳號 setup 從錯誤信箱寄出（尤其 --auto-send）。
    """
    email_q, subject_q, acct_q = _psq(employee_email), _psq(subject), _psq(outlook_account)
    body_line = _ps_body_from_base64_line(html_body)
    return f"""
$ErrorActionPreference = 'Stop'
try {{
    $outlook = New-Object -ComObject Outlook.Application
    {body_line}

    $mail = $outlook.CreateItem(0)  # olMailItem
    $mail.To = '{email_q}'
    $mail.Subject = '{subject_q}'
    $mail.HTMLBody = $body
    $account = '{acct_q}'
    if ($account -ne '') {{
        foreach ($acc in $outlook.Session.Accounts) {{
            if ([string]$acc.SmtpAddress -ieq $account) {{ $mail.SendUsingAccount = $acc; break }}
        }}
    }}
    {attach_line}
    {action_line}

    $entryId = ''
    try {{ $entryId = $mail.EntryID }} catch {{}}
    Write-Output (ConvertTo-Json @{{ status='{final_status}'; entry_id=$entryId; conversation_id='' }} -Compress)
}} catch {{
    Write-Output (ConvertTo-Json @{{ status='failed'; error=$_.Exception.Message }} -Compress)
}}
"""


def windows_command_line_length(ps_script: str) -> int:
    """Windows 端收到的命令列長度（UTF-16 單位）。

    依 Windows 引號規則組整條命令列（含 powershell.exe 前綴、外層引號、" 跳脫成 \"、
    緊接 " 的反斜線加倍）再數 UTF-16 單位；表情符號等非 BMP 字元算 2。
    已在 WSL 呼叫 powershell.exe 印 [Environment]::CommandLine.Length 實測相符。
    """
    line = subprocess.list2cmdline([*PS_COMMAND_PREFIX, ps_script])
    return len(line.encode("utf-16-le")) // 2


def _run_ps(ps_script: str) -> dict:
    """跑 PS 腳本 + parse 最後一行 JSON。命令列超過 Windows 上限時不呼叫 PowerShell。"""
    length = windows_command_line_length(ps_script)
    if length > MAX_PS_COMMAND_CHARS:
        return {
            "status": "failed",
            "error": (
                f"信件內文太長，無法交給 Outlook：目前命令列長度 {length:,} 字元，"
                f"上限 {MAX_PS_COMMAND_CHARS:,} 字元。請縮短這張卡的內容，或拆成兩封寄。"
            ),
        }
    result = subprocess.run(
        [*PS_COMMAND_PREFIX, ps_script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    output = result.stdout.strip()
    if not output:
        return {"status": "failed", "error": f"PS 無輸出 / stderr: {result.stderr[:500]}"}
    try:
        return json.loads(output.splitlines()[-1])
    except json.JSONDecodeError:
        return {"status": "failed", "error": f"PS 輸出非 JSON: {output[:500]}"}


def open_reply_draft(
    employee_name: str,
    employee_email: str,
    previous_date: str,
    html_body: str,
    attachment_path: Path | None,
    auto_send: bool = False,
    report_subject_pattern: str | None = None,
    inbox_folder: str = "每日工作報告",
    outlook_account: str = "",
    inbox_name: str = "Inbox",
) -> dict:
    """找屬下 previous-workday 日報 → .Reply() 開草稿（嚴格 email 比對）。

    回傳 status: sent | draft | not_found | failed。not_found 由 caller 轉 compose。
    """
    subject_pattern = report_subject_pattern or f"每日工作報告 {previous_date.replace('-', '/')}"
    attach_line = _attach_ps_line("reply", attachment_path)
    action_line = "$reply.Send()" if auto_send else "$reply.Display()"
    final_status = "sent" if auto_send else "draft"
    ps = build_reply_ps(
        employee_name, employee_email, subject_pattern, inbox_folder,
        html_body, attach_line, action_line, final_status,
        outlook_account=outlook_account, inbox_name=inbox_name,
    )
    return _run_ps(ps)


def open_compose_draft(
    employee_email: str,
    subject: str,
    html_body: str,
    attachment_path: Path | None,
    auto_send: bool = False,
    outlook_account: str = "",
) -> dict:
    """開新信給屬下（reply 找不到原日報時使用）。directive marker 已嵌在 html_body。

    有 outlook_account 時設 SendUsingAccount，多帳號 setup 不會從錯誤信箱寄出。
    """
    if not employee_email:
        return {"status": "failed", "error": "compose 需要屬下 email（card.employee.email 缺）"}
    attach_line = _attach_ps_line("mail", attachment_path)
    action_line = "$mail.Send()" if auto_send else "$mail.Display()"
    final_status = "sent" if auto_send else "draft"
    ps = build_compose_ps(
        employee_email, subject, html_body, attach_line, action_line, final_status,
        outlook_account=outlook_account,
    )
    return _run_ps(ps)


def update_card_in_bundle(
    full_text: str,
    card_index: int,
    card_id: str,
    update_fields: dict,
) -> str:
    """回傳把第 card_index 張卡的 yaml 更新（review_status, sent_at 等）後的全文。

    每次都從傳入的 full_text 重新切卡，前面的卡改過、全文長度變了也找得到對的位置。
    只換 ```yaml 與 ``` 之間的 yaml，內文與其他文字逐字不變。
    該位置的卡 card_id 對不上時丟 ValueError，不猜。
    """
    _, cards = parse_bundle_text(full_text)
    if card_index >= len(cards) or cards[card_index]["yaml"].get("card_id") != card_id:
        raise ValueError(f"卡片檔內容和寄送時不一致，找不到第 {card_index + 1} 張卡（card_id={card_id}）")
    card = cards[card_index]
    new_yaml = {**card["yaml"], **update_fields}
    new_yaml_text = yaml.safe_dump(new_yaml, allow_unicode=True, sort_keys=False).rstrip()
    return full_text[: card["yaml_start"]] + new_yaml_text + full_text[card["yaml_end"] :]


def write_text_atomic(path: Path, text: str) -> None:
    """先寫同資料夾的暫存檔再改名蓋過去；中途失敗時原檔不變、暫存檔清掉。"""
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("md_file")
    parser.add_argument("--mode", choices=["reply", "compose"], default="reply",
                        help="reply=接屬下原日報；compose=直接開新催辦信（含 directive marker）")
    parser.add_argument("--auto-send", action="store_true")
    parser.add_argument("--target-date")
    parser.add_argument("--subject-prefix", default=DEFAULT_SUBJECT_PREFIX,
                        help="compose 模式新信主旨前綴（cockpit 可由 config 注入）")
    parser.add_argument("--report-folder", default="每日工作報告",
                        help="reply 模式屬下原日報所在資料夾（cockpit 由 config.email.daily_report_folder 注入）")
    parser.add_argument("--report-subject", default=None,
                        help="reply 比對日報主旨模板（{date}=ISO、{date_slash}=YYYY/MM/DD；省略＝『每日工作報告 {date_slash}』）")
    parser.add_argument("--report-account", default="",
                        help="reply 找原日報的 Outlook 帳號（cockpit 由 config.email.account 注入；空＝預設帳號）")
    parser.add_argument("--report-inbox", default="Inbox",
                        help="該帳號 inbox 顯示名（中文 Outlook＝收件匣；cockpit 由 config.email.inbox_name 注入）")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    md_path = Path(args.md_file)
    if not md_path.exists():
        print(f"[ERROR] 檔案不存在：{md_path}", file=sys.stderr)
        sys.exit(1)

    bundle_meta, cards, full_text = parse_bundle(md_path)
    if not cards:
        print("[ERROR] bundle 中沒有解析到任何卡片（檢查 ```yaml block 格式）", file=sys.stderr)
        sys.exit(1)

    target_date = args.target_date or bundle_meta.get("target_work_date")
    if not target_date:
        print("[ERROR] 缺 target_work_date（請用 --target-date 指定，或在 bundle frontmatter 補）", file=sys.stderr)
        sys.exit(1)
    # PyYAML 把 ISO 日期 auto-cast 成 datetime.date — 統一轉 str
    if hasattr(target_date, "strftime"):
        target_date = target_date.strftime("%Y-%m-%d")
    target_date = str(target_date)

    # 防呆：reference card bundle 不可寄送
    if bundle_meta.get("file_type") == "reference_card_bundle":
        print(
            "[WARN] 此檔為 reference_card_bundle（鎖定範本），不應直接寄出。"
            "請先 copy 一份成 runtime_cards 再執行。"
        )
        if not args.dry_run:
            print("[INFO] 用 --dry-run 可繼續預覽 parse 結果。", file=sys.stderr)
            sys.exit(2)

    # 每張卡寫獨立 md slice 給附件用
    slice_dir = md_path.parent / ".coaching_card_slices"
    slice_dir.mkdir(exist_ok=True)

    print(f"[INFO] 解析到 {len(cards)} 張卡片，寄送模式={args.mode}, auto_send={args.auto_send}")

    # reply 比對用的日報主旨：{date}=ISO、{date_slash}=YYYY/MM/DD（見 resolve_report_subject）
    report_subject = resolve_report_subject(args.report_subject, target_date)

    for idx, card in enumerate(cards):
        yaml_data = card["yaml"]
        employee = yaml_data.get("employee", {})
        name = employee.get("name", f"card-{idx}")

        # Skip 已寄出的（除非主管要求重寄；目前簡化為 skip）
        if yaml_data.get("review_status") in ("sent", "replied", "parsed", "closed"):
            print(f"[SKIP] 卡 {idx + 1} ({name}) 狀態={yaml_data.get('review_status')}，跳過")
            continue
        if yaml_data.get("review_status") == "superseded":
            print(f"[SKIP] 卡 {idx + 1} ({name}) 已被 supersede，跳過")
            continue

        email_addr = employee.get("email", "")
        # 寫 md slice
        slice_path = write_card_md_slice(card, card["body_md"], slice_dir)
        compose_subject = build_compose_subject(args.subject_prefix, name, target_date)

        if args.dry_run:
            if args.mode == "compose":
                print(f"[DRY-RUN] 卡 {idx + 1} ({name}) → compose 新信 to={email_addr or '（缺 email）'}")
                print(f"[DRY-RUN]   subject: {compose_subject}")
            else:
                print(f"[DRY-RUN] 卡 {idx + 1} ({name}) → reply 屬下 {target_date} 日報"
                      f"（嚴格 email={email_addr or '（缺，退回 name 比對）'}；找不到則轉 compose）")
                print(f"[DRY-RUN]   subject 將自動變 Re: 每日工作報告 {target_date.replace('-', '/')}")
            preview = render_card_html(card, card["body_md"], target_date, source=args.mode)
            print(f"[DRY-RUN]   附件: {slice_path}")
            print(f"[DRY-RUN]   directive marker: {DIRECTIVE_MARKER_RE.search(preview).group(0)}")
            continue

        # 路由：compose 直接開新信；reply 找不到原日報則 fallback compose（不串錯人）
        if args.mode == "compose":
            html_body = render_card_html(card, card["body_md"], target_date, source="compose")
            result = open_compose_draft(email_addr, compose_subject, html_body, slice_path,
                                        args.auto_send, outlook_account=args.report_account)
        else:
            html_body = render_card_html(card, card["body_md"], target_date, source="reply")
            result = open_reply_draft(
                employee_name=name, employee_email=email_addr, previous_date=target_date,
                html_body=html_body, attachment_path=slice_path, auto_send=args.auto_send,
                report_subject_pattern=report_subject, inbox_folder=args.report_folder,
                outlook_account=args.report_account, inbox_name=args.report_inbox,
            )
            if result.get("status") == "not_found":
                print(f"[INFO] 卡 {idx + 1} ({name}) reply 找不到原日報 → 轉 compose", file=sys.stderr)
                html_body = render_card_html(card, card["body_md"], target_date, source="compose")
                result = open_compose_draft(email_addr, compose_subject, html_body, slice_path,
                                            args.auto_send, outlook_account=args.report_account)

        if result.get("status") in ("sent", "draft"):
            # 信已寄出或草稿已開：之後任何一步出錯都不可默默當掉，否則「信寄了但沒記錄」、重跑再寄一次。
            # 每張卡成功就立刻寫回磁碟；先存檔再印訊息，印訊息出錯不會被誤判成沒存到。
            try:
                entry_id = str(result.get("entry_id") or "")
                conv_id = str(result.get("conversation_id") or "")
                update_fields = {
                    "review_status": "sent" if result["status"] == "sent" else "draft",
                    "sent_at": datetime.now(TPE).isoformat() if result["status"] == "sent" else None,
                    "review_message_id": result.get("entry_id", ""),
                    "review_thread_id": result.get("conversation_id", ""),
                    "last_review_action_at": datetime.now(TPE).isoformat(),
                }
                # 從磁碟重讀：寄送期間檔案被別人改過時，不拿舊內容蓋掉；卡片對不上就由 card_id 核對擋下。
                current_text = md_path.read_text(encoding="utf-8")
                write_text_atomic(
                    md_path,
                    update_card_in_bundle(current_text, idx, yaml_data["card_id"], update_fields),
                )
            except BaseException as exc:  # noqa: BLE001 — 不論哪種錯（含 Ctrl+C）都要讓使用者知道信已寄出
                done = "信已寄出" if result["status"] == "sent" else "Outlook 草稿已開好"
                print(
                    f"[ERROR] 卡 {idx + 1} ({name}) {done}，但沒記錄到檔案：{exc}\n"
                    f"        卡片檔：{md_path}\n"
                    "        重跑前請先到 Outlook 確認這張卡的信，並手動把這張卡的 review_status "
                    "改成實際狀態；否則重跑會再處理這張卡。後面的卡都還沒處理。",
                    file=sys.stderr,
                )
                sys.exit(3)
            print(
                f"[OK] 卡 {idx + 1} ({name}) → status={result['status']}, "
                f"entry_id={entry_id[:30]}, conv_id={conv_id[:30]}"
            )
            print(f"[OK] 已更新 bundle md: {md_path}")
        else:
            print(
                f"[FAIL] 卡 {idx + 1} ({name}) → {result.get('error', 'unknown')}",
                file=sys.stderr,
            )

    print("[DONE]")


if __name__ == "__main__":
    main()

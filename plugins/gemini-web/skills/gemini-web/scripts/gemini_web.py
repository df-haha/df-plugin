#!/usr/bin/env python3
"""gemini_web.py — drive the Gemini web UI through Orca's embedded browser.

Python 3 stdlib only. Supports zh-TW and English UI labels.

Safety model:
  * Never writes outside WSL-local paths (refuses /mnt/c/...).
  * Never clicks billing / upgrade / login / consent dialogs — fails closed.
  * Sends a prompt exactly once; post-send timeouts never resend.
  * Never prints cookies or auth tokens.
"""

import argparse
import base64
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

GNOME_ORCA = "/usr/bin/orca"  # screen reader — never use

POLL_INTERVAL = 3.0
COMPLETION_STABLE_POLLS = 2
ATTACH_VERIFY_TIMEOUT = 15.0
UPLOAD_CHUNK = 60 * 1024  # argv MAX_ARG_STRLEN safe on Linux (128KB hits E2BIG)
EXTRACT_CHUNK = 200 * 1024
EVAL_UPLOAD_MAX_BYTES = 10 * 1024 * 1024


def gemini_app_url(account_index=None):
    if account_index is None:
        return "https://gemini.google.com/app"
    return f"https://gemini.google.com/u/{account_index}/app"


def validate_gemini_url(url, account_index=None):
    """True only for https://gemini.google.com URLs; when account_index is
    set the path must be scoped to /u/<N>/ (or equal /u/<N>)."""
    try:
        p = urlparse(url or "")
    except (TypeError, ValueError):
        return False
    if p.scheme != "https" or (p.hostname or "").lower() != "gemini.google.com":
        return False
    if account_index is not None:
        base = f"/u/{account_index}"
        if p.path != base and not p.path.startswith(base + "/"):
            return False
    return True


def is_conversation_url(url, account_index=None):
    """A Gemini URL that names one specific conversation (/app/<id>).
    A bare /app page is NOT a conversation: navigating there opens a new
    chat, so it can never prove which conversation a run belongs to."""
    if not validate_gemini_url(url, account_index):
        return False
    return bool(re.search(r"/app/[0-9a-zA-Z]", urlparse(url).path))

# ---------------------------------------------------------------------------
# JS snippets (each evaluates to a JSON string via JSON.stringify)
# ---------------------------------------------------------------------------

JS_PAGE_STATE = r"""
JSON.stringify((() => {
  const q = (s) => [...document.querySelectorAll(s)];
  const dialogs = q('[role="dialog"], mat-dialog-container')
    .filter(d => d.offsetParent !== null)
    .map(d => ({
      title: (d.querySelector('h1,h2,[class*=title]') || {}).innerText || '',
      text: (d.innerText || '').slice(0, 500),
      buttons: [...d.querySelectorAll('button')].map(b => (b.innerText || '').trim()).filter(Boolean).slice(0, 8),
    }));
  const stopBtns = q('button[aria-label]').filter(b => /停止|Stop/i.test(b.getAttribute('aria-label') || '') && b.offsetParent !== null);
  const resps = q('model-response');
  const last = resps[resps.length - 1];
  let lastActions = [];
  if (last) {
    lastActions = [...last.querySelectorAll('button[aria-label], button')]
      .map(b => ((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).trim())
      .filter(t => /複製|答得好|Copy|Good response/.test(t));
  }
  const picker = q('button').find(b => /開啟模式挑選器|Open mode picker|model/i.test(b.getAttribute('aria-label') || b.innerText || ''));
  const composer = document.querySelector('rich-textarea .ql-editor, [contenteditable="true"], [role="textbox"]');
  const accountLink = q('a[aria-label]').find(a => /Google 帳戶|Google Account/i.test(a.getAttribute('aria-label') || ''));
  const radios = q('[role="menuitemradio"], [role="menuitemcheckbox"]').filter(e => e.offsetParent !== null).map(e => ({name: (e.innerText || e.getAttribute('aria-label') || '').trim().slice(0, 80), role: e.getAttribute('role'), checked: e.getAttribute('aria-checked')}));
  return {
    url: location.href, title: document.title,
    dialogs, stopCount: stopBtns.length,
    responseCount: resps.length, lastActions,
    pickerLabel: picker ? ((picker.getAttribute('aria-label') || '') + '|' + (picker.innerText || '').trim()).slice(0, 160) : null,
    composerText: composer ? (composer.innerText || '') : '',
    account: accountLink ? accountLink.getAttribute('aria-label') : null,
    hasComposer: !!composer,
    menuRadios: radios,
  };
})())
""".strip()

JS_HISTORY = r"""
JSON.stringify([...document.querySelectorAll('a[href*="/app/"]')]
  .map(a => ({title: (a.innerText || '').trim(), href: a.getAttribute('href')}))
  .filter(x => x.title)
  .filter(x => /^(?:\/app\/|\/u\/\d+\/app\/|https:\/\/gemini\.google\.com\/)/.test(x.href || ''))
  .filter((v, i, arr) => arr.findIndex(y => y.href === v.href) === i)
  .slice(0, %d))
""".strip()

JS_ANSWER = r"""
JSON.stringify((() => {
  const resps = [...document.querySelectorAll('model-response')];
  const last = resps[resps.length - 1];
  if (!last) return {text: '', found: false};
  const md = last.querySelector('.markdown, message-content') || last;
  const imgs = [...last.querySelectorAll('img')].map(i => ({src: i.src || '', w: i.naturalWidth, h: i.naturalHeight}));
  const vids = [...last.querySelectorAll('video')].map(v => ({src: v.currentSrc || v.src || '', rs: v.readyState}));
  return {text: md.innerText || '', found: true, images: imgs, videos: vids};
})())
""".strip()

JS_ALL_TURNS = r"""
JSON.stringify((() => {
  const turns = [...document.querySelectorAll('user-query, model-response')].map(n => {
    if (n.tagName.toLowerCase() === 'user-query') {
      return {role: 'user', text: (n.innerText || '').trim(), images: []};
    }
    const md = n.querySelector('.markdown, message-content') || n;
    return {role: 'model', text: md.innerText || '',
      images: [...n.querySelectorAll('img')].map(i => ({src: i.src || '', w: i.naturalWidth, h: i.naturalHeight}))};
  });
  return {
    turns,
    responses: turns.filter(t => t.role === 'model').map(t => ({text: t.text, images: t.images})),
    userQueries: turns.filter(t => t.role === 'user').map(t => t.text).filter(Boolean),
    generating: [...document.querySelectorAll('button[aria-label]')].some(b => /停止|Stop/i.test(b.getAttribute('aria-label') || '')),
  };
})())
""".strip()

JS_INSTALL_BLOB_TAP = r"""
(function(){
  const reset = %s;
  if (window.__gwBlobTapInstalled && !reset) return 'already';
  window.__gwCapturedBlobs = [];
  if (!window.__gwBlobTapInstalled) {
    const orig = URL.createObjectURL.bind(URL);
    URL.createObjectURL = function(b){
      try {
        const u = orig(b);
        window.__gwCapturedBlobs.push({url: u, blob: b});
        if (window.__gwCapturedBlobs.length > 32) {
          window.__gwCapturedBlobs.splice(0, window.__gwCapturedBlobs.length - 32);
        }
        return u;
      } catch(e) { return orig(b); }
    };
    window.__gwBlobTapInstalled = true;
  }
  return 'installed';
})()
""".strip()

JS_BLOB_INDEX = r"""
JSON.stringify((window.__gwCapturedBlobs||[]).map(e => ({url: e.url, type: e.blob && e.blob.type, size: e.blob && e.blob.size})))
""".strip()

JS_COMPOSER_CHIPS = r"""
JSON.stringify((() => {
  const scope = document.querySelector(
    'input-area-v2, .input-area, .composer, form');
  // no composer container -> null (caller must not treat page-wide
  // buttons such as 'Close navigation' as composer attachment chips)
  if (!scope) return null;
  const labels = [...scope.querySelectorAll('button, [role="button"], mat-chip, .chip')]
    .filter(e => e.offsetParent !== null)
    .map(e => (e.innerText || e.getAttribute('aria-label') || '').trim())
    .filter(t => t && /close|移除|remove|刪除|檔案|file|附件/i.test(t));
  return [...new Set(labels)];
})())
""".strip()

JS_UPLOAD_STATUS = r"""
JSON.stringify((() => {
  const scope = document.querySelector(
    'input-area-v2, .input-area, .composer, form') || document;
  const prog = [...scope.querySelectorAll('[role="progressbar"]')]
    .filter(e => e.offsetParent !== null).length;
  const scopeText = (scope.innerText || '');
  const uploading = /正在載入附件|正在上傳檔案|Uploading|Loading attachment/.test(scopeText);
  const alerts = [...document.querySelectorAll(
    '[role="alert"], .mat-mdc-snack-bar-container, [aria-live="assertive"], [aria-live="polite"], .error-message')]
    .filter(e => e.offsetParent !== null)
    .map(e => e.innerText || '').join(' ');
  const err = /無法上傳|上傳失敗|不支援.*檔案|檔案.*不支援|unsupported file|file.*too large|exceeds.*(?:file|upload|size|mb|limit)|failed to upload/i.test(alerts);
  return {progress: prog, uploading, error: err};
})())
""".strip()

JS_DRAG_DROP_ATTACH = r"""
(function(){
  const el = document.querySelector('rich-textarea .ql-editor, [contenteditable="true"], [role="textbox"]');
  if (!el) return 'no-composer';
  el.focus();
  return 'ok';
})()
""".strip()


class GWError(Exception):
    def __init__(self, code, message, **detail):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


def emit(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if result.get("ok"):
            r = result.get("result", {})
            if isinstance(r, dict) and "text" in r:
                print(r["text"])
            else:
                print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            e = result.get("error", {})
            print(f"ERROR [{e.get('code')}]: {e.get('message')}", file=sys.stderr)


def ok(command, **result):
    return {"ok": True, "command": command, "result": result}


def fail(command, code, message, **detail):
    return {"ok": False, "command": command,
            "error": {"code": code, "message": message, "detail": detail}}


# ---------------------------------------------------------------------------
# Output-path guardrail
# ---------------------------------------------------------------------------

def check_output_path(path):
    resolved = os.path.realpath(os.path.expanduser(path))
    low = resolved.lower()
    if low == "/mnt/c" or low.startswith("/mnt/c/"):
        raise GWError("forbidden_output_path",
                      f"Refusing to write outside WSL: {path} resolves to {resolved}")
    return resolved


def _validate_output_target(path):
    """check_output_path + leaf-symlink rejection (no writes performed)."""
    resolved = check_output_path(path)
    # islink must test the unresolved path — realpath() would hide the link
    if os.path.islink(os.path.abspath(os.path.expanduser(path))):
        raise GWError("forbidden_output_path",
                      f"Refusing to write through symlink: {resolved}")
    return resolved


def _prepare_write_target(path):
    resolved = _validate_output_target(path)
    parent = os.path.dirname(os.path.abspath(resolved)) or "."
    check_output_path(parent)
    os.makedirs(parent, exist_ok=True)
    return resolved


def _safe_write(path, data, binary=False):
    resolved = _prepare_write_target(path)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    tmp_path = os.path.join(os.path.dirname(resolved) or ".",
                            f".gw_tmp_{os.getpid()}_{time.time_ns()}")
    try:
        fd = os.open(tmp_path, flags, 0o644)
        try:
            os.write(fd, data if binary else data.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp_path, resolved)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _safe_write_text(path, text):
    _safe_write(path, text, binary=False)


def _safe_write_bytes(path, data):
    _safe_write(path, data, binary=True)


def check_input_file(path):
    resolved = os.path.realpath(os.path.expanduser(path))
    if not os.path.isfile(resolved):
        raise GWError("input_file_missing", f"No such file: {path}")
    return resolved


def same_file(a, b):
    """True when two user-supplied paths (~ allowed) name the same file."""
    if not a or not b:
        return False
    ra = os.path.realpath(os.path.expanduser(str(a)))
    rb = os.path.realpath(os.path.expanduser(str(b)))
    if ra == rb:
        return True
    try:
        return os.path.samefile(ra, rb)
    except OSError:
        return False


@contextlib.contextmanager
def after_send():
    """Wrap everything that runs after a prompt was submitted: any GWError
    raised inside is re-raised with sent=True so callers never resend."""
    try:
        yield
    except GWError as e:
        if e.detail.get("sent") is True:
            raise
        raise GWError(e.code, e.message + " (prompt was sent; do NOT resend)",
                      **{**e.detail, "sent": True}) from e


# ---------------------------------------------------------------------------
# Orca CLI resolution & client
# ---------------------------------------------------------------------------

def resolve_orca_cli(env=None, which=None, is_exe=None, realpath=None):
    env = os.environ if env is None else env
    which = shutil.which if which is None else which
    is_exe = (lambda p: os.path.isfile(p) and os.access(p, os.X_OK)) if is_exe is None else is_exe
    realpath = os.path.realpath if realpath is None else realpath

    cand = env.get("ORCA_CLI_COMMAND")
    if cand and is_exe(cand):
        return cand
    home_cli = os.path.expanduser("~/.orca/cli/bin/orca")
    if is_exe(home_cli):
        return home_cli
    p = which("orca-ide")
    if p:
        return p
    p = which("orca")
    if p and realpath(p) != GNOME_ORCA:
        return p
    raise GWError("orca_cli_not_found",
                  "Orca CLI not found (checked ORCA_CLI_COMMAND, ~/.orca/cli/bin/orca, orca-ide, orca)")


class OrcaClient:
    """Thin wrapper over `orca` browser commands. Injectable for tests."""

    def __init__(self, cli=None, page_id=None, ime_retries=5, ime_delay=2.5):
        self.cli = cli or resolve_orca_cli()
        self.page_id = page_id
        self.ime_retries = ime_retries
        self.ime_delay = ime_delay

    def _args(self, *args, include_page=True):
        a = list(args)
        if include_page and self.page_id:
            a += ["--page", self.page_id]
        a += ["--json"]
        return a

    def run(self, *args, timeout=60, include_page=True):
        attempts = max(1, int(self.ime_retries) + 1)
        cmd_label = (" ".join(args[:2]) if args and args[0] == "tab"
                     else (args[0] if args else ""))
        for attempt in range(attempts):
            try:
                proc = subprocess.run(
                    [self.cli] + self._args(*args, include_page=include_page),
                    capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise GWError(
                    "orca_timeout",
                    f"Orca subcommand '{cmd_label}' timed out after {timeout}s")
            out = proc.stdout.strip()
            try:
                data = json.loads(out) if out else {}
            except json.JSONDecodeError:
                detail = {"cmd": cmd_label, "returncode": proc.returncode}
                if args and args[0] not in ("inserttext", "eval"):
                    # prompts/upload payloads may appear in stdout AND stderr
                    detail["stdout"] = out[:200]
                    detail["stderr"] = (proc.stderr or "")[:200]
                raise GWError("orca_bad_output",
                              f"Non-JSON output from orca '{cmd_label}'",
                              **detail)
            if data.get("ok"):
                return data.get("result", {})
            err = data.get("error") or {}
            msg = err.get("message") or proc.stderr.strip() or "orca command failed"
            msg_low = (msg or "").lower()
            if (attempt < attempts - 1
                    and "typing with an input method" in msg_low
                    and "not sent" in msg_low):
                time.sleep(self.ime_delay)
                continue
            raise GWError(err.get("code", "orca_error"), msg)

    # -- tabs --
    def tab_list(self):
        return self.run("tab", "list", include_page=False).get("tabs", [])

    def tab_create(self, url):
        return self.run("tab", "create", "--url", url, include_page=False)

    def tab_close(self, page_id=None):
        args = ["tab", "close"]
        pid = page_id or self.page_id
        if pid:
            args += ["--page", pid]
        return self.run(*args, include_page=False)

    def goto(self, url):
        return self.run("goto", "--url", url)

    # -- interaction --
    def snapshot(self, interactive=True):
        args = ["snapshot"]
        if interactive:
            args.append("--interactive")
        return self.run(*args).get("refs", {})

    def click(self, ref):
        return self.run("click", "--element", ref)

    def hover(self, ref):
        return self.run("hover", "--element", ref)

    def inserttext(self, text):
        return self.run("inserttext", "--text", text)

    def keypress(self, key):
        return self.run("keypress", "--key", key)

    def scrollintoview(self, ref):
        return self.run("scrollintoview", "--element", ref)

    def upload(self, ref, files):
        return self.run("upload", "--element", ref, "--files", files, timeout=180)

    def eval(self, expression, timeout=60):
        return self.run("eval", "--expression", expression, timeout=timeout).get("result")

    def eval_json(self, expression, timeout=60):
        raw = self.eval(expression, timeout=timeout)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return raw

    def wait_idle(self, timeout_ms=15000):
        try:
            return self.run("wait", "--timeout", str(timeout_ms), timeout=timeout_ms / 1000 + 15)
        except GWError:
            return None


def run_cli_json(cli, args, timeout=180):
    """Run a sibling CLI (e.g. orca-ide) and return its parsed JSON envelope."""
    proc = subprocess.run([cli] + list(args) + ["--json"],
                          capture_output=True, text=True, timeout=timeout)
    try:
        return json.loads(proc.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "error": {"code": "cli_bad_output",
                                       "message": (proc.stderr or proc.stdout)[:300]}}


def resolve_orca_ide(which=None, is_exe=None):
    which = shutil.which if which is None else which
    is_exe = (lambda p: os.path.isfile(p) and os.access(p, os.X_OK)) if is_exe is None else is_exe
    p = which("orca-ide")
    if p:
        return p
    home = os.path.expanduser("~/.local/bin/orca-ide")
    if is_exe(home):
        return home
    return None


def normalize_input_path(path):
    """Accept WSL or Windows drive paths; return an existing local path."""
    if re.match(r"^[A-Za-z]:[\\/]", path or ""):
        wp = shutil.which("wslpath")
        if not wp:
            raise GWError("input_file_missing",
                          f"Windows path {path} but wslpath not found")
        out = subprocess.run([wp, "-u", path], capture_output=True,
                             text=True, timeout=15)
        if out.returncode != 0:
            raise GWError("input_file_missing",
                          f"wslpath -u failed for {path}: {out.stderr.strip()}")
        path = out.stdout.strip()
    return check_input_file(path)


def windows_path_for(wsl_path):
    """wslpath -w; returns None when unavailable."""
    wp = shutil.which("wslpath")
    if not wp:
        return None
    out = subprocess.run([wp, "-w", wsl_path], capture_output=True,
                         text=True, timeout=15)
    if out.returncode != 0:
        return None
    return out.stdout.strip()


def is_wsl():
    return bool(shutil.which("wslpath")) or os.path.isdir("/mnt/c")


# ---------------------------------------------------------------------------
# Gemini session
# ---------------------------------------------------------------------------

MODEL_ALIASES = {
    "auto": ["自動", "Auto"],
    "hydrogen": ["Hydrogen", "Fast", "快速"],
    "neon": ["Neon", "Thinking", "思考"],
    "carbon": ["Carbon", "Pro"],
}
THINKING_ALIASES = {
    "low": ["低", "Low"],
    "medium": ["中等", "Medium"],
    "high": ["高", "High"],
}
MODEL_PICKER_RE = re.compile(r"開啟模式挑選器|Open mode picker|model", re.I)
SEND_RE = re.compile(r"傳送訊息|Send message", re.I)
TOOLS_BTN_RE = re.compile(r"上傳與工具|Upload", re.I)
MORE_TOOLS_RE = re.compile(r"更多工具|More tools", re.I)
DEEP_RESEARCH_RE = re.compile(r"Deep Research", re.I)
IMAGE_TOOL_RE = re.compile(r"建立圖像|Create image|圖像", re.I)
VIDEO_TOOL_RE = re.compile(r"建立影片|Create video|影片", re.I)
UPLOAD_FILES_RE = re.compile(r"上傳檔案|Upload files", re.I)
THINKING_SUBMENU_RE = re.compile(r"思考程度|Thinking", re.I)
START_RESEARCH_RE = re.compile(r"開始研究|Start research", re.I)
ONBOARDING_RE = re.compile(r"立即體驗", re.I)


def _norm(s):
    return (s or "").strip()


class GeminiSession:
    def __init__(self, orca, account_index=None):
        self.orca = orca
        self.account_index = account_index
        self.created_page = None

    # ---- tab management ----
    def _account_ok(self, url):
        return validate_gemini_url(url, self.account_index)

    def verify_page_target(self):
        url = (self.state().get("url") or "")
        if not validate_gemini_url(url, self.account_index):
            raise GWError(
                "account_or_host_mismatch",
                f"Current page '{url}' is not the expected Gemini "
                f"account scope (account_index={self.account_index})",
                url=url)
        return True

    def ensure_tab(self):
        if self.orca.page_id:
            if not self._account_ok(self.state().get("url", "")):
                self.orca.goto(gemini_app_url(self.account_index))
                self.orca.wait_idle(15000)
            return self.orca.page_id
        tabs = self.orca.tab_list()
        for t in tabs:
            if "gemini.google.com" in (t.get("url") or "") and self._account_ok(t.get("url")):
                self.orca.page_id = t["browserPageId"]
                return self.orca.page_id
        for t in tabs:
            if "gemini.google.com" in (t.get("url") or ""):
                self.orca.page_id = t["browserPageId"]
                self.orca.goto(gemini_app_url(self.account_index))
                self.orca.wait_idle(15000)
                return self.orca.page_id
        res = self.orca.tab_create(gemini_app_url(self.account_index))
        page = res.get("browserPageId") or res.get("page", {}).get("browserPageId") or res.get("id")
        self.orca.page_id = page
        self.created_page = page
        self.orca.wait_idle(20000)
        return page

    # ---- DOM state ----
    def state(self):
        return self.orca.eval_json(JS_PAGE_STATE) or {}

    def detect_blocking_dialog(self):
        for d in self.state().get("dialogs", []):
            combined = " ".join([d.get("title", ""), d.get("text", "")]).lower()
            if any(k in combined for k in ("升級", "upgrade", "登入", "sign in", "同意", "consent", "billing", "付費")):
                raise GWError("blocked_by_dialog", "Blocking dialog detected", dialog=d)

    def ensure_logged_in(self):
        st = self.state()
        if not st.get("hasComposer"):
            raise GWError("login_required", "No composer found — likely not signed into Google",
                          url=st.get("url"), title=st.get("title"))

    # ---- snapshot ref lookup ----
    def find_ref(self, role=None, name_re=None, required=False, desc=""):
        refs = self.orca.snapshot(interactive=True)
        for ref, meta in refs.items():
            if role and meta.get("role") != role:
                continue
            if name_re and not name_re.search(_norm(meta.get("name"))):
                continue
            return ref
        if required:
            raise GWError("element_not_found", f"Could not find element: {desc or name_re}")
        return None

    def _names(self, key):
        return "|".join(re.escape(x) for x in MODEL_ALIASES.get(key, [key]))

    # ---- model / thinking ----
    def open_model_picker(self):
        ref = self.find_ref("button", MODEL_PICKER_RE, required=True, desc="model picker")
        self.orca.click(ref)
        time.sleep(0.8)

    def set_model(self, model):
        model = model.lower()
        self.open_model_picker()
        ref = self.find_ref("menuitemradio", re.compile(self._names(model), re.I))
        if not ref:
            ref = self.find_ref("menuitemradio", re.compile(re.escape(model), re.I))
        if not ref:
            raise GWError("model_not_found", f"No menu option for model '{model}'")
        self.orca.click(ref)
        time.sleep(0.8)
        # fail closed: verify picker label — for every model incl. auto
        label = (self.state().get("pickerLabel") or "")
        if not re.search(self._names(model), label, re.I):
            raise GWError("model_verify_failed",
                          f"Requested model '{model}' but picker shows '{label}'",
                          picker_label=label)
        return label

    def set_thinking(self, level):
        level = level.lower()
        self.open_model_picker()
        ref = self.find_ref("menuitemradio", THINKING_SUBMENU_RE)
        if not ref:
            # thinking submenu may be a menuitem without radio role
            ref = self.find_ref(None, THINKING_SUBMENU_RE)
        if not ref:
            raise GWError("thinking_menu_not_found", "思考程度 submenu not found")
        self.orca.hover(ref)  # MUST hover, not click
        time.sleep(0.8)
        opt = self.find_ref("menuitemradio",
                            re.compile("|".join(THINKING_ALIASES[level]), re.I))
        if not opt:
            raise GWError("thinking_option_not_found", f"No thinking option '{level}'")
        self.orca.click(opt)
        time.sleep(0.8)
        self._verify_thinking(level)

    def _verify_thinking(self, level):
        """Reopen the picker, hover the thinking submenu, and confirm the
        checked menuitemradio matches the requested level; then Escape."""
        alias_re = re.compile("|".join(THINKING_ALIASES[level]), re.I)
        checked = []
        ok = False
        try:
            self.open_model_picker()
            ref = self.find_ref("menuitemradio", THINKING_SUBMENU_RE) or \
                self.find_ref(None, THINKING_SUBMENU_RE)
            if ref:
                self.orca.hover(ref)
                time.sleep(0.6)
            checked = [r for r in (self.state().get("menuRadios") or [])
                       if r.get("checked") == "true"]
            ok = any(alias_re.search(r.get("name") or "") for r in checked)
        finally:
            try:
                self.orca.keypress("Escape")
            except GWError:
                pass
        if not ok:
            raise GWError("thinking_verify_failed",
                          f"Could not confirm thinking level '{level}' is "
                          f"checked (checked radios: "
                          f"{[r.get('name') for r in checked]})")

    # ---- tools menu ----
    def open_tools_menu(self):
        ref = self.find_ref("button", TOOLS_BTN_RE, required=True, desc="tools menu")
        self.orca.click(ref)
        time.sleep(0.8)

    def select_top_tool(self, name_re):
        self.open_tools_menu()
        ref = self.find_ref("menuitemcheckbox", name_re) or \
              self.find_ref("menuitemradio", name_re) or \
              self.find_ref("menuitem", name_re)
        if not ref:
            raise GWError("tool_not_found", f"Tool menu item not found: {name_re.pattern}")
        self.orca.click(ref)
        time.sleep(1.0)

    def select_deep_research(self):
        self.open_tools_menu()
        ref = self.find_ref(None, MORE_TOOLS_RE, required=True, desc="更多工具")
        self.orca.hover(ref)  # MUST hover, not click
        time.sleep(0.8)
        dr = self.find_ref("menuitemcheckbox", DEEP_RESEARCH_RE) or \
             self.find_ref(None, DEEP_RESEARCH_RE)
        if not dr:
            raise GWError("tool_not_found", "Deep Research menu item not found")
        self.orca.click(dr)
        time.sleep(1.0)
        # verify chip
        chip = self.find_ref("button", re.compile(r"取消選取.*Deep Research|Deselect Deep Research", re.I))
        if not chip:
            raise GWError("tool_verify_failed", "Deep Research chip did not appear")
        return True

    def select_image_tool(self):
        self.select_top_tool(IMAGE_TOOL_RE)
        chip = self.find_ref("button", re.compile(r"取消選取|Deselect|顯示比例|aspect", re.I))
        if not chip:
            raise GWError("tool_verify_failed", "Image tool chip did not appear")
        return True

    def select_video_tool(self, accept_onboarding=False):
        try:
            self.select_top_tool(VIDEO_TOOL_RE)
        except GWError:
            raise
        time.sleep(0.8)
        # first-time onboarding overlay check
        ob = self.find_ref("button", ONBOARDING_RE)
        if ob:
            if not accept_onboarding:
                raise GWError("onboarding_required",
                              "Video onboarding overlay detected (立即體驗). "
                              "Re-run with --accept-video-onboarding to proceed.")
            self.orca.click(ob)
            time.sleep(1.0)
        return True

    # ---- composer / send ----
    def click_composer(self):
        ref = self.find_ref("textbox", None)
        if not ref:
            self.orca.eval(JS_DRAG_DROP_ATTACH)
            return None
        self.orca.click(ref)
        return ref

    def insert_prompt(self, prompt):
        ref = self.click_composer()
        lines = prompt.split("\n")
        for i, line in enumerate(lines):
            if line:
                self.orca.inserttext(line)
            if i < len(lines) - 1:
                self.orca.keypress("Shift+Enter")
        # readback verify: non-whitespace chars >= 90%
        time.sleep(0.4)
        want = len(re.sub(r"\s", "", prompt))
        got = len(re.sub(r"\s", "", self.state().get("composerText", "")))
        if want and got < 0.9 * want:
            raise GWError("composer_readback_failed",
                          f"Composer readback {got} chars < 90% of prompt {want}",
                          want=want, got=got)

    def clear_composer(self):
        self.click_composer()
        self.orca.keypress("Control+a")
        self.orca.keypress("Backspace")
        time.sleep(0.3)

    def click_send(self):
        ref = self.find_ref("button", SEND_RE, required=True, desc="send button")
        self.orca.click(ref)

    def send_and_confirm(self, timeout=20.0):
        """Click send exactly once, then verify submission.

        - If the page is already generating (stopCount > 0) before the
          click, refuse outright (page_busy, sent=False) — sending into a
          busy page is how duplicated/queued prompts happen.
        - The send button is clicked at most ONCE; it is never re-clicked,
          because an unconfirmed second click could double-submit.
        - If confirmation never arrives by deadline, raise
          send_unconfirmed (sent=True) — the click WAS dispatched, so the
          caller must not retry."""
        st0 = self.state()
        if st0.get("stopCount", 0) > 0:
            raise GWError("page_busy",
                          "Page is already generating; refusing to send",
                          sent=False)
        before_responses = st0.get("responseCount", 0)
        ref = self.find_ref("button", SEND_RE)
        if not ref:
            raise GWError("send_failed",
                          "Send button not found — prompt NOT sent",
                          sent=False)
        try:
            self.orca.click(ref)
            deadline = time.time() + timeout
            while time.time() < deadline:
                st = self.state()
                if st.get("stopCount", 0) > 0:
                    return True
                if not re.sub(r"\s", "", st.get("composerText", "")):
                    return True  # composer cleared -> submitted
                if st.get("responseCount", 0) > before_responses:
                    return True
                time.sleep(1.5)
        except GWError as e:
            # any failure AFTER the click was dispatched (incl. orca_timeout)
            # means the prompt may already be sent — mark sent=True so the
            # caller never double-sends
            raise GWError(e.code, e.message,
                          **{**e.detail, "sent": True})
        raise GWError("send_unconfirmed",
                      "Send click was dispatched once but submission could "
                      "not be confirmed; do NOT resend",
                      sent=True)

    # ---- attachments ----
    _GENERIC_CLOSE_RE = re.compile(
        r"close (navigation|menu|dialog|sidebar)|關閉選單|關閉.*選單|"
        r"close$", re.I)
    _ATTACH_REMOVE_RE = re.compile(
        r"移除檔案|remove file|remove attachment|移除附件|移除 .+|刪除 .+|"
        r"delete .+", re.I)

    def _attachment_chips(self):
        """(chips, scoped) — attachment chip labels currently visible.
        Prefers composer-scoped JS_COMPOSER_CHIPS; falls back to a filtered
        global snapshot (excluding generic close/nav labels) only when the
        eval returns a non-list (e.g. legacy mock)."""
        res = self.orca.eval_json(JS_COMPOSER_CHIPS)
        if isinstance(res, list):
            return set(res), True
        chips = set()
        try:
            refs = self.orca.snapshot()
        except GWError:
            refs = {}
        for meta in refs.values():
            label = _norm(meta.get("name"))
            if not label:
                continue
            if self._GENERIC_CLOSE_RE.search(label):
                continue
            if self._ATTACH_REMOVE_RE.search(label) or \
                    re.search(r"\.[a-z0-9]{2,5}\b", label, re.I):
                chips.add(label)
        return chips, False

    def _wait_attachment_ready(self, name, size_bytes, before_chips=None):
        """Poll until a NEW chip appears AND upload progressbar gone AND
        no error toast. The chip must match our filename stem, or — when
        chips are composer-scoped — simply be new since before_chips.
        A pre-existing or unrelated 'close' button is never proof."""
        before_chips = set(before_chips or ())
        stem = re.escape(os.path.splitext(name)[0][:12])
        size_mb = size_bytes / (1024 * 1024)
        deadline = time.time() + min(300.0, max(30.0, size_mb * 4 + 30))
        stem_re = re.compile(stem, re.I)
        while time.time() < deadline:
            up = self.orca.eval_json(JS_UPLOAD_STATUS) or {}
            if up.get("error"):
                raise GWError("attach_upload_error",
                              f"Upload error toast detected for '{name}'")
            cur, scoped = self._attachment_chips()
            new_chips = cur - before_chips
            chip = any(stem_re.search(c) for c in new_chips) or \
                (scoped and len(new_chips) > 0)
            if chip and not up.get("progress") and not up.get("uploading"):
                return True
            time.sleep(1.5)
        raise GWError("attach_verify_failed",
                      f"Attachment '{name}' not ready (chip/progress check timed out)")

    def _attach_native_ide(self, path):
        """Priority 1: native `orca-ide upload` (works on WSL, any size)."""
        ide = resolve_orca_ide()
        if not ide:
            return None
        self.open_tools_menu()  # inputs/menu items only exist while menu is open
        snap = run_cli_json(ide, ["snapshot", "--page", self.orca.page_id,
                                  "--interactive"], timeout=60)
        refs = (snap.get("result") or {}).get("refs", {})
        ref = None
        for r, meta in refs.items():
            if re.search(r"上傳檔案|Upload files", _norm(meta.get("name")), re.I):
                ref = r
                break
        if not ref:
            return None
        win = windows_path_for(path) if is_wsl() else path
        if not win:
            return None
        res = run_cli_json(ide, ["upload", "--page", self.orca.page_id,
                                 "--element", ref, "--files", win],
                           timeout=180)
        if res.get("ok") and (res.get("result") or {}).get("uploaded"):
            return {"method": "orca-ide"}
        return None

    def _attach_native_orca(self, path):
        """Priority 1b: native `orca upload` (non-WSL hosts)."""
        try:
            self.open_tools_menu()
            ref = self.find_ref(None, UPLOAD_FILES_RE)
            if not ref:
                return None
            self.orca.upload(ref, path)
            return {"method": "orca"}
        except GWError as e:
            if e.code == "desktop_browser_bridge_not_forwarded":
                return None
            raise

    def _attach_eval_chunked(self, path, data, mime, name):
        """Priority 2: chunked base64 -> DataTransfer (<=10MB only)."""
        b64 = base64.b64encode(data).decode()
        # file inputs are only mounted after the tools menu is opened
        has_input = self.orca.eval(
            "JSON.stringify(document.querySelectorAll('input[type=file]').length)")
        try:
            has_input = int(has_input or 0)
        except (TypeError, ValueError):
            has_input = 0
        if not has_input:
            self.open_tools_menu()
        self.orca.eval("window.__gwUploadBuf=''")
        for i in range(0, len(b64), UPLOAD_CHUNK):
            chunk = b64[i:i + UPLOAD_CHUNK]
            self.orca.eval(f"window.__gwUploadBuf=(window.__gwUploadBuf||'')+'{chunk}'")
        is_image = mime.startswith("image/")
        picker = "input[type=file][accept*='image']" if is_image else \
            "input[type=file]:not([accept*='image'])"
        js = f"""
(function(){{
  const bin = atob(window.__gwUploadBuf);
  const u8 = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
  const f = new File([u8], {json.dumps(name)}, {{type: {json.dumps(mime)}}});
  const inputs = [...document.querySelectorAll('input[type=file]')];
  let inp = document.querySelector({json.dumps(picker)}) || inputs[0];
  if (!inp) return 'no-input';
  const dt = new DataTransfer();
  dt.items.add(f);
  inp.files = dt.files;
  inp.dispatchEvent(new Event('change', {{bubbles: true}}));
  window.__gwUploadBuf = '';
  return 'ok';
}})()
""".strip()
        res = self.orca.eval(js)
        if res != "ok":
            raise GWError("attach_no_input", "No file input found on page",
                          eval_result=res)
        return {"method": "eval_chunked"}

    def attach_file(self, path):
        path = normalize_input_path(path)
        size_bytes = os.path.getsize(path)
        mime = _guess_mime(path)
        name = os.path.basename(path)
        before_chips, _ = self._attachment_chips()
        info = self._attach_native_ide(path)
        if not info:
            info = self._attach_native_orca(path)
        if not info:
            if size_bytes > EVAL_UPLOAD_MAX_BYTES:
                raise GWError("upload_too_large_for_eval",
                              f"{name} is {size_bytes} bytes; chunked eval upload "
                              f"limited to {EVAL_UPLOAD_MAX_BYTES} — install orca-ide "
                              "or run on a non-WSL host")
            # lazy: read the file only when the eval fallback actually needs it
            data = Path(path).read_bytes()
            info = self._attach_eval_chunked(path, data, mime, name)
        self._wait_attachment_ready(name, size_bytes, before_chips=before_chips)
        return {"file": name, "bytes": size_bytes, "mime": mime, **info}

    # ---- completion / extraction ----
    def is_generating(self):
        return self.state().get("stopCount", 0) > 0

    def completion_signature(self):
        st = self.state()
        return {
            "generating": st.get("stopCount", 0) > 0,
            "actions": sorted(st.get("lastActions", [])),
            "responses": st.get("responseCount", 0),
            "url": st.get("url", ""),
        }

    def wait_completion(self, timeout, is_done_extra=None,
                        poll_interval=POLL_INTERVAL, min_responses=1,
                        already_active=False):
        """Wait until not generating and signature stable across 2 polls.

        min_responses guards against returning a stale previous turn when
        continuing an existing conversation: the completion signal is only
        honored once responseCount >= min_responses. already_active marks
        generation as already underway (e.g. send_and_confirm just
        returned True), so a reset back to bare /app before the first poll
        still counts as conversation_discarded."""
        deadline = time.time() + timeout
        last_sig = None
        stable = 0
        seen_activity = bool(already_active)
        discarded_polls = 0
        while time.time() < deadline:
            sig = self.completion_signature()
            if sig["generating"] or sig["responses"] >= min_responses:
                seen_activity = True
            url = sig.get("url") or ""
            path_only = urlparse(url).path if url else ""
            if (seen_activity and not sig["generating"]
                    and sig["responses"] == 0
                    and re.search(r"/app/?$", path_only)):
                discarded_polls += 1
                if discarded_polls >= 3:
                    raise GWError(
                        "conversation_discarded",
                        "Gemini discarded/reset the in-flight conversation "
                        "back to /app", sent=True)
            else:
                discarded_polls = 0
            if is_done_extra:
                done = is_done_extra()
                if done:
                    return True
            if (not sig["generating"] and sig["actions"]
                    and sig["responses"] >= min_responses):
                if sig == last_sig:
                    stable += 1
                    if stable >= COMPLETION_STABLE_POLLS:
                        return True
                else:
                    stable = 0
                last_sig = sig
            else:
                stable = 0
                last_sig = sig
            self.detect_blocking_dialog()
            time.sleep(poll_interval)
        return False

    def answer(self):
        return self.orca.eval_json(JS_ANSWER) or {}

    # ---- image blob extraction ----
    def install_blob_tap(self, reset=False):
        return self.orca.eval(JS_INSTALL_BLOB_TAP % ("true" if reset else "false"))

    def captured_blob_index(self):
        """List captured blobs as [{url, type, size}] (no bytes)."""
        return self.orca.eval_json(JS_BLOB_INDEX) or []

    def captured_blob_count(self):
        return len(self.captured_blob_index())

    def _read_extract_buf(self, meta):
        """Pull window.__gwExtractBuf out in EXTRACT_CHUNK slices.

        Returns None when the buffer is empty or a chunk read truncated —
        never a silent partial payload. The buffer is always cleared."""
        total = int(meta.get("total") or 0)
        parts = []
        off = 0
        try:
            while off < total:
                chunk = self.orca.eval(
                    f"window.__gwExtractBuf.slice({off},{off + EXTRACT_CHUNK})")
                if not chunk:
                    break
                parts.append(chunk)
                off += len(chunk)
        finally:
            try:
                self.orca.eval("window.__gwExtractBuf=''")
            except GWError:
                pass
        joined = "".join(parts)
        if total <= 0 or len(joined) != total:
            return None
        return joined

    def fetch_captured_blob_b64(self, index):
        """Read captured blob[index] as base64 via __gwExtractBuf chunks."""
        js = f"""
(async()=>{{
  const blobs = window.__gwCapturedBlobs || [];
  const e = blobs[{index}];
  if (!e || !e.blob) return null;
  const b = e.blob;
  const buf = new Uint8Array(await b.arrayBuffer());
  let s = '';
  for (let i = 0; i < buf.length; i += 8192) s += String.fromCharCode.apply(null, buf.subarray(i, i + 8192));
  const b64 = btoa(s);
  window.__gwExtractBuf = b64;
  return JSON.stringify({{url: e.url, type: b.type, size: b.size, total: b64.length}});
}})()
""".strip()
        raw = self.orca.eval(js, timeout=120)
        if not raw:
            return None
        try:
            meta = json.loads(raw)
        except json.JSONDecodeError:
            return None
        meta["b64"] = self._read_extract_buf(meta)
        return meta

    def fetch_url_b64(self, url):
        js = f"""
(async()=>{{
  try {{
    const r = await fetch({json.dumps(url)}, {{credentials: 'include'}});
    if (!r.ok) return JSON.stringify({{error: 'http-' + r.status}});
    const buf = new Uint8Array(await r.arrayBuffer());
    let s = '';
    for (let i = 0; i < buf.length; i += 8192) s += String.fromCharCode.apply(null, buf.subarray(i, i + 8192));
    const b64 = btoa(s);
    window.__gwExtractBuf = b64;
    return JSON.stringify({{type: r.headers.get('content-type') || '', size: buf.length, total: b64.length}});
  }} catch(e) {{ return JSON.stringify({{error: String(e)}}); }}
}})()
""".strip()
        raw = self.orca.eval(js, timeout=180)
        if not raw:
            return None
        try:
            meta = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if meta.get("error"):
            return meta
        meta["b64"] = self._read_extract_buf(meta)
        return meta

    def image_via_canvas_b64(self, img_src=None):
        js = f"""
JSON.stringify((()=>{{
  const want = {json.dumps(img_src or '')};
  const imgs = [...document.querySelectorAll('model-response img')];
  const cands = imgs.filter(i => (i.src||'').startsWith('blob:') || i.naturalWidth >= 256);
  const img = want ? (cands.find(i => i.src === want) || null) : cands[0];
  if (!img) return null;
  const c = document.createElement('canvas');
  c.width = img.naturalWidth; c.height = img.naturalHeight;
  c.getContext('2d').drawImage(img, 0, 0);
  const b64 = c.toDataURL('image/png').split(',')[1];
  window.__gwExtractBuf = b64;
  return {{w: img.naturalWidth, h: img.naturalHeight, total: b64.length}};
}})())
""".strip()
        raw = self.orca.eval(js, timeout=60)
        if not raw:
            return None
        try:
            meta = json.loads(raw)
        except json.JSONDecodeError:
            return None
        meta["b64"] = self._read_extract_buf(meta)
        return meta


def _guess_mime(path):
    ext = os.path.splitext(path)[1].lower()
    return {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp",
        ".pdf": "application/pdf", ".txt": "text/plain", ".md": "text/markdown",
        ".csv": "text/csv", ".json": "application/json",
        ".m4a": "audio/mp4", ".mp3": "audio/mpeg", ".wav": "audio/wav",
        ".ogg": "audio/ogg", ".flac": "audio/flac", ".aac": "audio/aac",
        ".webm": "audio/webm", ".mp4": "video/mp4",
    }.get(ext, "application/octet-stream")


def _img_ext(mime_or_bytes):
    if isinstance(mime_or_bytes, (bytes, bytearray)):
        b = bytes(mime_or_bytes[:12])
        if b[:8] == b"\x89PNG\r\n\x1a\n":
            return ".png"
        if b[:3] == b"\xff\xd8\xff":
            return ".jpg"
        if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
            return ".webp"
        return ".bin"
    return {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(mime_or_bytes, ".png")


def valid_image_header(b):
    return bool(b) and (b[:8] == b"\x89PNG\r\n\x1a\n" or b[:3] == b"\xff\xd8\xff"
                        or (b[:4] == b"RIFF" and b[8:12] == b"WEBP"))


def valid_mp4_header(b):
    return bool(b) and len(b) > 12 and b[4:8] == b"ftyp"


def png_dimensions(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n" and len(b) >= 24:
        return int.from_bytes(b[16:20], "big"), int.from_bytes(b[20:24], "big")
    return None


def load_prompt(args):
    if getattr(args, "prompt_file", None):
        p = check_input_file(args.prompt_file)
        return Path(p).read_text(encoding="utf-8").strip()
    return (getattr(args, "prompt", None) or "").strip()


def write_state(run_dir, state):
    run_dir = check_output_path(run_dir)
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    _safe_write_text(str(Path(run_dir, "state.json")),
                     json.dumps(state, ensure_ascii=False, indent=2))


def read_state(run_dir):
    p = Path(run_dir, "state.json")
    if not p.is_file():
        raise GWError("run_not_found", f"No state.json in {run_dir}")
    return json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Subcommand implementations
# ---------------------------------------------------------------------------

def build_session(args):
    orca = OrcaClient(page_id=getattr(args, "page", None))
    sess = GeminiSession(orca, account_index=getattr(args, "account_index", None))
    if getattr(args, "new_tab", False):
        res = orca.tab_create(gemini_app_url(getattr(args, "account_index", None)))
        orca.page_id = res.get("browserPageId") or res.get("id")
        sess.created_page = orca.page_id
        orca.wait_idle(20000)
    else:
        sess.ensure_tab()
    return sess


def _finish(sess, args, result):
    if getattr(args, "close_tab", False) and sess.orca.page_id:
        try:
            sess.orca.tab_close(sess.orca.page_id)
        except GWError:
            pass
        result["tab_closed"] = True
    return result


def cmd_check(args):
    cli = resolve_orca_cli()
    sess = build_session(args)
    st = sess.state()
    logged_in = bool(st.get("hasComposer"))
    res = {
        "orca_cli": cli,
        "page_id": sess.orca.page_id,
        "url": st.get("url"),
        "title": st.get("title"),
        "logged_in": logged_in,
        "account": st.get("account"),
        "current_model_picker": st.get("pickerLabel"),
        "available_models": list(MODEL_ALIASES),
        "thinking_levels": list(THINKING_ALIASES),
        "tools": ["image", "video", "deep_research", "upload"],
        "generating": st.get("stopCount", 0) > 0,
    }
    return _finish(sess, args, ok("check", **res))


def cmd_history(args):
    sess = build_session(args)
    sess.ensure_logged_in()
    items = sess.orca.eval_json(JS_HISTORY % max(1, args.limit)) or []
    convs = []
    for it in items:
        href = it.get("href") or ""
        cid = href.split("/app/")[-1].split("?")[0] if "/app/" in href else ""
        url = href if href.startswith("http") else "https://gemini.google.com" + href
        convs.append({"title": it.get("title"), "id": cid,
                      "url": url.split("?")[0]})
    return _finish(sess, args, ok("history", conversations=convs))


def _goto_conversation(sess, conv):
    """Navigate to a conversation by url / id / title fragment."""
    if not conv:
        return
    if conv.startswith("http"):
        if not validate_gemini_url(conv, sess.account_index):
            raise GWError("invalid_conversation_url",
                          f"--conversation URL '{conv}' is not a valid "
                          f"Gemini URL for this account")
        sess.orca.goto(conv)
    elif re.fullmatch(r"[0-9a-f]{10,}", conv):
        sess.orca.goto(f"{gemini_app_url(sess.account_index)}/{conv}")
    else:
        # title fragment — find via history
        items = sess.orca.eval_json(JS_HISTORY % 50) or []
        for it in items:
            if conv.lower() in (it.get("title") or "").lower():
                href = it["href"]
                full_url = (href if href.startswith("http")
                            else "https://gemini.google.com" + href)
                if not validate_gemini_url(full_url, sess.account_index):
                    continue
                sess.orca.goto(full_url)
                break
        else:
            raise GWError("conversation_not_found", f"No conversation matching '{conv}'")
    sess.orca.wait_idle(15000)


def _save_images_from_answer(sess, ans, out_dir, prefix="img"):
    out_dir = check_output_path(out_dir)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    saved = []
    imgs = [i for i in (ans.get("images") or [])
            if (i.get("src") or "").startswith("blob:") or (i.get("w") or 0) >= 256]
    blob_index = sess.captured_blob_index()
    used_blobs = set()
    for idx, im in enumerate(imgs):
        blob_data = None
        # 1) captured blobs — match by blob URL first so multiple images
        #    never collapse onto blob 0. For blob: srcs an exact URL match
        #    is required; never fall back to an unrelated blob.
        candidates = [bi for bi, e in enumerate(blob_index)
                      if bi not in used_blobs
                      and (e.get("type") or "").startswith("image")]
        exact = [bi for bi in candidates if blob_index[bi].get("url") == im.get("src")]
        src0 = im.get("src") or ""
        has_url = src0.startswith("blob:") or src0.startswith("http")
        # a src'd image may ONLY take an exact captured-blob match —
        # grabbing an unrelated blob would save the wrong image
        try_order = exact if has_url else (exact or candidates)
        for bi in try_order:
            cand = sess.fetch_captured_blob_b64(bi)
            if cand and cand.get("b64"):
                blob_data = cand
                used_blobs.add(bi)
                break
        # 2) in-page fetch
        if not blob_data and (im.get("src") or "").startswith("http"):
            blob_data = sess.fetch_url_b64(im["src"])
            if blob_data and blob_data.get("error"):
                blob_data = None
        # 3) canvas
        b64 = None
        mime = ""
        if blob_data:
            b64, mime = blob_data["b64"], blob_data.get("type", "")
        else:
            cv = sess.image_via_canvas_b64(im.get("src"))
            if cv:
                b64, mime = cv["b64"], "image/png"
        if not b64:
            continue
        raw = base64.b64decode(b64)
        if blob_data and blob_data.get("size") is not None \
                and len(raw) != int(blob_data["size"]):
            continue  # truncated transfer — do not save
        if not valid_image_header(raw):
            continue
        fn = Path(out_dir) / f"{prefix}_{idx}{_img_ext(raw)}"
        _safe_write_bytes(str(fn), raw)
        saved.append({"path": str(fn), "bytes": len(raw),
                      "dimensions": png_dimensions(raw), "source_img": im})
    return saved


def cmd_read(args):
    sess = build_session(args)
    sess.ensure_logged_in()
    if args.conversation:
        _goto_conversation(sess, args.conversation)
    turns = sess.orca.eval_json(JS_ALL_TURNS) or {}
    resps = turns.get("responses", [])
    dom_turns = turns.get("turns") or []
    if args.last:
        resps = resps[-args.last:]
        if dom_turns:
            n_model = 0
            cut = 0
            for i in range(len(dom_turns) - 1, -1, -1):
                if dom_turns[i].get("role") == "model":
                    n_model += 1
                    if n_model == args.last:
                        cut = i
                        break
            # include the user turn immediately before the first kept
            # model turn, so each kept exchange stays paired
            if cut > 0 and dom_turns[cut - 1].get("role") == "user":
                cut -= 1
            dom_turns = dom_turns[cut:]
    images_saved = []
    if args.save_images:
        ans = {"images": []}
        for r in resps:
            ans["images"] += r.get("images", [])
        images_saved = _save_images_from_answer(sess, ans, args.save_images, "read")
    md = None
    if args.out:
        out = check_output_path(args.out)
        lines = ["# Gemini Conversation\n"]
        if dom_turns:
            for t in dom_turns:
                if t.get("role") == "user":
                    lines.append(f"## User\n\n{t.get('text', '')}\n")
                else:
                    lines.append(f"## Model\n\n{t.get('text', '')}\n")
        else:
            for q in turns.get("userQueries", []):
                lines.append(f"## User\n\n{q}\n")
            for i, r in enumerate(resps):
                lines.append(f"## Model response {i+1}\n\n{r['text']}\n")
        _safe_write_text(args.out, "\n".join(lines))
        md = out
    return _finish(sess, args, ok("read",
        url=sess.state().get("url"),
        user_queries=turns.get("userQueries", []),
        responses=[{"text": r["text"], "images": r.get("images", [])} for r in resps],
        generating=turns.get("generating", False),
        images_saved=images_saved, out=md))


def _prepare_send(sess, args, prompt, tool=None, accept_onboarding=False):
    sess.ensure_logged_in()
    sess.detect_blocking_dialog()
    if getattr(args, "fresh", False):
        sess.orca.goto(gemini_app_url(sess.account_index))
        sess.orca.wait_idle(15000)
        time.sleep(1.0)
    if getattr(args, "conversation", None):
        _goto_conversation(sess, args.conversation)
    if getattr(args, "model", None):
        sess.set_model(args.model)
    if getattr(args, "thinking", None):
        sess.set_thinking(args.thinking)
    if tool == "image":
        sess.select_image_tool()
    elif tool == "video":
        sess.select_video_tool(accept_onboarding)
    elif tool == "deep_research":
        sess.select_deep_research()
    # last boundary check before we attach anything or type the prompt
    sess.verify_page_target()
    if sess.state().get("stopCount", 0) > 0:
        raise GWError("page_busy",
                      "Page is already generating; refusing to send",
                      sent=False)
    attachments = []
    for f in getattr(args, "attach", None) or []:
        attachments.append(sess.attach_file(f))
    if getattr(args, "clear_composer", False):
        sess.clear_composer()
    elif re.sub(r"\s", "", sess.state().get("composerText", "")):
        raise GWError("composer_not_empty",
                      "Composer already contains text; pass --clear-composer to clear it first",
                      sent=False)
    sess.insert_prompt(prompt)
    return attachments


def cmd_ask(args):
    prompt = load_prompt(args)
    if not prompt:
        raise GWError("missing_prompt", "Provide --prompt or --prompt-file")
    if getattr(args, "out", None):
        _validate_output_target(args.out)  # fail fast, before browser/send
        if same_file(args.out, getattr(args, "prompt_file", None)):
            raise GWError("forbidden_output_path",
                          "Output path must not overwrite prompt file")
    sess = build_session(args)
    attachments = _prepare_send(sess, args, prompt)
    before_responses = sess.state().get("responseCount", 0)
    sess.send_and_confirm()
    with after_send():
        if not sess.wait_completion(args.timeout,
                                    min_responses=before_responses + 1,
                                    already_active=True):
            return _finish(sess, args, fail("ask", "timeout",
                f"Response not complete within {args.timeout}s — prompt WAS sent; do NOT resend, poll `read` instead.",
                sent=True))
        ans = sess.answer()
        text = ans.get("text", "")
        out = None
        if args.out:
            out = check_output_path(args.out)
            _safe_write_text(args.out, f"# Gemini Ask\n\n## Prompt\n\n{prompt}\n\n## Response\n\n{text}\n")
        return _finish(sess, args, ok("ask", sent=True, text=text,
                                      url=sess.state().get("url"),
                                      attachments=attachments, out=out))


def cmd_image(args):
    prompt = load_prompt(args)
    if not prompt:
        raise GWError("missing_prompt", "Provide --prompt or --prompt-file")
    out_dir = check_output_path(args.out_dir)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    sess = build_session(args)
    if getattr(args, "aspect_ratio", None):
        prompt = f"{prompt}（顯示比例 {args.aspect_ratio}）"
    _prepare_send(sess, args, prompt, tool="image")
    # tap AFTER _prepare_send: --fresh navigates and wipes window state
    sess.install_blob_tap(reset=True)
    before_responses = sess.state().get("responseCount", 0)
    sess.send_and_confirm()
    with after_send():
        return _image_after_send(sess, args, before_responses, out_dir)


def _image_after_send(sess, args, before_responses, out_dir):
    def extra_done():
        if sess.state().get("responseCount", 0) < before_responses + 1:
            return False
        ans = sess.answer()
        imgs = [i for i in (ans.get("images") or [])
                if (i.get("src") or "").startswith("blob:") or (i.get("w") or 0) >= 256]
        return bool(imgs) and not sess.is_generating()
    if not sess.wait_completion(args.timeout, is_done_extra=extra_done,
                                min_responses=before_responses + 1,
                                already_active=True):
        return _finish(sess, args, fail("image", "timeout",
            f"Image not ready within {args.timeout}s — prompt WAS sent (sent=true); never resend, retry read later.",
            sent=True))
    time.sleep(2)  # allow blob decode
    ans = sess.answer()
    saved = _save_images_from_answer(sess, ans, out_dir, "gemini_img")
    if not saved:
        return _finish(sess, args, fail("image", "no_image_extracted",
            "Response finished but no image could be extracted", sent=True))
    return _finish(sess, args, ok("image", sent=True, images=saved,
                                  url=sess.state().get("url"), out_dir=out_dir))


# ---- deep-research ----

def _current_url_or_none(sess):
    """Best-effort page URL; never raises (used while persisting state
    after a send, where a read failure must not lose the state)."""
    try:
        return sess.state().get("url")
    except GWError:
        return None


def _dr_result(sess, args, run_dir, status, **extra):
    state = {
        "status": status,
        "page_id": sess.orca.page_id,
        "conversation_url": _current_url_or_none(sess),
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    state.update(extra)
    write_state(run_dir, state)
    return state


def cmd_dr_start(args):
    prompt = load_prompt(args)
    if not prompt:
        raise GWError("missing_prompt", "Provide --prompt or --prompt-file")
    run_dir = check_output_path(args.run_dir)
    sess = build_session(args)
    # Deep Research runs belong in their own conversation: default to a
    # fresh /app page unless the caller explicitly bound a conversation.
    if not args.conversation and not getattr(args, "fresh", False):
        args.fresh = True
    _prepare_send(sess, args, prompt, tool="deep_research")
    before_responses = sess.state().get("responseCount", 0)
    sess.send_and_confirm()
    with after_send():
        return _dr_start_after_send(sess, args, run_dir, prompt,
                                    before_responses)


def _plan_fingerprint(plan_text, response_count):
    return {"plan_text_len": len(plan_text),
            "plan_text_hash": hashlib.sha256(
                plan_text.strip().encode("utf-8")).hexdigest(),
            "plan_response_count": response_count}


def _dr_start_after_send(sess, args, run_dir, prompt, before_responses):
    # wait for plan (response with 開始研究 button) or timeout
    deadline = time.time() + args.timeout
    plan_text = ""
    has_confirm_btn = False
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        sess.detect_blocking_dialog()
        st = sess.state()
        if st.get("responseCount", 0) < before_responses + 1:
            continue
        ans = sess.answer()
        if ans.get("text"):
            plan_text = ans["text"]
            ref = sess.find_ref("button", START_RESEARCH_RE)
            if ref:
                has_confirm_btn = True
                break
            if not sess.is_generating():
                break
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    if not plan_text.strip():
        # fail closed: never write an empty plan.md or claim success
        state = _dr_result(sess, args, run_dir, "PLAN_PENDING",
                           prompt=prompt,
                           plan_has_confirm_button=False,
                           before_responses=before_responses)
        return _finish(sess, args, fail("deep-research-start", "plan_timeout",
            "Timed out waiting for Deep Research plan — prompt WAS sent; "
            "poll status later", sent=True, **state))
    plan_path = Path(run_dir, "plan.md")
    _safe_write_text(str(plan_path), f"# Deep Research Plan\n\n{plan_text}\n")
    plan_extra = _plan_fingerprint(plan_text,
                                   sess.state().get("responseCount", 0))
    if args.auto_confirm:
        _click_and_verify_dr_confirm(sess)
        has_confirm_btn = True
        state = _dr_result(sess, args, run_dir, "RESEARCHING",
                           prompt=prompt, plan=str(plan_path),
                           plan_has_confirm_button=True, **plan_extra)
    else:
        state = _dr_result(sess, args, run_dir, "WAITING_PLAN_CONFIRM",
                           prompt=prompt, plan=str(plan_path),
                           plan_has_confirm_button=has_confirm_btn, **plan_extra)
    return _finish(sess, args, ok("deep-research-start", sent=True, **state))


def _session_for_run(args, run_dir, require_conversation=False):
    """Re-attach to a persisted run, verifying account AND conversation.

    - With a specific conversation URL: navigate there if needed, then
      require the landed page to be that conversation in this account.
    - Without one (empty or bare /app): only the run's own still-open tab
      may be used; its account is verified, and if it now shows a specific
      conversation that URL is bound into the state. If the tab is gone the
      run is not recoverable (any other tab could be another conversation).
    - require_conversation=True (fetch/confirm): the conversation URL must
      already be persisted — it is never bound from the live tab here,
      because the tab may have moved to another conversation since."""
    state = read_state(run_dir)
    sess = build_session(args)
    page_found = False
    if not getattr(args, "page", None) and state.get("page_id"):
        tab_ids = {t.get("browserPageId")
                   for t in sess.orca.tab_list()}
        if state["page_id"] in tab_ids:
            sess.orca.page_id = state["page_id"]
            page_found = True
    conv_url = state.get("conversation_url") or ""
    if conv_url and not validate_gemini_url(conv_url, sess.account_index):
        raise GWError("invalid_conversation_url",
                      f"Persisted conversation_url '{conv_url}' is not a "
                      f"valid Gemini URL for this account")
    if is_conversation_url(conv_url, sess.account_index):
        cur = sess.state().get("url") or ""
        if cur.split("?")[0] != conv_url.split("?")[0]:
            sess.orca.goto(conv_url)
            sess.orca.wait_idle(15000)
        sess.verify_page_target()
        actual = sess.state().get("url") or ""
        if (urlparse(actual).path.rstrip("/")
                != urlparse(conv_url).path.rstrip("/")):
            raise GWError("conversation_mismatch",
                          f"Expected conversation '{conv_url}' but page "
                          f"landed on '{actual}'", url=actual)
        return sess, state
    # no specific conversation recorded for this run
    if not page_found and not getattr(args, "page", None):
        raise GWError("run_not_recoverable",
                      "Run has no conversation URL and its tab is gone; "
                      "cannot tell which conversation it belongs to",
                      sent=True)
    sess.verify_page_target()
    if require_conversation:
        raise GWError("conversation_url_missing",
                      "Run has no persisted conversation URL; run `status` "
                      "first so the conversation can be bound")
    live = sess.state().get("url") or ""
    if is_conversation_url(live, sess.account_index):
        state["conversation_url"] = live
    return sess, state


def _click_and_verify_dr_confirm(sess):
    """Click 開始研究 once, then verify it registered: button gone or
    generation started within 5s (else confirm_not_registered)."""
    ref = sess.find_ref("button", START_RESEARCH_RE)
    if not ref:
        raise GWError("confirm_button_not_found",
                      "開始研究 button not found — plan may already be confirmed or page changed")
    sess.orca.click(ref)
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if sess.is_generating() or \
                not sess.find_ref("button", START_RESEARCH_RE):
            return True
        time.sleep(0.5)
    raise GWError("confirm_not_registered",
                  "Clicked 開始研究 but the button is still present and "
                  "generation did not start")


def cmd_dr_confirm(args):
    run_dir = check_output_path(args.run_dir)
    state = read_state(run_dir)
    if state.get("status") not in ("WAITING_PLAN_CONFIRM", "PLAN_PENDING"):
        raise GWError("invalid_state_transition",
                      f"Cannot confirm a run in status "
                      f"'{state.get('status')}'")
    sess, state = _session_for_run(args, run_dir, require_conversation=True)
    if state.get("status") == "PLAN_PENDING" or not state.get("plan_text_hash"):
        # start timed out before the plan arrived: fingerprint the plan that
        # is on the page NOW, before clicking, so status can later tell the
        # unchanged plan apart from the finished report
        plan_text = (sess.answer().get("text") or "").strip()
        if not plan_text:
            raise GWError("plan_not_ready",
                          "No Deep Research plan visible yet; run `status` "
                          "and confirm once the plan appears")
        _safe_write_text(str(Path(run_dir, "plan.md")),
                         f"# Deep Research Plan\n\n{plan_text}\n")
        state.update(_plan_fingerprint(plan_text,
                                       sess.state().get("responseCount", 0)))
        state["plan"] = str(Path(run_dir, "plan.md"))
    _click_and_verify_dr_confirm(sess)
    state["status"] = "RESEARCHING"
    state["confirmed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    state["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_state(run_dir, state)
    return _finish(sess, args, ok("deep-research-confirm", **state))


def _dr_progress(sess, state=None):
    st = sess.state()
    ans = sess.answer()
    generating = sess.is_generating()
    has_confirm_btn = bool(sess.find_ref("button", START_RESEARCH_RE))
    text = ans.get("text", "") or ""
    done = (not generating and not has_confirm_btn
            and bool(st.get("lastActions")) and len(text) > 200)
    if done and state and state.get("status") == "RESEARCHING":
        # an unchanged plan response is NOT the report — require new text.
        # Without a plan fingerprint we cannot tell them apart: fail closed.
        plan_hash = state.get("plan_text_hash")
        if not plan_hash:
            done = False
        else:
            cur_hash = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
            cur_resp = st.get("responseCount", 0)
            is_new_report = (cur_hash != plan_hash) or \
                (cur_resp > (state.get("plan_response_count") or 0))
            done = is_new_report
    return {"generating": generating, "text_len": len(text),
            "has_confirm_btn": has_confirm_btn,
            "done": done, "text": text}


def cmd_dr_status(args):
    run_dir = check_output_path(args.run_dir)
    sess, state = _session_for_run(args, run_dir)
    deadline = time.time() + (args.timeout if args.wait else 0)
    prog = _dr_progress(sess, state)
    while args.wait and not prog["done"] and time.time() < deadline:
        time.sleep(args.poll_interval)
        sess.detect_blocking_dialog()
        prog = _dr_progress(sess, state)
    cur = state.get("status")
    if cur == "PLAN_PENDING" and prog["text"].strip():
        # the plan arrived after start timed out — recover it now
        plan_text = prog["text"]
        _safe_write_text(str(Path(run_dir, "plan.md")),
                         f"# Deep Research Plan\n\n{plan_text}\n")
        state["plan_text_hash"] = hashlib.sha256(
            plan_text.strip().encode("utf-8")).hexdigest()
        state["plan_text_len"] = len(plan_text)
        state["plan_response_count"] = sess.state().get("responseCount", 0)
        state["plan_has_confirm_button"] = prog["has_confirm_btn"]
        state["status"] = "WAITING_PLAN_CONFIRM"
        cur = state["status"]
    # Strict transitions: only an already-RESEARCHING run may complete —
    # never jump from a pre-research status straight to COMPLETED.
    if cur == "COMPLETED":
        state["status"] = "COMPLETED"
    elif cur == "RESEARCHING":
        state["status"] = "COMPLETED" if prog["done"] else "RESEARCHING"
    elif cur in ("WAITING_PLAN_CONFIRM", "PLAN_PENDING", "ONBOARDING_REQUIRED"):
        pass  # keep pre-research status; confirm is a separate step
    elif prog["done"]:
        state["status"] = "COMPLETED"
    elif prog["generating"]:
        state["status"] = "RESEARCHING"
    state["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    state["progress"] = {k: v for k, v in prog.items() if k != "text"}
    write_state(run_dir, state)
    return _finish(sess, args, ok("deep-research-status", **state))


def cmd_dr_fetch(args):
    run_dir = check_output_path(args.run_dir)
    sess, state = _session_for_run(args, run_dir, require_conversation=True)
    if state.get("status") != "COMPLETED":
        raise GWError("not_completed",
                      f"Run status is '{state.get('status')}', not COMPLETED — refusing to fetch")
    ans = sess.answer()
    text = ans.get("text", "")
    _safe_write_text(str(Path(run_dir, "report.md")),
                     f"# Deep Research Report\n\n{text}\n")
    sources = []
    srcs = sess.orca.eval_json(
        "JSON.stringify([...document.querySelectorAll('model-response a[href]')]"
        ".map(a=>({title:(a.innerText||'').trim(),url:a.href})).filter(s=>s.url.startsWith('http')))"
    ) or []
    sources = [s for s in srcs if s.get("title")]
    _safe_write_text(str(Path(run_dir, "sources.json")),
                     json.dumps(sources, ensure_ascii=False, indent=2))
    exported = None
    if args.export_docs:
        exported = "not_attempted_no_api"  # placeholder — Docs export needs orca docs tooling
    state["fetched"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_state(run_dir, state)
    return _finish(sess, args, ok("deep-research-fetch",
        report=str(Path(run_dir, "report.md")),
        sources=str(Path(run_dir, "sources.json")),
        report_chars=len(text), source_count=len(sources),
        export_docs=exported, **{"status": state["status"]}))


# ---- video ----

def _video_candidates(sess):
    return sess.orca.eval_json(r"""
JSON.stringify((() => {
  const resps = [...document.querySelectorAll('model-response')];
  const last = resps[resps.length-1];
  const vids = last ? [...last.querySelectorAll('video')].map(v => ({src: v.currentSrc || v.src || '', rs: v.readyState})) : [];
  return {videos: vids, captured: (window.__gwCapturedBlobs||[]).length};
})())
""".strip()) or {}


def _download_video(sess, out_dir):
    out_dir = check_output_path(out_dir)
    Path(out_dir).mkdir(parents=True, exist_ok=True)

    def _save(raw, source, meta=None):
        if meta and meta.get("size") is not None \
                and len(raw) != int(meta["size"]):
            return None  # truncated transfer — never save partial video
        if not valid_mp4_header(raw):
            return None
        fn = Path(out_dir) / f"gemini_video_{int(time.time())}.mp4"
        _safe_write_bytes(str(fn), raw)
        return {"path": str(fn), "bytes": len(raw), "source": source}

    cands = _video_candidates(sess)
    srcs = [(v.get("src") or "") for v in cands.get("videos", [])]
    srcs = [s for s in srcs if s]
    blob_index = sess.captured_blob_index()

    # 1) for each current <video> src: exact captured-blob match, else
    #    in-page fetch (blob: fetch works inside the page — don't skip it)
    for src in srcs:
        for bi, e in enumerate(blob_index):
            if e.get("url") == src:
                cand = sess.fetch_captured_blob_b64(bi)
                if cand and cand.get("b64"):
                    res = _save(base64.b64decode(cand["b64"]),
                                "captured_blob", cand)
                    if res:
                        return res
        if src.startswith("blob:") or src.startswith("http"):
            res = sess.fetch_url_b64(src)
            if res and res.get("b64"):
                out = _save(base64.b64decode(res["b64"]), "fetch", res)
                if out:
                    return out

    # 2) only when the page shows no video src at all: newest captured
    #    video blob
    if not srcs:
        for bi in range(len(blob_index) - 1, -1, -1):
            e = blob_index[bi]
            if not (e.get("type") or "").startswith("video"):
                continue
            cand = sess.fetch_captured_blob_b64(bi)
            if cand and cand.get("b64"):
                res = _save(base64.b64decode(cand["b64"]),
                            "captured_blob", cand)
                if res:
                    return res
    return None


def cmd_video(args):
    prompt = load_prompt(args)
    if not prompt:
        raise GWError("missing_prompt", "Provide --prompt or --prompt-file")
    out_dir = check_output_path(args.out_dir)
    run_dir = check_output_path(args.run_dir) if args.run_dir else out_dir
    sess = build_session(args)
    try:
        _prepare_send(sess, args, prompt, tool="video",
                      accept_onboarding=args.accept_video_onboarding)
    except GWError as e:
        if e.code == "onboarding_required":
            _dr_result(sess, args, run_dir, "ONBOARDING_REQUIRED", prompt=prompt)
            return _finish(sess, args, fail("video", "onboarding_required", e.message,
                                            status="onboarding_required", sent=False))
        raise
    # tap AFTER _prepare_send: --fresh navigates and wipes window state
    sess.install_blob_tap(reset=True)
    before_responses = sess.state().get("responseCount", 0)
    sess.send_and_confirm()
    with after_send():
        return _video_after_send(sess, args, run_dir, out_dir, prompt,
                                 before_responses)


def _video_after_send(sess, args, run_dir, out_dir, prompt, before_responses):
    # every GENERATING state carries min_responses so video-fetch can
    # never mistake an older video in the same conversation for this one
    pending = {"prompt": prompt, "min_responses": before_responses + 1}
    if not args.wait:
        state = _dr_result(sess, args, run_dir, "GENERATING", **pending)
        return _finish(sess, args, ok("video", sent=True, **state))
    def vid_done():
        if sess.state().get("responseCount", 0) < before_responses + 1:
            return False
        c = _video_candidates(sess)
        ready = any((v.get("src") and v.get("rs", 0) >= 1) for v in c.get("videos", []))
        return ready and not sess.is_generating()
    if not sess.wait_completion(args.timeout, is_done_extra=vid_done,
                                poll_interval=10.0,
                                min_responses=before_responses + 1,
                                already_active=True):
        state = _dr_result(sess, args, run_dir, "GENERATING", **pending)
        return _finish(sess, args, ok("video", sent=True, timed_out=True, **state))
    dl = _download_video(sess, out_dir)
    if not dl:
        state = _dr_result(sess, args, run_dir, "GENERATING", **pending,
                           note="video ready signal seen but download failed")
        return _finish(sess, args, fail("video", "download_failed",
            "Video appeared ready but bytes could not be extracted; state persisted, retry video-fetch.",
            sent=True, **state))
    state = _dr_result(sess, args, run_dir, "COMPLETED", **pending)
    return _finish(sess, args, ok("video", sent=True, video=dl, **state))


def cmd_video_fetch(args):
    run_dir = check_output_path(args.run_dir)
    out_dir = check_output_path(args.out_dir)
    state = read_state(run_dir)
    if state.get("status") not in ("GENERATING", "COMPLETED"):
        raise GWError("invalid_state_transition",
                      f"Cannot fetch a video run in status "
                      f"'{state.get('status')}'")
    if not state.get("min_responses"):
        raise GWError("video_state_incomplete",
                      "Run state has no min_responses; cannot tell this "
                      "video apart from older ones — refusing to fetch")
    sess, state = _session_for_run(args, run_dir)
    min_resps = state.get("min_responses")
    cur_resps = sess.state().get("responseCount", 0)
    if cur_resps < int(min_resps):
        raise GWError("video_not_ready",
                      f"Only {cur_resps} responses present, waiting for "
                      f"response #{min_resps}")
    dl = _download_video(sess, out_dir)
    if not dl:
        c = _video_candidates(sess)
        if not any(v.get("src") for v in c.get("videos", [])):
            raise GWError("video_not_ready",
                          "No video element/src found yet — still generating; retry later")
        raise GWError("download_failed",
                      "Video present but bytes could not be extracted")
    state["status"] = "COMPLETED"
    state["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_state(run_dir, state)
    return _finish(sess, args, ok("video-fetch", video=dl, **state))


# ---------------------------------------------------------------------------
# Audio splitting & transcription
# ---------------------------------------------------------------------------

def clean_transcript_text(text, attachment_names):
    """Strip trailing Gemini attachment-citation lines (e.g. a lone filename
    line rendered inside .markdown citation chips)."""
    lines = (text or "").rstrip().splitlines()
    names = {os.path.basename(n).strip() for n in attachment_names or []}
    while lines:
        tail = lines[-1].strip()
        if tail and tail in names:
            lines.pop()
        else:
            break
    return "\n".join(lines).rstrip()


_AV_HELPER = r"""
import json, sys, av

def probe(src):
    c = av.open(src)
    dur = (c.duration or 0) / 1_000_000.0
    c.close()
    return {"duration_s": dur}

def split(src, segments, fmt):
    for seg in segments:
        ic = av.open(src)
        oc = av.open(seg["out"], "w", format=fmt)
        astreams = [st for st in ic.streams if st.type == "audio"]
        if not astreams:
            raise SystemExit("no audio stream")
        ist = astreams[0]
        if hasattr(oc, "add_stream_from_template"):
            ost = oc.add_stream_from_template(ist)
        else:
            ost = oc.add_stream(template=ist)
        start = float(seg["start_s"]); end = float(seg["end_s"])
        ic.seek(int(start / ist.time_base), stream=ist)
        base_pts = None; base_dts = None
        for pkt in ic.demux(ist):
            if pkt.dts is None:
                continue
            t = float(pkt.pts * ist.time_base) if pkt.pts is not None else start
            if t < start - 1e-6:
                continue
            if t >= end:
                break
            if base_pts is None:
                base_pts = pkt.pts if pkt.pts is not None else 0
                base_dts = pkt.dts if pkt.dts is not None else 0
            if pkt.pts is not None:
                pkt.pts = max(0, pkt.pts - base_pts)
            pkt.dts = max(0, pkt.dts - base_dts)
            if pkt.pts is not None and pkt.dts > pkt.pts:
                pkt.dts = pkt.pts
            pkt.stream = ost
            oc.mux(pkt)
        oc.close(); ic.close()
        if base_pts is None:
            raise SystemExit(f"empty audio segment: {seg['out']}")
    return {"ok": True}

spec = json.loads(sys.argv[1])
if spec["mode"] == "probe":
    print(json.dumps(probe(spec["src"])))
else:
    print(json.dumps(split(spec["src"], spec["segments"], spec.get("format", "ipod"))))
"""


def _av_runner():
    """Return argv prefix to run PyAV helper: [python3] or [uv,run,--with,av,python3]."""
    try:
        import av  # noqa: F401
        return [sys.executable or "python3"]
    except ImportError:
        pass
    if shutil.which("uv"):
        return ["uv", "run", "--with", "av", "python3"]
    return None


def _has_ffmpeg():
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _av_call(spec, timeout=300):
    runner = _av_runner()
    if not runner:
        raise GWError("no_audio_splitter",
                      "Need ffmpeg+ffprobe on PATH or PyAV (python3 -c 'import av' / uv)")
    proc = subprocess.run(runner + ["-", json.dumps(spec)],
                          input=_AV_HELPER, capture_output=True, text=True,
                          timeout=timeout)
    if proc.returncode != 0:
        raise GWError("audio_split_failed",
                      f"av helper failed: {(proc.stderr or proc.stdout)[-300:]}")
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        raise GWError("audio_split_failed",
                      f"av helper bad output: {proc.stdout[-200:]}")


def _probe_duration(src):
    if _has_ffmpeg():
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "csv=p=0", src], capture_output=True, text=True, timeout=60)
        try:
            return float(out.stdout.strip())
        except ValueError:
            return 0.0
    res = _av_call({"mode": "probe", "src": src})
    return float(res.get("duration_s") or 0.0)


def _container_fmt(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".m4a", ".mp4", ".aac"):
        return "ipod", ".m4a"
    if ext == ".mp3":
        return "mp3", ".mp3"
    if ext == ".wav":
        return "wav", ".wav"
    if ext == ".flac":
        return "flac", ".flac"
    if ext in (".ogg", ".webm"):
        return "ogg", ".ogg"
    return "ipod", ".m4a"


def _split_segments(src, segments, fmt, ext):
    """segments: [{start_s, end_s, out}] via ffmpeg stream-copy or PyAV remux."""
    if _has_ffmpeg():
        for seg in segments:
            proc = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-ss", str(seg["start_s"]),
                 "-t", str(seg["end_s"] - seg["start_s"]), "-i", src,
                 "-map", "0:a:0", "-c", "copy", seg["out"]],
                capture_output=True, text=True, timeout=300)
            if proc.returncode != 0:
                raise GWError("audio_split_failed",
                              f"ffmpeg failed: {proc.stderr[-300:]}")
            if not (os.path.isfile(seg["out"])
                    and os.path.getsize(seg["out"]) > 0):
                raise GWError("audio_split_failed",
                              f"ffmpeg produced empty segment: {seg['out']}")
        return
    _av_call({"mode": "split", "src": src, "segments": segments, "format": fmt},
             timeout=600)


PLAN_TOLERANCE_S = 0.1


def _compute_split_plan(size_bytes, duration_s, max_mb, max_minutes):
    """Top-level (pre-bisection) segments as [[start_s, end_s], ...].
    A single [[0, duration]] means "no split needed"."""
    target_bytes = int(max_mb * 0.95 * 1024 * 1024)
    hard_bytes = int(max_mb * 1024 * 1024)
    if size_bytes <= hard_bytes and (
            max_minutes <= 0 or duration_s <= max_minutes * 60):
        return [[0.0, duration_s]]
    if duration_s <= 0:
        # no duration probe -> cannot time-split; fail closed
        raise GWError("audio_probe_failed",
                      "Cannot determine audio duration to split")
    n_size = math.ceil(size_bytes / target_bytes)
    n_time = (math.ceil(duration_s / (max_minutes * 60.0))
              if max_minutes > 0 else 1)
    n_chunks = max(n_size, n_time)
    seg_dur = duration_s / n_chunks
    return [[seg_dur * i, duration_s if i == n_chunks - 1 else seg_dur * (i + 1)]
            for i in range(n_chunks)]


def plan_audio_split(src_path, max_mb=100.0, max_minutes=0.0):
    """Read-only: the top-level split plan split_audio_file would use."""
    src_path = normalize_input_path(src_path)
    return _compute_split_plan(os.path.getsize(src_path),
                               _probe_duration(src_path), max_mb, max_minutes)


def _plans_match(a, b):
    if not isinstance(a, list) or not isinstance(b, list) or len(a) != len(b):
        return False
    try:
        return all(abs(float(x[0]) - float(y[0])) <= PLAN_TOLERANCE_S
                   and abs(float(x[1]) - float(y[1])) <= PLAN_TOLERANCE_S
                   for x, y in zip(a, b))
    except (TypeError, ValueError, IndexError):
        return False


def split_audio_file(src_path, chunks_dir, max_mb=100.0, max_minutes=0.0,
                     _depth=0, expected_plan=None):
    """Split audio into balanced <=max_mb (and <=max_minutes) stream-copy chunks.

    Returns [{index, total, path, start_s, end_s, duration_s, bytes}].
    VBR overflow: any chunk >hard_bytes is bisected recursively (depth<=3).
    expected_plan (resume): the plan recorded by the earlier run; compared
    BEFORE any chunk file is written, so a mismatch never clobbers chunks."""
    src_path = normalize_input_path(src_path)
    chunks_dir = check_output_path(chunks_dir)
    hard_bytes = int(max_mb * 1024 * 1024)
    size_bytes = os.path.getsize(src_path)
    duration_s = _probe_duration(src_path)
    plan = _compute_split_plan(size_bytes, duration_s, max_mb, max_minutes)
    if expected_plan is not None and not _plans_match(plan, expected_plan):
        raise GWError("resume_mismatch",
                      "Audio split plan differs from the earlier run; use a "
                      "new --work-dir or omit --resume")
    Path(chunks_dir).mkdir(parents=True, exist_ok=True)

    if len(plan) == 1:
        return [{"index": 1, "total": 1, "path": src_path, "start_s": 0.0,
                 "end_s": duration_s, "duration_s": duration_s,
                 "bytes": size_bytes}]

    fmt, ext = _container_fmt(src_path)
    segments = [{"start_s": start, "end_s": end,
                 "out": str(Path(chunks_dir) /
                            f"{Path(src_path).stem}_chunk_{i+1:02d}{ext}")}
                for i, (start, end) in enumerate(plan)]
    for seg in segments:
        check_output_path(seg["out"])
        if os.path.islink(seg["out"]):
            raise GWError("forbidden_output_path",
                          f"Refusing to write through symlink: {seg['out']}")
    _split_segments(src_path, segments, fmt, ext)

    chunks = []
    for i, seg in enumerate(segments):
        if not os.path.isfile(seg["out"]):
            raise GWError("audio_split_failed",
                          f"Splitter produced no file: {seg['out']}")
        sz = os.path.getsize(seg["out"])
        if sz > hard_bytes:
            if _depth >= 3:
                raise GWError("audio_chunk_oversize",
                              f"{seg['out']} still {sz}B after {_depth} bisections")
            sub = split_audio_file(seg["out"], chunks_dir, max_mb, 0.0,
                                   _depth=_depth + 1)
            for c in sub:
                c["start_s"] += seg["start_s"]
                c["end_s"] += seg["start_s"]
            chunks.extend(sub)
        else:
            chunks.append({"path": seg["out"], "start_s": seg["start_s"],
                           "end_s": seg["end_s"],
                           "duration_s": seg["end_s"] - seg["start_s"],
                           "bytes": sz})
    for i, c in enumerate(chunks):
        c["index"], c["total"] = i + 1, len(chunks)
    return chunks


def _default_transcribe_prompt(language):
    if (language or "").startswith("zh"):
        return ("請完整逐字轉錄這段音檔的全部內容，不要摘要、不要省略任何一句話。"
                "每一段落加上 [mm:ss] 時間戳記。區分不同說話者，標記為「說話者 A」"
                "「說話者 B」（若能聽出身分請標姓名）。專有名詞、數字、中英夾雜的"
                "台灣用語請精確保留。聽不清楚的字請標記 [聽不清]。")
    return ("Transcribe this entire audio file verbatim — do not summarize or omit "
            "any sentence. Add [mm:ss] timestamps to each segment. Distinguish "
            "speakers as Speaker A / Speaker B (use names if identifiable). "
            "Preserve proper nouns, numbers, and code-switched terms exactly. "
            "Mark unclear words as [inaudible].")


def _audio_fingerprint(src):
    h = hashlib.sha256()
    with open(src, "rb") as f:
        for blk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(blk)
    return {"size": os.path.getsize(src), "sha256": h.hexdigest()}


def cmd_transcribe(args):
    src = normalize_input_path(args.audio)
    out_path = check_output_path(args.out)
    if same_file(out_path, src):
        raise GWError("forbidden_output_path",
                      "Output path must not overwrite source audio")
    if same_file(out_path, getattr(args, "prompt_file", None)):
        raise GWError("forbidden_output_path",
                      "Output path must not overwrite prompt file")
    work_dir = check_output_path(
        args.work_dir or str(Path(out_path).parent / f".transcribe_{Path(src).stem}"))
    Path(work_dir).mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    fp = _audio_fingerprint(src)
    prompt = load_prompt(args) or _default_transcribe_prompt(args.language)
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    state_path = Path(work_dir, "transcribe_state.json")

    old = None
    if state_path.is_file() and args.resume:
        # validate EVERYTHING before split_audio_file touches the chunks dir
        old = json.loads(state_path.read_text(encoding="utf-8"))
        def _mismatch():
            raise GWError("resume_mismatch",
                          "Existing transcribe_state.json does not match "
                          "current audio/settings; use a new --work-dir or "
                          "omit --resume")
        if old.get("fingerprint") != fp:
            _mismatch()
        if (old.get("max_mb") != args.max_mb
                or old.get("max_minutes") != args.max_minutes
                or old.get("model") != args.model
                or old.get("thinking") != args.thinking
                or old.get("account_index") != args.account_index
                or old.get("language") != args.language
                or old.get("prompt_hash") != prompt_hash):
            _mismatch()
        if not old.get("plan"):
            _mismatch()  # no recorded split plan -> cannot prove same chunks

    # the recorded plan (resume) or a fresh one is checked inside
    # split_audio_file BEFORE any chunk is written
    plan = (old["plan"] if old is not None
            else plan_audio_split(src, args.max_mb, args.max_minutes))
    chunks = split_audio_file(src, work_dir, args.max_mb, args.max_minutes,
                              expected_plan=plan)
    state = {"audio": src, "out": out_path, "work_dir": work_dir,
             "fingerprint": fp, "prompt_hash": prompt_hash, "plan": plan,
             "account_index": args.account_index,
             "max_mb": args.max_mb, "max_minutes": args.max_minutes,
             "language": args.language,
             "model": args.model, "thinking": args.thinking,
             "chunks": {str(c["index"]): {**c, "status": "PENDING"}
                        for c in chunks},
             "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z")}

    def _dump_state():
        _safe_write_text(str(state_path),
                         json.dumps(state, ensure_ascii=False, indent=2))

    if old is not None:
        old_chunks = old.get("chunks") or {}
        if set(old_chunks) != set(state["chunks"]):
            _mismatch()
        for k, c in state["chunks"].items():
            oc = old_chunks[k]
            if (abs(oc.get("start_s", -1) - c["start_s"]) > 0.1
                    or abs(oc.get("end_s", -1) - c["end_s"]) > 0.1):
                _mismatch()
        for k, v in old_chunks.items():
            if v.get("status") == "COMPLETED":
                cf = Path(work_dir, f"chunk_{int(k):02d}.txt")
                if cf.is_file() and cf.read_text(encoding="utf-8").strip():
                    state["chunks"][k].update(status="COMPLETED",
                                              file=str(cf))
            elif v.get("status") == "GENERATING":
                state["chunks"][k].update(
                    status="GENERATING", sent=v.get("sent", True),
                    conversation_url=v.get("conversation_url"),
                    page_id=v.get("page_id"))
    _dump_state()

    sess = build_session(args)
    attachment_names = [c["path"] for c in chunks] + [src]

    for c in chunks:
        k = str(c["index"])
        ch_state = state["chunks"][k]
        if ch_state.get("status") == "COMPLETED":
            continue
        if ch_state.get("status") == "GENERATING" and ch_state.get("sent"):
            # previously sent — NEVER resend; try to recover the
            # in-flight conversation via its persisted URL
            conv_url = ch_state.get("conversation_url") or ""
            if not (validate_gemini_url(conv_url, sess.account_index)
                    and re.search(r"/app/[0-9a-zA-Z]", conv_url)):
                raise GWError("chunk_in_flight",
                              f"Chunk {c['index']} was previously sent "
                              "(GENERATING) without a recoverable "
                              "conversation URL; refusing to resend",
                              chunk=c["index"], sent=True)
            sess.orca.goto(conv_url)
            sess.orca.wait_idle(15000)
            sess.verify_page_target()
            actual = sess.state().get("url") or ""
            if (urlparse(actual).path.rstrip("/")
                    != urlparse(conv_url).path.rstrip("/")):
                raise GWError("conversation_mismatch",
                              f"Expected conversation '{conv_url}' but page "
                              f"landed on '{actual}'", url=actual)
            done = sess.wait_completion(args.timeout, poll_interval=5.0,
                                        min_responses=1, already_active=True)
            if not done:
                ch_state["conversation_url"] = sess.state().get("url")
                _dump_state()
                return _finish(sess, args, fail("transcribe", "timeout",
                    f"Chunk {c['index']}/{c['total']} still generating — "
                    "state persisted, re-run with --resume",
                    chunk=c["index"], sent=True))
            text = clean_transcript_text(sess.answer().get("text", ""),
                                         attachment_names)
            cf = Path(work_dir, f"chunk_{c['index']:02d}.txt")
            _safe_write_text(str(cf), text)
            ch_state.update(status="COMPLETED", file=str(cf),
                            chars=len(text))
            _dump_state()
            continue
        sess.orca.goto(gemini_app_url(sess.account_index))  # fresh per chunk
        sess.orca.wait_idle(15000)
        time.sleep(1.0)
        sess.ensure_logged_in()
        sess.detect_blocking_dialog()
        if args.model:
            sess.set_model(args.model)
        if args.thinking:
            sess.set_thinking(args.thinking)
        sess.verify_page_target()
        if sess.state().get("stopCount", 0) > 0:
            raise GWError("page_busy",
                          "Page is already generating; refusing to send",
                          sent=False)
        sess.attach_file(c["path"])
        sess.insert_prompt(prompt if len(chunks) == 1 else
                           f"{prompt}\n（這是第 {c['index']}/{c['total']} 段，"
                           f"時間範圍 {int(c['start_s']//60)}:{int(c['start_s']%60):02d} "
                           f"起）")
        before = sess.state().get("responseCount", 0)

        def _persist_sent():
            # write GENERATING/sent=True FIRST (no page reads), then try to
            # add the URL best-effort — a second timeout while reading the
            # page must never leave this chunk PENDING (= resend on resume)
            ch_state.update(status="GENERATING", sent=True,
                            page_id=sess.orca.page_id)
            ch_state.setdefault("conversation_url", None)
            _dump_state()
            url = _current_url_or_none(sess)
            if url:
                ch_state["conversation_url"] = url
                _dump_state()

        try:
            sess.send_and_confirm()
        except GWError as e:
            if e.detail.get("sent"):
                _persist_sent()
            raise
        with after_send():
            _persist_sent()
            done = sess.wait_completion(args.timeout, poll_interval=5.0,
                                        min_responses=before + 1,
                                        already_active=True)
            url = _current_url_or_none(sess)
            if url:
                ch_state["conversation_url"] = url
        if not done:
            ch_state["note"] = (
                "timeout after send; do NOT resend — `read` the conversation "
                f"or resume later ({sess.state().get('url')})")
            _dump_state()
            return _finish(sess, args, fail("transcribe", "timeout",
                f"Chunk {c['index']}/{c['total']} sent but timed out — "
                "state persisted, re-run with --resume",
                chunk=c["index"], sent=True))
        text = clean_transcript_text(sess.answer().get("text", ""),
                                     attachment_names)
        cf = Path(work_dir, f"chunk_{c['index']:02d}.txt")
        _safe_write_text(str(cf), text)
        ch_state.update(status="COMPLETED", file=str(cf),
                        chars=len(text))
        state["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        _dump_state()

    # merge
    parts = []
    for c in chunks:
        cf = Path(work_dir, f"chunk_{c['index']:02d}.txt")
        body = cf.read_text(encoding="utf-8").strip() if cf.is_file() else ""
        if len(chunks) > 1:
            def _ts(sec):
                return f"{int(sec//60):02d}:{int(sec%60):02d}"
            header = (f"=== Part {c['index']}/{c['total']} "
                      f"[{_ts(c['start_s'])} - {_ts(c['end_s'])}] "
                      f"({os.path.basename(c['path'])}) ===")
            parts.append(f"{header}\n\n{body}")
        else:
            parts.append(body)
    merged = "\n\n".join(parts) + "\n"
    _safe_write_text(args.out, merged)

    if not args.keep_chunks:
        for c in chunks:
            if c["path"] != src:
                try:
                    os.unlink(c["path"])
                except OSError:
                    pass

    state["status"] = "COMPLETED"
    state["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    _dump_state()
    return _finish(sess, args, ok("transcribe",
        audio=src, chunks=len(chunks), total_chars=len(merged),
        elapsed_s=round(time.time() - t0, 1), model=args.model,
        thinking=args.thinking, account_index=args.account_index,
        out=out_path, work_dir=work_dir))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _common(p):
    p.add_argument("--json", action="store_true", help="JSON output")
    p.add_argument("--account-index", "-u", type=int,
                   default=(int(os.environ["GEMINI_ACCOUNT_INDEX"])
                            if os.environ.get("GEMINI_ACCOUNT_INDEX", "").isdigit() else None),
                   help="Google account index (gemini.google.com/u/<N>/)")
    p.add_argument("--page", help="Orca browserPageId to bind")
    p.add_argument("--new-tab", action="store_true", help="Open a fresh Gemini tab")
    p.add_argument("--close-tab", action="store_true", help="Close tab when done")


def _prompt_args(p):
    g = p.add_mutually_exclusive_group()
    g.add_argument("--prompt")
    g.add_argument("--prompt-file")


def _send_args(p):
    _prompt_args(p)
    p.add_argument("--fresh", action="store_true", help="Start a new conversation")
    p.add_argument("--conversation", help="url | id | title fragment")
    p.add_argument("--model", choices=list(MODEL_ALIASES))
    p.add_argument("--thinking", choices=list(THINKING_ALIASES))
    p.add_argument("--attach", action="append", default=[])
    p.add_argument("--timeout", type=int, default=300)


def build_parser():
    ap = argparse.ArgumentParser(prog="gemini_web",
                                 description="Drive Gemini web UI via Orca embedded browser")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check"); _common(p)

    p = sub.add_parser("history"); _common(p)
    p.add_argument("--limit", type=int, default=20)

    p = sub.add_parser("read"); _common(p)
    p.add_argument("--conversation")
    p.add_argument("--last", type=int)
    p.add_argument("--save-images")
    p.add_argument("--out")

    p = sub.add_parser("ask"); _common(p); _send_args(p)
    p.add_argument("--clear-composer", action="store_true")
    p.add_argument("--out")

    p = sub.add_parser("image"); _common(p); _send_args(p)
    p.set_defaults(timeout=240)
    p.add_argument("--aspect-ratio")
    p.add_argument("--out-dir", required=True)

    dr = sub.add_parser("deep-research")
    drsub = dr.add_subparsers(dest="dr_command", required=True)
    p = drsub.add_parser("start"); _common(p); _send_args(p)
    p.set_defaults(timeout=120)
    p.add_argument("--run-dir", required=True)
    p.add_argument("--auto-confirm", action="store_true")
    p = drsub.add_parser("confirm"); _common(p)
    p.add_argument("--run-dir", required=True)
    p = drsub.add_parser("status"); _common(p)
    p.add_argument("--run-dir", required=True)
    p.add_argument("--wait", action="store_true")
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--poll-interval", type=float, default=15)
    p = drsub.add_parser("fetch"); _common(p)
    p.add_argument("--run-dir", required=True)
    p.add_argument("--export-docs", action="store_true")

    p = sub.add_parser("video"); _common(p); _send_args(p)
    p.set_defaults(timeout=420)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--run-dir")
    p.add_argument("--accept-video-onboarding", action="store_true")
    p.add_argument("--wait", action="store_true")

    p = sub.add_parser("video-fetch"); _common(p)
    p.add_argument("--run-dir", required=True)
    p.add_argument("--out-dir", required=True)

    p = sub.add_parser("transcribe"); _common(p)
    p.add_argument("audio", help="Audio file (WSL path or C:\\... Windows path)")
    p.add_argument("--out", required=True, help="Merged transcript output (WSL path)")
    p.add_argument("--work-dir", help="Chunk/state dir (default <out>/.transcribe_<stem>)")
    p.add_argument("--max-mb", type=float, default=100.0)
    p.add_argument("--max-minutes", type=float, default=0.0)
    p.add_argument("--model", choices=list(MODEL_ALIASES))
    p.add_argument("--thinking", choices=list(THINKING_ALIASES))
    p.add_argument("--language", default="zh-TW")
    _prompt_args(p)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--keep-chunks", action="store_true")
    p.add_argument("--timeout", type=int, default=600)

    return ap


DISPATCH = {
    "transcribe": cmd_transcribe,
    "check": cmd_check,
    "history": cmd_history,
    "read": cmd_read,
    "ask": cmd_ask,
    "image": cmd_image,
    "video": cmd_video,
    "video-fetch": cmd_video_fetch,
}


def main(argv=None):
    args = build_parser().parse_args(argv)
    cmd = args.command
    try:
        if cmd == "deep-research":
            fn = {
                "start": cmd_dr_start, "confirm": cmd_dr_confirm,
                "status": cmd_dr_status, "fetch": cmd_dr_fetch,
            }[args.dr_command]
            command_name = f"deep-research-{args.dr_command}"
        else:
            fn = DISPATCH[cmd]
            command_name = cmd
        result = fn(args)
        result["command"] = command_name
        emit(result, args.json)
        return 0 if result.get("ok") else 2
    except GWError as e:
        emit(fail(getattr(args, "command", "?"), e.code, e.message, **e.detail),
             getattr(args, "json", False))
        return 2
    except KeyboardInterrupt:
        emit(fail(cmd, "interrupted", "Interrupted by user"), args.json)
        return 130


if __name__ == "__main__":
    sys.exit(main())

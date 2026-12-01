#!/usr/bin/env python3
"""Unit tests for gemini_web.py using a mock OrcaClient. No live browser needed."""

import base64
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                      / "skills" / "gemini-web" / "scripts"))
import gemini_web as gw  # noqa: E402


class MockOrca(gw.OrcaClient):
    """Scriptable fake of OrcaClient. No subprocess ever runs."""

    def __init__(self):
        self.page_id = "page-test"
        self.cli = "/fake/orca"
        self.calls = []
        self.eval_responses = {}      # substring -> value to return from eval()
        self.eval_json_responses = {} # substring -> object for eval_json()
        self.snapshots = []           # queue of refs dicts
        self.default_snapshot = {}
        self.clicked = []
        self.hovered = []
        self.inserted = []
        self.keys = []
        self.tabs = [{"browserPageId": "page-test",
                      "url": "https://gemini.google.com/app/abc"}]
        self.sentinel = {}

    # record every interaction
    def _rec(self, name, *a):
        self.calls.append((name,) + a)

    def run(self, *args, timeout=60):
        raise AssertionError("MockOrca.run should not be called directly")

    def tab_list(self):
        return self.tabs

    def tab_create(self, url):
        self._rec("tab_create", url)
        return {"browserPageId": "page-new", "url": url}

    def tab_close(self, page_id=None):
        self._rec("tab_close", page_id)
        return {}

    def goto(self, url):
        self._rec("goto", url)
        return {}

    def wait_idle(self, timeout_ms=15000):
        return {}

    def snapshot(self, interactive=True):
        if self.snapshots:
            return self.snapshots.pop(0)
        return dict(self.default_snapshot)

    def click(self, ref):
        self.clicked.append(ref)
        return {}

    def hover(self, ref):
        self.hovered.append(ref)
        return {}

    def inserttext(self, text):
        self.inserted.append(text)
        return {}

    def keypress(self, key):
        self.keys.append(key)
        return {}

    def scrollintoview(self, ref):
        return {}

    def upload(self, ref, files):
        self._rec("upload", ref, files)
        return self.sentinel.get("upload_result", {})

    def eval(self, expression, timeout=60):
        self._rec("eval", expression[:60])
        for needle, val in self.eval_responses.items():
            if needle in expression:
                return val(expression) if callable(val) else val
        return self.sentinel.get("eval_default")

    def eval_json(self, expression, timeout=60):
        for needle, val in self.eval_json_responses.items():
            if needle in expression:
                val = val(expression) if callable(val) else val
                if isinstance(val, str):
                    try:
                        return json.loads(val)
                    except json.JSONDecodeError:
                        return val
                return val
        raw = self.eval(expression, timeout=timeout)
        try:
            return json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            return raw


def base_state(**over):
    st = {
        "url": "https://gemini.google.com/app/abc", "title": "Gemini",
        "dialogs": [], "stopCount": 0, "responseCount": 1,
        "lastActions": ["複製", "答得好"],
        "pickerLabel": "開啟模式挑選器|Hydrogen",
        "composerText": "", "account": "Google 帳戶：X (x@x.com)",
        "hasComposer": True, "menuRadios": [],
    }
    st.update(over)
    return st


class ResolveTests(unittest.TestCase):
    def test_env_var_wins(self):
        cli = gw.resolve_orca_cli(
            env={"ORCA_CLI_COMMAND": "/opt/orca"},
            is_exe=lambda p: p == "/opt/orca")
        self.assertEqual(cli, "/opt/orca")

    def test_home_cli_fallback(self):
        home = os.path.expanduser("~/.orca/cli/bin/orca")
        cli = gw.resolve_orca_cli(env={}, is_exe=lambda p: p == home)
        self.assertEqual(cli, home)

    def test_orca_ide_then_orca(self):
        cli = gw.resolve_orca_cli(
            env={}, is_exe=lambda p: False,
            which=lambda n: "/usr/local/bin/orca-ide" if n == "orca-ide" else None)
        self.assertEqual(cli, "/usr/local/bin/orca-ide")

    def test_gnome_orca_rejected(self):
        with self.assertRaises(gw.GWError) as cm:
            gw.resolve_orca_cli(
                env={}, is_exe=lambda p: False,
                which=lambda n: "/usr/bin/orca" if n == "orca" else None,
                realpath=lambda p: p)
        self.assertEqual(cm.exception.code, "orca_cli_not_found")

    def test_orca_symlink_to_gnome_rejected(self):
        with self.assertRaises(gw.GWError):
            gw.resolve_orca_cli(
                env={}, is_exe=lambda p: False,
                which=lambda n: "/usr/local/bin/orca" if n == "orca" else None,
                realpath=lambda p: "/usr/bin/orca")


class PathGuardTests(unittest.TestCase):
    def test_mnt_c_rejected(self):
        with self.assertRaises(gw.GWError) as cm:
            gw.check_output_path("/mnt/c/Users/example/Desktop/x")
        self.assertEqual(cm.exception.code, "forbidden_output_path")

    def test_mnt_c_symlink_rejected(self):
        # realpath of a /mnt/c path stays /mnt/c
        with self.assertRaises(gw.GWError):
            gw.check_output_path("/mnt/c/foo/../c/x")

    def test_wsl_path_ok(self):
        self.assertTrue(gw.check_output_path("/tmp/x").startswith("/tmp"))

    def test_missing_input(self):
        with self.assertRaises(gw.GWError) as cm:
            gw.check_input_file("/nonexistent-xyz")
        self.assertEqual(cm.exception.code, "input_file_missing")


class DialogGuardTests(unittest.TestCase):
    def test_blocking_dialog_fails_closed(self):
        mo = MockOrca()
        mo.eval_json_responses["stopBtns"] = json.dumps(base_state(
            dialogs=[{"title": "升級", "text": "升級到 Pro", "buttons": ["升級"]}]))
        sess = gw.GeminiSession(mo)
        with self.assertRaises(gw.GWError) as cm:
            sess.detect_blocking_dialog()
        self.assertEqual(cm.exception.code, "blocked_by_dialog")

    def test_login_wall(self):
        mo = MockOrca()
        mo.eval_json_responses["stopBtns"] = json.dumps(base_state(hasComposer=False))
        sess = gw.GeminiSession(mo)
        with self.assertRaises(gw.GWError) as cm:
            sess.ensure_logged_in()
        self.assertEqual(cm.exception.code, "login_required")


class ModelThinkingTests(unittest.TestCase):
    def test_model_select_verified(self):
        mo = MockOrca()
        mo.default_snapshot = {
            "e1": {"name": "開啟模式挑選器", "role": "button"},
            "e2": {"name": "Hydrogen（快速）", "role": "menuitemradio"},
        }
        mo.eval_json_responses["stopBtns"] = json.dumps(
            base_state(pickerLabel="開啟模式挑選器|Hydrogen"))
        sess = gw.GeminiSession(mo)
        label = sess.set_model("hydrogen")
        self.assertIn("Hydrogen", label)
        self.assertIn("e2", mo.clicked)

    def test_model_verify_mismatch_fails_closed(self):
        mo = MockOrca()
        mo.default_snapshot = {
            "e1": {"name": "開啟模式挑選器", "role": "button"},
            "e2": {"name": "Carbon（Pro）", "role": "menuitemradio"},
        }
        # picker label stubbornly says Hydrogen after click
        mo.eval_json_responses["stopBtns"] = json.dumps(
            base_state(pickerLabel="開啟模式挑選器|Hydrogen"))
        sess = gw.GeminiSession(mo)
        with self.assertRaises(gw.GWError) as cm:
            sess.set_model("carbon")
        self.assertEqual(cm.exception.code, "model_verify_failed")

    def test_thinking_uses_hover_not_click(self):
        mo = MockOrca()
        mo.default_snapshot = {
            "e1": {"name": "開啟模式挑選器", "role": "button"},
            "e2": {"name": "思考程度", "role": "menuitemradio"},
            "e3": {"name": "低", "role": "menuitemradio"},
        }
        mo.eval_json_responses["stopBtns"] = json.dumps(base_state())
        sess = gw.GeminiSession(mo)
        sess.set_thinking("low")
        self.assertIn("e2", mo.hovered)
        self.assertNotIn("e2", mo.clicked)
        self.assertIn("e3", mo.clicked)

    def test_deep_research_uses_hover_and_chip(self):
        mo = MockOrca()
        snaps = [
            {"e1": {"name": "上傳與工具", "role": "button"}},
            {"e2": {"name": "更多工具", "role": "menuitem"}},
            {"e3": {"name": "Deep Research", "role": "menuitemcheckbox"}},
            {"e4": {"name": "取消選取「Deep Research」", "role": "button"}},
        ]
        mo.snapshots = snaps
        sess = gw.GeminiSession(mo)
        self.assertTrue(sess.select_deep_research())
        self.assertIn("e2", mo.hovered)
        self.assertIn("e3", mo.clicked)


class ComposerTests(unittest.TestCase):
    def test_multiline_insert_and_readback(self):
        mo = MockOrca()
        mo.default_snapshot = {"e1": {"name": "", "role": "textbox"}}
        prompt = "第一行\nsecond line\n第三行"
        mo.eval_json_responses["stopBtns"] = json.dumps(
            base_state(composerText="第一行\nsecond line\n第三行"))
        sess = gw.GeminiSession(mo)
        sess.insert_prompt(prompt)
        self.assertEqual(mo.inserted, ["第一行", "second line", "第三行"])
        self.assertEqual(mo.keys, ["Shift+Enter", "Shift+Enter"])

    def test_readback_mismatch_fails(self):
        mo = MockOrca()
        mo.default_snapshot = {"e1": {"name": "", "role": "textbox"}}
        mo.eval_json_responses["stopBtns"] = json.dumps(base_state(composerText="x"))
        sess = gw.GeminiSession(mo)
        with self.assertRaises(gw.GWError) as cm:
            sess.insert_prompt("a" * 200)
        self.assertEqual(cm.exception.code, "composer_readback_failed")


class AttachTests(unittest.TestCase):
    def test_chunked_upload_and_chip_verify(self):
        mo = MockOrca()
        mo.default_snapshot = {"e9": {"name": "移除 secret_test", "role": "button"}}
        mo.eval_json_responses["stopBtns"] = json.dumps(base_state())
        mo.eval_json_responses["progressbar"] = json.dumps(
            {"progress": 0, "uploading": False, "error": False})
        mo.sentinel["eval_default"] = "1"  # one file input already present
        mo.eval_responses["dt.items.add"] = "ok"
        with tempfile.NamedTemporaryFile("wb", suffix=".txt", delete=False) as f:
            f.write(b"SECRET_TEST_CODE=DF-7492-OK" * 5000)  # >128KB -> multi-chunk
            path = f.name
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw, "resolve_orca_ide", lambda: None),                 mock.patch.object(gw.GeminiSession, "_attach_native_orca",
                                  lambda s, p: None):
            info = sess.attach_file(path)
        self.assertEqual(info["mime"], "text/plain")
        chunks = [c for c in mo.calls if c[0] == "eval" and "__gwUploadBuf" in c[1]]
        self.assertGreater(len(chunks), 1)  # init + >=1 data chunk
        os.unlink(path)

    def test_attach_chip_timeout(self):
        mo = MockOrca()
        mo.eval_json_responses["stopBtns"] = json.dumps(base_state())
        mo.eval_json_responses["progressbar"] = json.dumps(
            {"progress": 0, "uploading": False, "error": False})
        mo.sentinel["eval_default"] = "1"  # one file input already present
        mo.eval_responses["dt.items.add"] = "ok"
        with tempfile.NamedTemporaryFile("wb", suffix=".txt", delete=False) as f:
            f.write(b"hello")
            path = f.name
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw, "resolve_orca_ide", lambda: None),                 mock.patch.object(gw.GeminiSession, "_attach_native_orca",
                                  lambda s, p: None),                 mock.patch.object(gw.time, "sleep", lambda s: None), \
                mock.patch.object(gw.time, "time",
                                  side_effect=[0] + list(range(1, 400))):
            with self.assertRaises(gw.GWError) as cm:
                sess.attach_file(path)
        self.assertEqual(cm.exception.code, "attach_verify_failed")
        os.unlink(path)


PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


class ImageFlowTests(unittest.TestCase):
    def _sess(self):
        mo = MockOrca()
        mo.eval_json_responses["stopBtns"] = json.dumps(base_state())
        return mo, gw.GeminiSession(mo)

    def _install_slice_handler(self, mo):
        """Serve __gwExtractBuf.slice slices for whichever blob meta was read."""
        if not hasattr(mo, "blob_b64s"):
            mo.blob_b64s = {}
            mo.pending_idx = [None]
        st = {"b64": "", "off": -1}

        def handler(expr):
            m = re.search(r"slice\((\d+),(\d+)\)", expr)
            if not m:
                return ""
            want = int(m.group(1))
            if want == 0 or st["off"] != want:
                st["b64"] = mo.blob_b64s.get(mo.pending_idx[0], "")
                st["off"] = want
            chunk = st["b64"][want:int(m.group(2))]
            st["off"] = want + len(chunk)
            return chunk
        mo.eval_responses["gwExtractBuf.slice"] = handler

    def _stub_blob(self, mo, idx, url, mime, payload):
        """Stub one captured blob: meta sets pending_idx; slices read its b64."""
        self._install_slice_handler(mo)
        b64 = base64.b64encode(payload).decode()
        mo.blob_b64s[idx] = b64

        def meta(expr, _i=idx, _u=url, _m=mime, _n=len(payload), _t=len(b64)):
            mo.pending_idx[0] = _i
            return json.dumps({"url": _u, "type": _m, "size": _n, "total": _t})
        mo.eval_responses[f"blobs[{idx}]"] = meta
        return b64

    def test_blob_extraction_and_png_header(self):
        mo, sess = self._sess()
        b64 = self._stub_blob(mo, 0, "blob:x", "image/png", PNG_1PX)
        blob = sess.fetch_captured_blob_b64(0)
        raw = base64.b64decode(blob["b64"])
        self.assertTrue(gw.valid_image_header(raw))
        self.assertEqual(gw.png_dimensions(raw), (1, 1))
        self.assertEqual(blob["b64"], b64)

    def test_chunked_extract_buf(self):
        """base64 > EXTRACT_CHUNK is reassembled from multiple slice evals."""
        mo, sess = self._sess()
        payload = PNG_1PX * 3000  # ~200KB -> multi-chunk when encoded
        self._stub_blob(mo, 0, "blob:x", "image/png", payload)
        blob = sess.fetch_captured_blob_b64(0)
        self.assertEqual(base64.b64decode(blob["b64"]), payload)
        slices = [c for c in mo.calls if "gwExtractBuf.slice" in c[1]]
        self.assertGreaterEqual(len(slices), 1)
        # buffer cleared after read
        self.assertTrue(any("gwExtractBuf=''" in c[1] for c in mo.calls))

    def test_canvas_fallback(self):
        mo, sess = self._sess()
        b64 = base64.b64encode(PNG_1PX).decode()
        mo.eval_responses["toDataURL"] = json.dumps(
            {"w": 1408, "h": 768, "total": len(b64)})
        mo.eval_responses["gwExtractBuf.slice"] = lambda e: b64
        cv = sess.image_via_canvas_b64("blob:x")
        self.assertEqual((cv["w"], cv["h"]), (1408, 768))
        self.assertEqual(base64.b64decode(cv["b64"]), PNG_1PX)

    def test_save_images_writes_to_wsl_dir(self):
        mo, sess = self._sess()
        mo.eval_json_responses["__gwCapturedBlobs||[]).map"] = [
            {"url": "blob:x", "type": "image/png", "size": len(PNG_1PX)}]
        self._stub_blob(mo, 0, "blob:x", "image/png", PNG_1PX)
        with tempfile.TemporaryDirectory() as d:
            saved = gw._save_images_from_answer(
                sess, {"images": [{"src": "blob:x", "w": 1408, "h": 768}]}, d)
            self.assertEqual(len(saved), 1)
            data = Path(saved[0]["path"]).read_bytes()
            self.assertTrue(gw.valid_image_header(data))
            self.assertTrue(saved[0]["path"].startswith(d))

    def test_images_match_blob_by_url(self):
        """Two images map to their own captured blob, never both blob 0."""
        mo, sess = self._sess()
        png2 = PNG_1PX[:-20] + b"DIFFERENT_CONTENT_HERE!" + PNG_1PX[-4:]
        mo.eval_json_responses["__gwCapturedBlobs||[]).map"] = [
            {"url": "blob:a", "type": "image/png", "size": len(PNG_1PX)},
            {"url": "blob:b", "type": "image/png", "size": len(png2)}]
        self._stub_blob(mo, 0, "blob:a", "image/png", PNG_1PX)
        self._stub_blob(mo, 1, "blob:b", "image/png", png2)
        with tempfile.TemporaryDirectory() as d:
            saved = gw._save_images_from_answer(
                sess, {"images": [{"src": "blob:b", "w": 1408, "h": 768},
                                  {"src": "blob:a", "w": 1408, "h": 768}]}, d)
            self.assertEqual(len(saved), 2)
            self.assertEqual(Path(saved[0]["path"]).read_bytes(), png2)
            self.assertEqual(Path(saved[1]["path"]).read_bytes(), PNG_1PX)

    def test_save_images_rejects_mnt_c(self):
        mo, sess = self._sess()
        with self.assertRaises(gw.GWError):
            gw._save_images_from_answer(sess, {"images": []}, "/mnt/c/x")


class FakeArgs:
    def __init__(self, **kw):
        base = dict(json=True, page=None, new_tab=False, close_tab=False,
                    prompt="p", prompt_file=None, fresh=False, conversation=None,
                    model=None, thinking=None, attach=[], clear_composer=False,
                    timeout=5, out=None, out_dir=None, run_dir=None,
                    auto_confirm=False, wait=False, poll_interval=0.01,
                    accept_video_onboarding=False, export_docs=False,
                    aspect_ratio=None, last=None, save_images=None, limit=5)
        base.update(kw)
        self.__dict__.update(base)


def dr_sess(mo, state_over=None, answer_text="plan text", start_btn=True):
    # responseCount: 1 on the first state() call (pre-send baseline), 2 after
    calls = [0]

    def fn(expr):
        calls[0] += 1
        over = dict(state_over or {})
        over.setdefault("responseCount", 1 if calls[0] <= 1 else 2)
        return json.dumps(base_state(**over))
    mo.eval_json_responses["stopBtns"] = fn
    mo.eval_json_responses["md.innerText"] = json.dumps(
        {"text": answer_text, "found": True, "images": [], "videos": []})
    if start_btn:
        mo.default_snapshot = {"e7": {"name": "開始研究", "role": "button"}}


class DeepResearchTests(unittest.TestCase):
    def _run(self, argv_args, mo):
        with mock.patch.object(gw.OrcaClient, "__init__", lambda s, **k: None):
            pass

    def _patch_build(self, mo):
        return mock.patch.object(gw, "build_session", lambda a: gw.GeminiSession(mo))

    def test_start_writes_plan_and_waiting_state(self):
        mo = MockOrca()
        dr_sess(mo)
        with tempfile.TemporaryDirectory() as d, self._patch_build(mo):
            args = FakeArgs(run_dir=d, attach=[])
            with mock.patch.object(gw, "_prepare_send",
                                   lambda s, a, p, tool=None, accept_onboarding=False: []), \
                 mock.patch.object(gw.GeminiSession, "send_and_confirm", lambda s: True), \
                 mock.patch.object(gw.time, "sleep", lambda x: None):
                res = gw.cmd_dr_start(args)
            self.assertTrue(res["ok"])
            self.assertEqual(res["result"]["status"], "WAITING_PLAN_CONFIRM")
            state = json.loads(Path(d, "state.json").read_text())
            self.assertEqual(state["status"], "WAITING_PLAN_CONFIRM")
            self.assertIn("plan text", Path(d, "plan.md").read_text())

    def test_confirm_transitions_to_researching(self):
        mo = MockOrca()
        dr_sess(mo)
        with tempfile.TemporaryDirectory() as d, self._patch_build(mo):
            gw.write_state(d, {"status": "WAITING_PLAN_CONFIRM",
                               "conversation_url": "https://gemini.google.com/app/abc"})
            res = gw.cmd_dr_confirm(FakeArgs(run_dir=d))
            self.assertTrue(res["ok"])
            self.assertEqual(res["result"]["status"], "RESEARCHING")
            self.assertIn("e7", mo.clicked)

    def test_fetch_refuses_when_not_completed(self):
        mo = MockOrca()
        dr_sess(mo)
        with tempfile.TemporaryDirectory() as d, self._patch_build(mo):
            gw.write_state(d, {"status": "RESEARCHING",
                               "conversation_url": "https://gemini.google.com/app/abc"})
            with self.assertRaises(gw.GWError) as cm:
                gw.cmd_dr_fetch(FakeArgs(run_dir=d))
            self.assertEqual(cm.exception.code, "not_completed")

    def test_full_state_machine(self):
        mo = MockOrca()
        dr_sess(mo, answer_text="x" * 500)
        with tempfile.TemporaryDirectory() as d, self._patch_build(mo):
            gw.write_state(d, {"status": "RESEARCHING",
                               "conversation_url": "https://gemini.google.com/app/abc"})
            res = gw.cmd_dr_status(FakeArgs(run_dir=d))
            self.assertEqual(res["result"]["status"], "COMPLETED")
            res = gw.cmd_dr_fetch(FakeArgs(run_dir=d))
            self.assertTrue(res["ok"])
            self.assertTrue(Path(d, "report.md").is_file())
            self.assertTrue(Path(d, "sources.json").is_file())


class VideoTests(unittest.TestCase):
    def test_onboarding_fail_closed(self):
        mo = MockOrca()
        dr_sess(mo)
        mo.default_snapshot = {"e1": {"name": "立即體驗", "role": "button"}}
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw.GeminiSession, "select_top_tool", lambda s, r: None):
            with self.assertRaises(gw.GWError) as cm:
                sess.select_video_tool(accept_onboarding=False)
            self.assertEqual(cm.exception.code, "onboarding_required")
            # accept -> clicks it
            sess.select_video_tool(accept_onboarding=True)
            self.assertIn("e1", mo.clicked)

    def test_generating_state_persisted(self):
        mo = MockOrca()
        dr_sess(mo)
        mo.eval_json_responses["__gwCapturedBlobs"] = json.dumps(
            {"videos": [], "captured": 0})
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(gw, "build_session", lambda a: gw.GeminiSession(mo)):
            args = FakeArgs(out_dir=d, run_dir=d, wait=False, attach=[])
            with mock.patch.object(gw, "_prepare_send",
                                   lambda s, a, p, tool=None, accept_onboarding=False: []), \
                 mock.patch.object(gw.GeminiSession, "send_and_confirm", lambda s: True), \
                 mock.patch.object(gw.GeminiSession, "install_blob_tap", lambda s, reset=False: "installed"):
                res = gw.cmd_video(args)
            self.assertTrue(res["ok"])
            self.assertEqual(res["result"]["status"], "GENERATING")
            state = json.loads(Path(d, "state.json").read_text())
            self.assertEqual(state["status"], "GENERATING")
            self.assertIn("conversation_url", state)

    def test_mp4_header_validation(self):
        self.assertTrue(gw.valid_mp4_header(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 8))
        self.assertFalse(gw.valid_mp4_header(PNG_1PX))

    def test_video_fetch_downloads_mp4(self):
        mo = MockOrca()
        mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100
        b64 = base64.b64encode(mp4).decode()
        mo.eval_json_responses["__gwCapturedBlobs||[]).map"] = [
            {"url": "blob:v", "type": "video/mp4", "size": len(mp4)}]
        mo.eval_responses["blobs[0]"] = json.dumps(
            {"url": "blob:v", "type": "video/mp4", "size": len(mp4),
             "total": len(b64)})
        mo.eval_responses["gwExtractBuf.slice"] = lambda e: b64
        dr_sess(mo)
        sess = gw.GeminiSession(mo)
        with tempfile.TemporaryDirectory() as d:
            dl = gw._download_video(sess, d)
            self.assertIsNotNone(dl)
            self.assertTrue(gw.valid_mp4_header(Path(dl["path"]).read_bytes()))


class AskSafetyTests(unittest.TestCase):
    def test_timeout_after_send_never_resends(self):
        mo = MockOrca()
        # always generating -> wait_completion times out
        mo.eval_json_responses["stopBtns"] = json.dumps(
            base_state(stopCount=1, lastActions=[]))
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(gw, "build_session", lambda a: gw.GeminiSession(mo)):
            args = FakeArgs(timeout=0, attach=[])
            with mock.patch.object(gw, "_prepare_send",
                                   lambda s, a, p, tool=None, accept_onboarding=False: []), \
                 mock.patch.object(gw.GeminiSession, "send_and_confirm", lambda s: True), \
                 mock.patch.object(gw.time, "sleep", lambda x: None):
                res = gw.cmd_ask(args)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"]["code"], "timeout")
            self.assertTrue(res["error"]["detail"].get("sent"))
            self.assertIn("do NOT resend", res["error"]["message"])

    def test_completion_requires_stable_actions(self):
        mo = MockOrca()
        seq = [
            base_state(stopCount=1, lastActions=[]),
            base_state(stopCount=0, lastActions=["複製"]),
            base_state(stopCount=0, lastActions=["複製"]),
            base_state(stopCount=0, lastActions=["複製"]),
        ]
        idx = [0]

        def fn(expr):
            i = min(idx[0], len(seq) - 1)
            idx[0] += 1
            return json.dumps(seq[i])
        mo.eval_json_responses["stopBtns"] = fn
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw.time, "sleep", lambda x: None):
            self.assertTrue(sess.wait_completion(60))


class CLITests(unittest.TestCase):
    def test_parser_subcommands(self):
        ap = gw.build_parser()
        a = ap.parse_args(["ask", "--prompt", "hi", "--model", "hydrogen",
                           "--thinking", "low", "--json"])
        self.assertEqual(a.command, "ask")
        a = ap.parse_args(["deep-research", "start", "--prompt", "x",
                           "--run-dir", "/tmp/dr"])
        self.assertEqual(a.dr_command, "start")
        a = ap.parse_args(["video", "--prompt", "x", "--out-dir", "/tmp/v",
                           "--wait"])
        self.assertTrue(a.wait)


class StaleTurnTests(unittest.TestCase):
    """min_responses prevents returning the previous turn's answer."""

    def test_wait_completion_ignores_stale_response(self):
        mo = MockOrca()
        # existing turn-1 response with actions, not generating
        stale = base_state(stopCount=0, lastActions=["複製"], responseCount=1)
        mo.eval_json_responses["stopBtns"] = json.dumps(stale)
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw.time, "sleep", lambda x: None),                 mock.patch.object(gw.time, "time",
                                  side_effect=[0, 1, 2, 3, 100]):
            self.assertFalse(sess.wait_completion(60, min_responses=2))

    def test_wait_completion_accepts_new_response(self):
        mo = MockOrca()
        seq = [
            base_state(stopCount=1, lastActions=[], responseCount=1),
            base_state(stopCount=0, lastActions=["複製"], responseCount=2),
            base_state(stopCount=0, lastActions=["複製"], responseCount=2),
            base_state(stopCount=0, lastActions=["複製"], responseCount=2),
        ]
        idx = [0]

        def fn(expr):
            i = min(idx[0], len(seq) - 1)
            idx[0] += 1
            return json.dumps(seq[i])
        mo.eval_json_responses["stopBtns"] = fn
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw.time, "sleep", lambda x: None):
            self.assertTrue(sess.wait_completion(60, min_responses=2))

    def test_ask_passes_min_responses(self):
        mo = MockOrca()
        captured = {}

        def fake_wait(self, timeout, is_done_extra=None,
                      poll_interval=0, min_responses=1):
            captured["min_responses"] = min_responses
            return True
        mo.eval_json_responses["stopBtns"] = json.dumps(
            base_state(responseCount=3))
        mo.eval_json_responses["md.innerText"] = json.dumps(
            {"text": "ok", "found": True, "images": [], "videos": []})
        with mock.patch.object(gw, "build_session", lambda a: gw.GeminiSession(mo)),                 mock.patch.object(gw, "_prepare_send", lambda *a, **k: []),                 mock.patch.object(gw.GeminiSession, "send_and_confirm", lambda s: True),                 mock.patch.object(gw.GeminiSession, "wait_completion", fake_wait):
            res = gw.cmd_ask(FakeArgs())
        self.assertTrue(res["ok"])
        self.assertEqual(captured["min_responses"], 4)  # 3 + 1


class ImeRetryTests(unittest.TestCase):
    IME_MSG = ("CDP error (Input.dispatchMouseEvent): The user is typing "
               "with an input method in Orca, so the input was not sent "
               "to keep their unfinished text. Retry in a moment.")

    def _proc(self, payload):
        return mock.Mock(stdout=json.dumps(payload), stderr="")

    def test_ime_guard_retries_then_succeeds(self):
        client = gw.OrcaClient(cli="/fake/orca", ime_retries=5, ime_delay=0)
        ime = {"ok": False, "error": {"code": "browser_error",
                                      "message": self.IME_MSG}}
        okr = {"ok": True, "result": {"x": 1}}
        seq = [self._proc(ime), self._proc(ime), self._proc(okr)]
        calls = []

        def fake_run(cmd, capture_output=True, text=True, timeout=60):
            calls.append(cmd)
            return seq.pop(0)
        with mock.patch.object(gw.subprocess, "run", fake_run):
            res = client.run("state")
        self.assertEqual(res, {"x": 1})
        self.assertEqual(len(calls), 3)

    def test_other_browser_error_not_retried(self):
        client = gw.OrcaClient(cli="/fake/orca", ime_retries=5, ime_delay=0)
        err = {"ok": False, "error": {"code": "browser_error",
                                      "message": "boom"}}
        calls = []

        def fake_run(cmd, capture_output=True, text=True, timeout=60):
            calls.append(cmd)
            return self._proc(err)
        with mock.patch.object(gw.subprocess, "run", fake_run):
            with self.assertRaises(gw.GWError) as cm:
                client.run("state")
        self.assertEqual(cm.exception.code, "browser_error")
        self.assertEqual(len(calls), 1)


class ConversationDiscardedTests(unittest.TestCase):
    def test_discarded_back_to_app_fails_fast(self):
        mo = MockOrca()
        sess = gw.GeminiSession(mo)
        polls = {"n": 0}

        def fake_sig(s):
            polls["n"] += 1
            if polls["n"] == 1:
                return {"generating": True, "actions": [], "responses": 0,
                        "url": "https://gemini.google.com/u/1/app/abc123"}
            return {"generating": False, "actions": [], "responses": 0,
                    "url": "https://gemini.google.com/u/1/app"}
        with mock.patch.object(gw.GeminiSession, "completion_signature",
                               fake_sig), \
             mock.patch.object(gw.time, "sleep", lambda x: None):
            with self.assertRaises(gw.GWError) as cm:
                sess.wait_completion(60, poll_interval=0)
        self.assertEqual(cm.exception.code, "conversation_discarded")
        self.assertTrue(cm.exception.detail.get("sent"))

    def test_fresh_app_page_without_activity_not_discarded(self):
        mo = MockOrca()
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw.GeminiSession, "completion_signature",
                lambda s: {"generating": False, "actions": [],
                           "responses": 0,
                           "url": "https://gemini.google.com/u/1/app"}), \
             mock.patch.object(gw.time, "sleep", lambda x: None), \
             mock.patch.object(gw.time, "time", side_effect=[0, 1, 2, 3, 100]):
            self.assertFalse(sess.wait_completion(60, poll_interval=0))


class ComposerGuardTests(unittest.TestCase):
    def test_composer_not_empty_fails_closed(self):
        mo = MockOrca()
        mo.eval_json_responses["stopBtns"] = json.dumps(
            base_state(composerText="leftover draft"))
        sess = gw.GeminiSession(mo)
        args = FakeArgs(clear_composer=False, attach=[])
        with self.assertRaises(gw.GWError) as cm:
            gw._prepare_send(sess, args, "prompt")
        self.assertEqual(cm.exception.code, "composer_not_empty")
        self.assertFalse(cm.exception.detail.get("sent", True))

    def test_composer_empty_ok(self):
        mo = MockOrca()
        mo.default_snapshot = {"e1": {"name": "", "role": "textbox"}}
        mo.eval_json_responses["stopBtns"] = json.dumps(
            base_state(composerText="   "))
        sess = gw.GeminiSession(mo)
        prompt = "hi"
        calls = [0]

        def fn(expr):
            calls[0] += 1
            # state() calls: login check, dialog check, not-empty guard,
            # then composer readback after insertion
            return json.dumps(base_state(
                composerText=" " if calls[0] <= 3 else prompt))
        mo.eval_json_responses["stopBtns"] = fn
        gw._prepare_send(sess, FakeArgs(attach=[]), prompt)


class OutputPathTests(unittest.TestCase):
    def test_mnt_c_exact(self):
        with self.assertRaises(gw.GWError):
            gw.check_output_path("/mnt/c")

    def test_mnt_c_case_insensitive(self):
        with self.assertRaises(gw.GWError):
            gw.check_output_path("/MNT/C/Users/x")


class OrcaArgsTests(unittest.TestCase):
    def test_tab_close_no_duplicate_page(self):
        c = gw.OrcaClient(cli="/fake/orca", page_id="p1")
        a = c._args("tab", "close", "--page", "p2", include_page=False)
        self.assertEqual(a.count("--page"), 1)
        self.assertIn("p2", a)
        self.assertNotIn("p1", a)

    def test_tab_close_falls_back_to_self_page(self):
        seen = {}

        class FakeClient(gw.OrcaClient):
            def __init__(self):
                self.cli = "/fake"
                self.page_id = "p1"
            def run(self, *args, timeout=60, include_page=True):
                seen["args"] = args
                seen["include_page"] = include_page
                return {}
        FakeClient().tab_close()
        self.assertFalse(seen["include_page"])
        self.assertEqual(seen["args"], ("tab", "close", "--page", "p1"))

    def test_normal_command_includes_page(self):
        c = gw.OrcaClient(cli="/fake", page_id="p1")
        a = c._args("snapshot")
        self.assertEqual(a.count("--page"), 1)


class BlobTapTests(unittest.TestCase):
    def test_install_blob_tap_reset(self):
        mo = MockOrca()
        sess = gw.GeminiSession(mo)
        sess.install_blob_tap(reset=True)
        expr = mo.calls[-1][1]
        self.assertIn("const reset = true", expr)
        sess.install_blob_tap(reset=False)
        self.assertIn("const reset = false", mo.calls[-1][1])


class DrFreshAndPlanTests(unittest.TestCase):
    def test_dr_start_defaults_fresh_and_reports_button(self):
        mo = MockOrca()
        dr_sess(mo)
        seen = {}

        def fake_prepare(sess_, a, p, tool=None, accept_onboarding=False):
            seen["fresh"] = a.fresh
            return []
        with tempfile.TemporaryDirectory() as d,                 mock.patch.object(gw, "build_session", lambda a: gw.GeminiSession(mo)),                 mock.patch.object(gw, "_prepare_send", fake_prepare),                 mock.patch.object(gw.GeminiSession, "send_and_confirm", lambda s: True),                 mock.patch.object(gw.time, "sleep", lambda x: None):
            res = gw.cmd_dr_start(FakeArgs(run_dir=d, conversation=None, fresh=False))
            self.assertTrue(seen["fresh"])  # auto-fresh when no --conversation
            self.assertIn("plan_has_confirm_button", res["result"])
            state = json.loads(Path(d, "state.json").read_text())
            self.assertIn("plan_has_confirm_button", state)

    def test_dr_start_respects_explicit_conversation(self):
        mo = MockOrca()
        dr_sess(mo)
        seen = {}

        def fake_prepare(sess_, a, p, tool=None, accept_onboarding=False):
            seen["fresh"] = a.fresh
            seen["conversation"] = a.conversation
            return []
        with tempfile.TemporaryDirectory() as d,                 mock.patch.object(gw, "build_session", lambda a: gw.GeminiSession(mo)),                 mock.patch.object(gw, "_prepare_send", fake_prepare),                 mock.patch.object(gw.GeminiSession, "send_and_confirm", lambda s: True),                 mock.patch.object(gw.time, "sleep", lambda x: None):
            gw.cmd_dr_start(FakeArgs(run_dir=d,
                                     conversation="abcdef1234567890"))
        self.assertFalse(seen["fresh"])


class AccountIndexTests(unittest.TestCase):
    def test_gemini_app_url(self):
        self.assertEqual(gw.gemini_app_url(None), "https://gemini.google.com/app")
        self.assertEqual(gw.gemini_app_url(0), "https://gemini.google.com/u/0/app")
        self.assertEqual(gw.gemini_app_url(1), "https://gemini.google.com/u/1/app")

    def test_ensure_tab_navigates_to_account(self):
        mo = MockOrca()
        mo.page_id = None
        mo.tabs = [{"browserPageId": "t0",
                    "url": "https://gemini.google.com/app"}]
        sess = gw.GeminiSession(mo, account_index=1)
        sess.ensure_tab()
        self.assertIn(("goto", "https://gemini.google.com/u/1/app"), mo.calls)

    def test_ensure_tab_reuses_matching_account(self):
        mo = MockOrca()
        mo.page_id = None
        mo.tabs = [{"browserPageId": "t1",
                    "url": "https://gemini.google.com/u/1/app/abc"},
                   {"browserPageId": "t0",
                    "url": "https://gemini.google.com/app"}]
        sess = gw.GeminiSession(mo, account_index=1)
        self.assertEqual(sess.ensure_tab(), "t1")
        self.assertFalse([c for c in mo.calls if c[0] == "goto"])

    def test_ensure_tab_no_account_check_when_unset(self):
        mo = MockOrca()
        mo.page_id = None
        mo.tabs = [{"browserPageId": "t9",
                    "url": "https://gemini.google.com/u/5/app"}]
        sess = gw.GeminiSession(mo)  # account_index None -> any gemini tab ok
        self.assertEqual(sess.ensure_tab(), "t9")


class NormalizePathTests(unittest.TestCase):
    def test_windows_path_via_wslpath(self):
        mo_run = mock.Mock(return_value=mock.Mock(
            returncode=0, stdout="/mnt/c/tmp/f.m4a\n", stderr=""))
        with mock.patch.object(gw.shutil, "which",
                               lambda n: "/usr/bin/wslpath" if n == "wslpath" else None),                 mock.patch.object(gw.subprocess, "run", mo_run),                 mock.patch.object(gw.os.path, "isfile", lambda p: p == "/mnt/c/tmp/f.m4a"):
            self.assertEqual(gw.normalize_input_path("C:\\tmp\\f.m4a"),
                             "/mnt/c/tmp/f.m4a")
        mo_run.assert_called_once()

    def test_windows_path_missing(self):
        with mock.patch.object(gw.shutil, "which", lambda n: "/usr/bin/wslpath"),                 mock.patch.object(gw.subprocess, "run",
                                  return_value=mock.Mock(returncode=0,
                                                         stdout="/mnt/c/none\n",
                                                         stderr="")):
            with self.assertRaises(gw.GWError):
                gw.normalize_input_path("C:\\none")


class AttachNativeTests(unittest.TestCase):
    def _mo(self, chip_name="close gw_test"):
        mo = MockOrca()
        mo.default_snapshot = {"e9": {"name": chip_name, "role": "button"},
                               "e1": {"name": "上傳與工具", "role": "button"},
                               "e2": {"name": "上傳檔案", "role": "menuitem"}}
        mo.eval_json_responses["stopBtns"] = json.dumps(base_state())
        mo.eval_json_responses["progressbar"] = json.dumps(
            {"progress": 0, "uploading": False, "error": False})
        return mo

    def test_native_orca_ide_upload(self):
        mo = self._mo()
        calls = []

        def fake_cli(cli, args, timeout=180):
            calls.append(args)
            if "snapshot" in args:
                return {"ok": True, "result": {"refs": {
                    "e5": {"name": "上傳檔案", "role": "menuitem"}}}}
            return {"ok": True, "result": {"uploaded": 1}}
        with tempfile.NamedTemporaryFile("wb", suffix=".m4a", delete=False) as f:
            f.write(b"audio-bytes")
            path = f.name
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw, "resolve_orca_ide", lambda: "/fake/orca-ide"),                 mock.patch.object(gw, "run_cli_json", fake_cli),                 mock.patch.object(gw, "windows_path_for", lambda p: "C:\\x\\f.m4a"),                 mock.patch.object(gw, "is_wsl", lambda: True):
            info = sess.attach_file(path)
        self.assertEqual(info["method"], "orca-ide")
        self.assertTrue(any("upload" in c for c in calls))
        os.unlink(path)

    def test_upload_error_toast_fails_closed(self):
        mo = self._mo()
        mo.eval_json_responses["progressbar"] = json.dumps(
            {"progress": 0, "uploading": False, "error": True})
        with tempfile.NamedTemporaryFile("wb", suffix=".m4a", delete=False) as f:
            f.write(b"x")
            path = f.name
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw, "resolve_orca_ide", lambda: "/fake/orca-ide"),                 mock.patch.object(gw, "run_cli_json",
                                  return_value={"ok": True, "result": {"uploaded": 1}}),                 mock.patch.object(gw, "windows_path_for", lambda p: "C:\\x"),                 mock.patch.object(gw, "is_wsl", lambda: True),                 mock.patch.object(gw.GeminiSession, "open_tools_menu", lambda s: None),                 mock.patch.object(gw.time, "sleep", lambda x: None):
            with self.assertRaises(gw.GWError) as cm:
                sess.attach_file(path)
        self.assertEqual(cm.exception.code, "attach_upload_error")
        os.unlink(path)

    def test_eval_chunked_fallback_under_10mb(self):
        mo = self._mo()
        mo.sentinel["eval_default"] = "1"
        mo.eval_responses["dt.items.add"] = "ok"
        with tempfile.NamedTemporaryFile("wb", suffix=".m4a", delete=False) as f:
            f.write(b"small")
            path = f.name
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw, "resolve_orca_ide", lambda: None),                 mock.patch.object(gw.GeminiSession, "_attach_native_orca",
                                  lambda s, p: None):
            info = sess.attach_file(path)
        self.assertEqual(info["method"], "eval_chunked")
        chunks = [c for c in mo.calls if "__gwUploadBuf" in c[1]]
        self.assertGreaterEqual(len(chunks), 2)
        os.unlink(path)

    def test_eval_refused_over_10mb(self):
        mo = self._mo()
        with tempfile.NamedTemporaryFile("wb", suffix=".m4a", delete=False) as f:
            f.truncate(11 * 1024 * 1024)
            path = f.name
        sess = gw.GeminiSession(mo)
        with mock.patch.object(gw, "resolve_orca_ide", lambda: None),                 mock.patch.object(gw.GeminiSession, "_attach_native_orca",
                                  lambda s, p: None):
            with self.assertRaises(gw.GWError) as cm:
                sess.attach_file(path)
        self.assertEqual(cm.exception.code, "upload_too_large_for_eval")
        os.unlink(path)


class SplitAudioTests(unittest.TestCase):
    def _fake_split_writer(self, sizes):
        sizes = list(sizes)

        def writer(src, segments, fmt, ext):
            for i, seg in enumerate(segments):
                sz = sizes[i] if i < len(sizes) else 1024
                Path(seg["out"]).write_bytes(b"\x00" * int(sz))
        return writer

    def test_skip_when_small(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d, "a.m4a")
            src.write_bytes(b"\x00" * 1024)
            with mock.patch.object(gw, "_probe_duration", lambda p: 15.0):
                chunks = gw.split_audio_file(str(src), d)
            self.assertEqual(len(chunks), 1)
            self.assertEqual(chunks[0]["path"], str(src))

    def test_balanced_size_split(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d, "big.m4a")
            # sparse 130MB file
            with open(src, "wb") as f:
                f.truncate(130 * 1024 * 1024)
            with mock.patch.object(gw, "_probe_duration", lambda p: 600.0),                     mock.patch.object(gw, "_has_ffmpeg", lambda: True),                     mock.patch.object(gw, "_split_segments",
                                      self._fake_split_writer([60 * 1024 * 1024] * 3)):
                chunks = gw.split_audio_file(str(src), d, max_mb=100.0)
            # 130MB / 95MB target -> 2 chunks
            self.assertEqual(chunks[0]["total"], len(chunks))
            self.assertEqual(len(chunks), 2)
            for c in chunks:
                self.assertLessEqual(c["bytes"], 100 * 1024 * 1024)

    def test_max_minutes_cap(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d, "long.m4a")
            src.write_bytes(b"\x00" * 1024)
            with mock.patch.object(gw, "_probe_duration", lambda p: 600.0),                     mock.patch.object(gw, "_has_ffmpeg", lambda: True),                     mock.patch.object(gw, "_split_segments",
                                      self._fake_split_writer([100] * 5)):
                chunks = gw.split_audio_file(str(src), d, max_mb=100.0,
                                             max_minutes=2.0)
            self.assertEqual(len(chunks), 5)  # 600s / 120s

    def test_vbr_overflow_bisection(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d, "big.m4a")
            with open(src, "wb") as f:
                f.truncate(120 * 1024 * 1024)
            # first split: chunk0 oversize; recursion then writes halves ok
            calls = [0]

            def writer(src_p, segments, fmt, ext):
                for i, seg in enumerate(segments):
                    sz = 120 * 1024 * 1024 if calls[0] == 0 and i == 0 else 60 * 1024 * 1024
                    Path(seg["out"]).write_bytes(b"\x00" * int(min(sz, 70 * 1024 * 1024)))
                calls[0] += 1
            with mock.patch.object(gw, "_probe_duration", lambda p: 600.0),                     mock.patch.object(gw, "_has_ffmpeg", lambda: True),                     mock.patch.object(gw, "_split_segments", writer):
                chunks = gw.split_audio_file(str(src), d, max_mb=100.0)
            self.assertTrue(all(c["bytes"] <= 100 * 1024 * 1024 for c in chunks))
            self.assertGreaterEqual(len(chunks), 2)


class AvHelperTests(unittest.TestCase):
    def test_av_helper_pyav19_and_timestamp_rebase(self):
        self.assertIn("add_stream_from_template", gw._AV_HELPER)
        self.assertIn("pkt.dts is None", gw._AV_HELPER)
        self.assertIn("base_pts", gw._AV_HELPER)
        self.assertIn("base_dts", gw._AV_HELPER)
        self.assertIn("pkt.pts - base_pts", gw._AV_HELPER)
        self.assertIn("pkt.dts - base_dts", gw._AV_HELPER)


class TranscriptCleanTests(unittest.TestCase):
    def test_strips_trailing_filename_badge(self):
        text = "[00:01] 說話者 A：你好\n\nchunk_01.m4a\n"
        out = gw.clean_transcript_text(text, ["/tmp/chunk_01.m4a"])
        self.assertNotIn("chunk_01.m4a", out)
        self.assertIn("說話者 A", out)

    def test_keeps_non_badge_tail(self):
        text = "[00:01] 內容\n說話者 B：結尾"
        self.assertEqual(gw.clean_transcript_text(text, ["a.m4a"]), text.strip())


class TranscribeTests(unittest.TestCase):
    def _patch_session(self, mo, answer="[00:00] 說話者 A：測試"):
        mo.eval_json_responses["stopBtns"] = json.dumps(
            base_state(responseCount=0))
        mo.eval_json_responses["md.innerText"] = json.dumps(
            {"text": answer, "found": True, "images": [], "videos": []})
        return [
            mock.patch.object(gw, "build_session", lambda a: gw.GeminiSession(mo)),
            mock.patch.object(gw.GeminiSession, "ensure_logged_in", lambda s: None),
            mock.patch.object(gw.GeminiSession, "detect_blocking_dialog", lambda s: None),
            mock.patch.object(gw.GeminiSession, "attach_file",
                              lambda s, p: {"file": os.path.basename(p)}),
            mock.patch.object(gw.GeminiSession, "insert_prompt", lambda s, p: None),
            mock.patch.object(gw.GeminiSession, "send_and_confirm", lambda s: True),
            mock.patch.object(gw.GeminiSession, "wait_completion",
                              lambda s, t, **k: True),
            mock.patch.object(gw.time, "sleep", lambda x: None),
        ]

    def _args(self, audio, out, **kw):
        a = FakeArgs(audio=audio, out=out, work_dir=None, max_mb=100.0,
                     max_minutes=0.0, model=None, thinking=None,
                     language="zh-TW", resume=False, keep_chunks=False,
                     timeout=60, account_index=None)
        a.__dict__.update(kw)
        return a

    def test_single_chunk_transcribe(self):
        mo = MockOrca()
        with tempfile.TemporaryDirectory() as d:
            src = Path(d, "a.m4a"); src.write_bytes(b"x" * 100)
            out = Path(d, "t.txt")
            chunk = [{"index": 1, "total": 1, "path": str(src), "start_s": 0.0,
                      "end_s": 15.0, "duration_s": 15.0, "bytes": 100}]
            patches = self._patch_session(mo) + [
                mock.patch.object(gw, "split_audio_file", lambda *a, **k: chunk),
                mock.patch.object(gw.GeminiSession, "state",
                                  lambda s: base_state(responseCount=1)),
            ]
            with __import__("contextlib").ExitStack() as st:
                for pt in patches: st.enter_context(pt)
                res = gw.cmd_transcribe(self._args(str(src), str(out)))
            self.assertTrue(res["ok"])
            self.assertIn("說話者 A", out.read_text())
            self.assertTrue((Path(res["result"]["work_dir"]) /
                             "transcribe_state.json").is_file())

    def test_multi_chunk_merge_and_resume(self):
        mo = MockOrca()
        with tempfile.TemporaryDirectory() as d:
            src = Path(d, "a.m4a"); src.write_bytes(b"x" * 100)
            out = Path(d, "t.txt")
            wd = Path(d, "wd")
            chunks = [{"index": i, "total": 3, "path": str(src),
                       "start_s": (i - 1) * 10.0, "end_s": i * 10.0,
                       "duration_s": 10.0, "bytes": 100}
                      for i in (1, 2, 3)]
            patches = self._patch_session(mo) + [
                mock.patch.object(gw, "split_audio_file", lambda *a, **k: chunks),
                mock.patch.object(gw.GeminiSession, "state",
                                  lambda s: base_state(responseCount=1)),
            ]
            with __import__("contextlib").ExitStack() as st:
                for pt in patches: st.enter_context(pt)
                res = gw.cmd_transcribe(
                    self._args(str(src), str(out), work_dir=str(wd)))
            self.assertTrue(res["ok"])
            body = out.read_text()
            self.assertIn("=== Part 1/3", body)
            self.assertIn("=== Part 3/3", body)

            # --resume: mark chunk 2/3 completed, only chunk 1 should re-run
            state = json.loads((wd / "transcribe_state.json").read_text())
            state["chunks"]["1"]["status"] = "PENDING"
            state["chunks"]["1"].pop("file", None)
            (wd / "chunk_01.txt").unlink()
            (wd / "transcribe_state.json").write_text(json.dumps(state))
            sent = []
            patches = self._patch_session(mo) + [
                mock.patch.object(gw, "split_audio_file", lambda *a, **k: chunks),
                mock.patch.object(gw.GeminiSession, "state",
                                  lambda s: base_state(responseCount=1)),
                mock.patch.object(gw.GeminiSession, "send_and_confirm",
                                  lambda s: sent.append(1) or True),
            ]
            with __import__("contextlib").ExitStack() as st:
                for pt in patches: st.enter_context(pt)
                res = gw.cmd_transcribe(
                    self._args(str(src), str(out), work_dir=str(wd), resume=True))
            self.assertTrue(res["ok"])
            self.assertEqual(len(sent), 1)  # only pending chunk re-sent


if __name__ == "__main__":
    unittest.main()

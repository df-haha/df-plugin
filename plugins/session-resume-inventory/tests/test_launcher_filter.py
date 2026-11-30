import os, shutil, sys, tempfile, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))
import inventory as inv  # noqa: E402
import restore as rs  # noqa: E402

OVERRIDE = "ORCA_IDE_CLI"


@unittest.skipIf(sys.platform == "win32", "WSL launcher lookup only applies on Linux")
class OrcaLauncherTests(unittest.TestCase):
    """A login shell's `orca-ide` can be the Windows launcher, which cannot see WSL worktrees."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.launcher = Path(self.tmp.name) / "orca-ide"
        self.launcher.write_text("#!/bin/sh\n", encoding="utf-8")
        self.launcher.chmod(0o755)
        self.saved = (shutil.which, inv.ORCA_WSL_LAUNCHER, inv.wsl_launcher_reachable, os.environ.pop(OVERRIDE, None))
        shutil.which = lambda name, path=None: "/home/u/.local/bin/orca-ide" if name == "orca-ide" else None
        inv.ORCA_WSL_LAUNCHER = self.launcher

    def tearDown(self):
        shutil.which, inv.ORCA_WSL_LAUNCHER, inv.wsl_launcher_reachable, prev = self.saved
        os.environ.pop(OVERRIDE, None)
        if prev is not None:
            os.environ[OVERRIDE] = prev
        self.tmp.cleanup()

    def test_prefers_wsl_launcher_when_its_runtime_answers(self):
        inv.wsl_launcher_reachable = lambda launcher: True
        self.assertEqual(inv.orca_exe(), str(self.launcher))

    def test_keeps_path_cli_when_wsl_runtime_is_down(self):
        inv.wsl_launcher_reachable = lambda launcher: False
        self.assertEqual(inv.orca_exe(), "/home/u/.local/bin/orca-ide")

    def test_override_wins_over_reachable_wsl_launcher(self):
        other = Path(self.tmp.name) / "my-orca"
        other.write_text("#!/bin/sh\n", encoding="utf-8")
        other.chmod(0o755)
        inv.wsl_launcher_reachable = lambda launcher: True
        os.environ[OVERRIDE] = str(other)
        self.assertEqual(inv.orca_exe(), str(other))

    def test_override_pointing_at_a_folder_is_ignored(self):
        inv.wsl_launcher_reachable = lambda launcher: False
        os.environ[OVERRIDE] = self.tmp.name
        self.assertEqual(inv.orca_exe(), "/home/u/.local/bin/orca-ide")

    def test_open_skips_wsl_launcher(self):
        inv.wsl_launcher_reachable = lambda launcher: True
        self.assertEqual(inv.orca_exe(for_open=True), "/home/u/.local/bin/orca-ide")


@unittest.skipIf(sys.platform == "win32", "runs a POSIX shell script")
class LauncherProbeTests(unittest.TestCase):
    """The probe runs the launcher's `status --json` and reads runtime.reachable."""

    def probe(self, status_json: str) -> bool:
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "orca-ide"
            fake.write_text(f"#!/bin/sh\necho '{status_json}'\n", encoding="utf-8")
            fake.chmod(0o755)
            inv._wsl_launcher_ok.clear()
            try:
                return inv.wsl_launcher_reachable(fake)
            finally:
                inv._wsl_launcher_ok.clear()

    def test_reachable_runtime(self):
        self.assertTrue(self.probe('{"ok": true, "result": {"runtime": {"reachable": true}}}'))

    def test_unreachable_runtime_or_garbage(self):
        self.assertFalse(self.probe('{"ok": true, "result": {"runtime": {"reachable": false}}}'))
        self.assertFalse(self.probe("not json"))


class FilterSessionsTests(unittest.TestCase):
    SESSIONS = [
        {"sid": "a", "cwd": "/home/u/CC_project/POS/omPOS"},
        {"sid": "b", "cwd": "/home/u/CC_project/pos-kiosk"},
        {"sid": "c", "cwd": "/home/u/CC_project"},
        {"sid": "d", "cwd": "\\\\wsl.localhost\\Ubuntu\\home\\u\\CC_project\\POS\\omPOS"},
    ]

    def sids(self, repos, ids):
        return [s["sid"] for s in rs.filter_sessions(self.SESSIONS, repos, ids)]

    def test_repo_matches_folder_name_case_insensitively(self):
        self.assertEqual(self.sids(["ompos"], []), ["a", "d"])

    def test_repo_is_folder_match_not_substring(self):
        self.assertEqual(self.sids(["pos"], []), ["a", "d"])
        self.assertEqual(self.sids(["kiosk"], []), [])

    def test_sid_filter_and_no_filter(self):
        self.assertEqual(self.sids([], ["b", "c"]), ["b", "c"])
        self.assertEqual(self.sids([], []), ["a", "b", "c", "d"])

    def test_repo_and_sid_must_both_match(self):
        self.assertEqual(self.sids(["omPOS"], ["a", "b"]), ["a"])

    def test_backslash_in_a_posix_folder_name_is_not_a_separator(self):
        self.assertEqual(rs.path_folders("/work/archive\\pos"), ["work", "archive\\pos"])

    def test_unc_host_is_not_a_folder(self):
        self.assertEqual(rs.path_folders("\\\\pos\\Projects\\other-repo"), ["Projects", "other-repo"])
        self.assertEqual(rs.path_folders("C:\\Users\\a\\omPOS"), ["Users", "a", "omPOS"])

    def test_unc_path_with_mixed_separators(self):
        self.assertEqual(rs.path_folders("\\\\fileserver\\share\\Projects/omPOS"), ["share", "Projects", "omPOS"])


if __name__ == "__main__":
    unittest.main()

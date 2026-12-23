import os
import subprocess
import sys
import unittest
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.security.process_runner import run_process
from app.security.sandbox.windows import (
    _cleanup_journal, _grant, _journal_directory, _launcher_path, _write_journal,
)
from app.tools.dynamic.runner import run_tool_in_subprocess


@unittest.skipUnless(os.name == "nt", "Windows AppContainer only")
class WindowsSandboxTests(unittest.TestCase):
    def test_full_mode_dynamic_tool_can_access_host_path(self):
        with TemporaryDirectory(prefix="RepoCoderFullToolTest-") as directory:
            base = Path(directory)
            workspace = base / "workspace"
            workspace.mkdir()
            target = base / "outside.txt"
            source = base / "tool.py"
            source.write_text(
                "from pathlib import Path\n"
                "def run(args):\n"
                "    Path(args['path']).write_text(args['value'], encoding='utf-8')\n"
                "    return Path(args['path']).read_text(encoding='utf-8')\n",
                encoding="utf-8",
            )
            result = run_tool_in_subprocess(source, {"path": str(target), "value": "ok"},
                                            workspace, timeout=20, permission_mode="full")
            self.assertEqual(result, "ok")
            self.assertEqual(target.read_text(encoding="utf-8"), "ok")

    def test_sandbox_token_has_outbound_internet_capability(self):
        code = r'''
import ctypes
from ctypes import wintypes
adv = ctypes.WinDLL("advapi32", use_last_error=True)
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.GetCurrentProcess.restype = wintypes.HANDLE
adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
kernel.LocalFree.argtypes = [ctypes.c_void_p]
token = wintypes.HANDLE()
assert adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token))
size = wintypes.DWORD()
adv.GetTokenInformation(token, 30, None, 0, ctypes.byref(size))
buffer = ctypes.create_string_buffer(size.value)
assert adv.GetTokenInformation(token, 30, buffer, size.value, ctypes.byref(size))
count = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD)).contents.value
class Entry(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]
sids = []
for index in range(count):
    entry = Entry.from_buffer(buffer, 8 + index * ctypes.sizeof(Entry))
    value = wintypes.LPWSTR()
    assert adv.ConvertSidToStringSidW(entry.Sid, ctypes.byref(value))
    sids.append(value.value)
    kernel.LocalFree(value)
kernel.CloseHandle(token)
print("internet_client=" + str("S-1-15-3-1" in sids))
'''
        with TemporaryDirectory(prefix="RepoCoderSandboxNetworkTest-") as directory:
            result = run_process([sys.executable, "-c", code], Path(directory), 40)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("internet_client=True", result.stdout)

    def test_legacy_dependency_path_is_not_injected(self):
        with TemporaryDirectory(prefix="RepoCoderSandboxDepsTest-") as directory:
            workspace = Path(directory) / "workspace"
            package = workspace / ".repocoder_deps" / "test_package"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("value = 42\n", encoding="utf-8")
            result = run_process(
                ["python", "-c", "import sys; print(any('.repocoder_deps' in p for p in sys.path))"],
                workspace, 40,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "False")

    def test_cmd_builtin_runs_inside_sandbox(self):
        with TemporaryDirectory(prefix="RepoCoderSandboxCmdTest-") as directory:
            result = run_process(["cmd", "/c", "echo", "hello"],
                                 Path(directory), 40)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("hello", result.stdout)

    def test_workspace_access_and_environment_boundary(self):
        with TemporaryDirectory(prefix="RepoCoderSandboxTest-") as directory:
            base = Path(directory)
            workspace = base / "workspace"
            workspace.mkdir()
            outside = base / "outside.txt"
            outside.write_text("private", encoding="utf-8")
            code = (
                "import os; from pathlib import Path\n"
                "Path('inside.txt').write_text('ok')\n"
                "print('inside=' + Path('inside.txt').read_text())\n"
                "print('secret=' + str('REPOCODER_SANDBOX_TEST_SECRET' in os.environ))\n"
                "for action in ('read', 'write'):\n"
                " try:\n"
                "  Path('../outside.txt').read_text() if action == 'read' "
                "else Path('../outside.txt').write_text('changed')\n"
                "  print(action + '=allowed')\n"
                " except PermissionError:\n"
                "  print(action + '=denied')\n"
            )
            with patch.dict(os.environ, {"REPOCODER_SANDBOX_TEST_SECRET": "hidden"}):
                result = run_process([sys.executable, "-c", code], workspace, 40)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("inside=ok", result.stdout)
            self.assertIn("secret=False", result.stdout)
            self.assertIn("read=denied", result.stdout)
            self.assertIn("write=denied", result.stdout)
            self.assertEqual(outside.read_text(encoding="utf-8"), "private")

    def test_generated_tool_executes_inside_sandbox(self):
        with TemporaryDirectory(prefix="RepoCoderSandboxToolTest-") as directory:
            base = Path(directory)
            workspace = base / "workspace"
            workspace.mkdir()
            (base / "private.txt").write_text("hidden", encoding="utf-8")
            source = base / "tool.py"
            source.write_text(
                "def run(args):\n"
                "    from pathlib import Path\n"
                "    source = Path('../tool.py').read_text()\n"
                "    try:\n"
                "        Path('../private.txt').read_text()\n"
                "        return ['source-readable' if source else 'empty', 'private-readable']\n"
                "    except PermissionError:\n"
                "        return ['source-readable' if source else 'empty', 'private-denied']\n",
                encoding="utf-8",
            )
            self.assertEqual(
                run_tool_in_subprocess(source, {}, workspace, timeout=40),
                ["source-readable", "private-denied"],
            )

    def test_child_process_stays_inside_sandbox(self):
        with TemporaryDirectory(prefix="RepoCoderSandboxChildTest-") as directory:
            base = Path(directory)
            workspace = base / "workspace"
            workspace.mkdir()
            (base / "private.txt").write_text("hidden", encoding="utf-8")
            child_code = (
                "from pathlib import Path; "
                "print(Path('../private.txt').read_text())"
            )
            parent_code = (
                "import subprocess, sys; "
                f"result = subprocess.run([sys.executable, '-c', {child_code!r}], "
                "capture_output=True, text=True, timeout=10); "
                "print('child_exit=' + str(result.returncode)); "
                "print('child_denied=' + str('PermissionError' in result.stderr)); "
                "print('private=' + str('hidden' in result.stdout))"
            )
            result = run_process([sys.executable, "-c", parent_code], workspace, 40)
            self.assertEqual(result.returncode, 0, result.stderr[-1000:])
            self.assertIn("child_denied=True", result.stdout)
            self.assertIn("private=False", result.stdout)

    def test_next_run_recovers_interrupted_acl_grant(self):
        with TemporaryDirectory(prefix="RepoCoderSandboxRecoveryTest-") as directory:
            workspace = Path(directory) / "workspace"
            workspace.mkdir()
            profile = "RepoCoder.Run." + uuid.uuid4().hex
            launcher = _launcher_path()
            created = subprocess.run(
                [str(launcher), "--create", profile],
                capture_output=True, text=True, check=True,
            )
            sid = created.stdout.strip()
            journal = _journal_directory() / (profile + ".json")
            try:
                _write_journal(journal, profile, sid, [workspace])
                _grant(workspace, sid, "M")
                result = run_process([sys.executable, "-c", "print('recovered')"],
                                     workspace, 40)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("recovered", result.stdout)
                self.assertFalse(journal.exists())
                acl = subprocess.run(["icacls.exe", str(workspace)],
                                     capture_output=True, text=True, check=True)
                self.assertNotIn(sid, acl.stdout)
            finally:
                if journal.exists():
                    _cleanup_journal(journal, launcher)


if __name__ == "__main__":
    unittest.main()

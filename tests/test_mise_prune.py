"""Verify tool selection and exact cleanup in a disposable home."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
MISE = r"""
import json, os, shutil, sys
from pathlib import Path
home = Path.home()
args = sys.argv[1:]
database = json.loads((home / "versions.json").read_text())
with (home / "calls.jsonl").open("a") as f:
    print(json.dumps([args, os.getcwd(), os.environ["MISE_OFFLINE"],
                      os.environ["MISE_AUTO_INSTALL"]]), file=f)
args = args[2:]
if args[0] == "ls":
    if os.environ.get("TEST_EXIT"):
        sys.exit(int(os.environ["TEST_EXIT"]))
    if "--global" in args:
        database = {k: [e for e in rows if e["active"]] for k, rows in database.items()}
    print(json.dumps(database))
elif args == ["cache", "path"]:
    if os.environ.get("TEST_CREATE_PIN"):
        pin = home / "Projects/new/mise.local.toml"
        pin.parent.mkdir(parents=True)
        pin.write_text('[tools]\nvercel = "1.0.0"\n')
    print(home / "cache")
elif args[0] == "uninstall":
    tool, version = args[-1].rsplit("@",1)
    path = Path(next(e["install_path"] for e in database[tool] if e["version"] == version))
    if "--dry-run" in args:
        extra = ", ~/other" if os.environ.get("TEST_BAD_PREVIEW") else ""
        print(f"mise {tool}@{version} remove {path}{extra}")
    else:
        shutil.rmtree(path)
else:
    sys.exit(99)
"""
LSOF = """
import os
from pathlib import Path
home = Path.home()
calls = home / "handle_checks"
count = int(calls.read_text()) if calls.exists() else 0
calls.write_text(str(count + 1))
print("p1234")
if os.environ.get("TEST_OPEN"):
    print("n" + os.environ["TEST_OPEN"])
if count and os.environ.get("TEST_OPEN_AFTER_PREVIEW"):
    print("n" + os.environ["TEST_OPEN_AFTER_PREVIEW"])
"""


class MisePruneTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="mise-prune-test-")
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.bin = self.home / "bin"
        self.bin.mkdir()
        (self.home / "cache").mkdir()
        self.data = self.home / "mise"
        self.log = self.home / "calls.jsonl"
        self.database = {}
        self.fake("mise", MISE)
        self.fake("lsof", LSOF)
        self.fake("ps", "")
        self.env = {
            **os.environ, "HOME": str(self.home), "PATH": str(self.bin),
            "MISE_DATA_DIR": str(self.data), "MISE_STATE_DIR": str(self.home / "state"),
            "MISE_CONFIG_DIR": str(self.home / "config"),
        }

    def fake(self, name, code):
        path = self.bin / name
        path.write_text("#!" + sys.executable + "\n" + code)
        path.chmod(0o755)

    def tool(self, name, numbers, *, active=None):
        entries = self.database.setdefault(name, [])
        result = {}
        for number in numbers:
            path = self.data / "installs" / name.replace(":", "-") / number
            path.mkdir(parents=True)
            entries.append({
                "version": number, "installed": True, "install_path": str(path),
                "active": number == active,
            })
            result[number] = path
        (self.home / "versions.json").write_text(json.dumps(self.database))
        return result

    def project_file(self, text, name="mise.toml", base="Projects"):
        path = self.home / base / "sample" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def run_prune(self, *args, **environment):
        return subprocess.run(
            [sys.executable, str(REPO / "scripts/mise-prune.py"), *args],
            cwd=REPO, env={**self.env, **environment}, capture_output=True, text=True, timeout=20,
        )

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_preview_is_offline_and_home_based_without_mutation(self):
        paths = self.tool("vercel", ["65.0.0", "66.0.0"], active="66.0.0")
        result = self.run_prune("vercel")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Would uninstall vercel@65.0.0", result.stdout)
        self.assertTrue(paths["65.0.0"].exists())
        for args, cwd, offline, auto_install in self.calls():
            self.assertEqual(args[:2], ["--cd", str(self.home)])
            self.assertNotIn("uninstall", args)
            self.assertEqual(Path(cwd).resolve(), self.home)
            self.assertEqual((offline, auto_install), ("1", "false"))

    def test_apply_keeps_current_pin_running_and_tracked_config(self):
        paths = self.tool("vercel", ["1.0.0", "2.0.0", "3.0.0", "4.0.0", "5.0.0"],
                          active="4.0.0")
        tracked = self.home / "state/tracked-configs"
        tracked.mkdir(parents=True)
        old_project = self.project_file('[tools]\nvercel = "1.0.0"\n', base="elsewhere")
        (tracked / "tracked-project").symlink_to(old_project)
        self.project_file('[tools]\nvercel = "5.0.0"\n')
        result = self.run_prune("--apply", "vercel", TEST_OPEN=str(paths["3.0.0"] / "bin/vercel"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({v for v, p in paths.items() if not p.exists()}, {"2.0.0"})
        self.assertIn("Keep vercel@4.0.0: current", result.stdout)
        self.assertIn("Keep vercel@5.0.0: project pin", result.stdout)
        self.assertIn("Keep vercel@3.0.0: in use", result.stdout)
        self.assertIn("Keep vercel@1.0.0: project pin", result.stdout)
        uninstalls = [a[0][2:] for a in self.calls() if a[0][2] == "uninstall"]
        self.assertEqual(uninstalls, [
            ["uninstall", "--dry-run", "vercel@2.0.0"],
            ["uninstall", "vercel@2.0.0"],
        ])

    def test_codex_runtime_pin_and_current_fallback(self):
        paths = self.tool("bun", ["1.2.0", "1.3.0", "1.4.0"])
        self.project_file("1.2.0\n", ".bun-version", ".codex/worktrees/local")
        result = self.run_prune("--apply", "bun")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(paths["1.3.0"].exists())
        self.assertTrue(paths["1.2.0"].exists())
        self.assertTrue(paths["1.4.0"].exists())

    def test_additional_project_root_protects_a_partial_selector(self):
        paths = self.tool("node", ["22.1.0", "22.2.0", "23.0.0"], active="23.0.0")
        self.project_file("node 22\n", ".tool-versions", "elsewhere")
        result = self.run_prune("--apply", "--project-root", str(self.home / "elsewhere"), "node")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(paths["22.1.0"].exists())
        self.assertTrue(paths["22.2.0"].exists())
        self.assertTrue(paths["23.0.0"].exists())

    def test_late_open_handle_keeps_candidate(self):
        paths = self.tool("vercel", ["1.0.0", "2.0.0"], active="2.0.0")
        result = self.run_prune("--apply", "vercel",
                                TEST_OPEN_AFTER_PREVIEW=str(paths["1.0.0"] / "bin/vercel"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(paths["1.0.0"].exists())
        self.assertIn("opened after the preview", result.stdout)

    def test_open_version_cache_keeps_install(self):
        paths = self.tool("vercel", ["1.0.0", "2.0.0"], active="2.0.0")
        cache = self.home / "cache/vercel/1.0.0"
        cache.mkdir(parents=True)
        result = self.run_prune("--apply", "vercel", TEST_OPEN=str(cache / "download"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(paths["1.0.0"].exists())
        self.assertTrue(cache.exists())

    def test_new_project_selector_blocks_apply(self):
        paths = self.tool("vercel", ["1.0.0", "2.0.0"], active="2.0.0")
        result = self.run_prune("--apply", "vercel", TEST_CREATE_PIN="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Project selectors changed", result.stderr)
        self.assertTrue(paths["1.0.0"].exists())

    def test_unexpected_preview_paths_block_uninstall(self):
        paths = self.tool("vercel", ["1.0.0", "2.0.0"], active="2.0.0")
        result = self.run_prune("--apply", "vercel", TEST_BAD_PREVIEW="1")
        self.assertEqual(result.returncode, 1)
        self.assertTrue(paths["1.0.0"].exists())
        self.assertIn("unexpected paths", result.stderr)

    def test_bad_selector_blocks_apply(self):
        paths = self.tool("vercel", ["1.0.0", "2.0.0"], active="2.0.0")
        self.project_file("[tools\n")
        result = self.run_prune("--apply", "vercel")
        self.assertEqual(result.returncode, 1)
        self.assertTrue(paths["1.0.0"].exists())
        self.assertIn("Could not read project selectors", result.stderr)

    def test_requires_tool_names_and_rejects_version_requests(self):
        for args in ((), ("vercel@65.1.0",), ("--apply",)):
            with self.subTest(args=args):
                self.assertEqual(self.run_prune(*args).returncode, 2)
                self.assertFalse(self.log.exists())

    def test_propagates_mise_command_failure(self):
        self.tool("vercel", ["65.0.0", "66.0.0"], active="66.0.0")
        self.assertEqual(self.run_prune("--apply", "vercel", TEST_EXIT="7").returncode, 7)


if __name__ == "__main__":
    unittest.main()

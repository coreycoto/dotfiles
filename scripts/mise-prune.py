#!/usr/bin/env python3
"""Preview or remove individually verified Mise tool versions."""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from mise_prune_projects import ProjectPins, version_key


@dataclass(frozen=True)
class Version:
    tool: str
    number: str
    path: Path

    @property
    def identifier(self):
        return f"{self.tool}@{self.number}"


class Prune:
    def __init__(self, home):
        self.home = home
        self.env = {
            **os.environ,
            "MISE_OFFLINE": "1",
            "MISE_AUTO_INSTALL": "false",
            "MISE_EXEC_AUTO_INSTALL": "false",
            "MISE_NOT_FOUND_AUTO_INSTALL": "false",
            "NO_COLOR": "1",
        }
        data = Path(self.env.get("XDG_DATA_HOME", home / ".local/share"))
        self.install_dir = (Path(self.env.get("MISE_DATA_DIR", data / "mise")) / "installs").resolve()

    def run(self, *command):
        return subprocess.check_output(
            command, cwd=self.home, env=self.env, text=True, stderr=subprocess.STDOUT, timeout=60,
        )

    def mise(self, *arguments):
        return self.run("mise", "--cd", str(self.home), *arguments)

    def listing(self, *flags):
        return json.loads(self.mise("ls", "--installed", "--json", *flags))

    def running(self):
        handles = self.run("lsof", "-nP", "-a", "-u", str(os.getuid()), "-Fpn")
        if not any(line.startswith("p") for line in handles.splitlines()):
            raise ValueError("lsof returned no process inventory")
        return [
            line[1:].removeprefix("/System/Volumes/Data").removesuffix(" (deleted)")
            for line in handles.splitlines()
            if line.startswith("n/")
        ], self.run("ps", "-Aww", "-o", "command=")

    def is_open(self, version, running, cache_path=None):
        handles, commands = running
        paths = [str(version.path)]
        if cache_path is not None:
            paths.append(str(cache_path))
        explicit = r"(?<![\w/.:@-])" + re.escape(version.identifier) + r"(?![\w.-])"
        return (any(entry == path or entry.startswith(path + "/")
                    for entry in handles for path in paths)
                or any(path + "/" in commands for path in paths)
                or re.search(explicit, commands) is not None)

    def plan(self, tools, project_roots):
        installed = self.listing("--global")
        # A tool installed ad hoc may not be part of the global selection.
        inventory = self.listing()
        discovered = {
            tool: [Version(tool, entry["version"], Path(entry["install_path"]))
                   for entry in inventory.get(tool, []) if entry["installed"]]
            for tool in tools
        }
        positions = {tool: {item.number for item in items} for tool, items in discovered.items()}
        pins = ProjectPins(self.home, positions, project_roots, self.env)
        pins.collect()
        if pins.errors:
            raise ValueError(f"Could not read project selectors: {', '.join(map(str, pins.errors[:5]))}")
        running = self.running()
        removable = []
        retained = {}
        for tool, entries in discovered.items():
            selected = {entry["version"] for entry in installed.get(tool, []) if entry.get("active")}
            selected.update(entry["version"] for entry in inventory.get(tool, []) if entry.get("active"))
            if not selected and entries:
                if all(version_key(item.number)[0] for item in entries):
                    selected = {max(entries, key=lambda item: version_key(item.number)).number}
                else:
                    selected = {item.number for item in entries}
            for version in entries:
                pinned = pins.reasons.get((tool, version.number))
                if version.number in selected:
                    reason = "current"
                elif pinned:
                    reason = f"project pin ({pinned})"
                elif version.path.is_symlink() or not version.path.is_relative_to(self.install_dir):
                    reason = "linked or externally managed install"
                elif self.is_open(version, running):
                    reason = "in use"
                else:
                    removable.append(version)
                    continue
                retained[version.identifier] = reason
        return removable, retained, pins

    def remove(self, version, cache):
        install = version.path
        if (install.parent.parent != self.install_dir or install.name != version.number
                or install.resolve(strict=True) != install or install.stat().st_uid != os.getuid()):
            raise ValueError(f"Unexpected install path for {version.identifier}")
        cache_path = cache / install.parent.name / version.number
        if cache_path.exists() or cache_path.is_symlink():
            if cache_path.resolve(strict=True) != cache_path or cache_path.stat().st_uid != os.getuid():
                raise ValueError(f"Unexpected cache path for {version.identifier}")
        preview = self.mise("uninstall", "--dry-run", version.identifier)
        matches = re.findall(r"^\s*mise\s+\S+\s+remove (.+)$", preview, flags=re.MULTILINE)
        if len(matches) != 1:
            raise ValueError(f"Could not verify uninstall preview for {version.identifier}")
        paths = {Path(p.replace("~/", str(self.home) + "/", 1) if p.startswith("~/") else p)
                 for p in matches[0].split(", ")}
        if install not in paths or not paths <= {install, cache_path}:
            raise ValueError(f"Uninstall preview contains unexpected paths for {version.identifier}")
        if self.is_open(version, self.running(), cache_path):
            print(f"Keep {version.identifier}: opened after the preview.", flush=True)
            return
        print(shlex.join(["mise", "uninstall", version.identifier]), flush=True)
        self.mise("uninstall", version.identifier)
        if install.exists() or install.is_symlink():
            raise ValueError(f"{version.identifier} is still installed")

    def apply(self, candidates, pins):
        cache = Path(self.mise("cache", "path").strip()).resolve(strict=True)
        if not pins.same_paths():
            raise ValueError("Project selectors changed during cleanup; run a new preview")
        for candidate in candidates:
            if not pins.unchanged():
                raise ValueError("Project selectors changed during cleanup; run a new preview")
            self.remove(candidate, cache)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="uninstall individually verified versions")
    parser.add_argument("--project-root", action="append", type=Path, default=[],
                        help="also inspect project selectors under this path")
    parser.add_argument("tools", nargs="+", help="Mise tool names to review")
    args = parser.parse_args()
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:./_-]*", name)
           or ".." in name.split("/") for name in args.tools):
        parser.error("Name tools without versions or options")
    try:
        prune = Prune(Path.home())
        candidates, retained, pins = prune.plan(list(dict.fromkeys(args.tools)), args.project_root)
        for identifier, reason in retained.items():
            print(f"Keep {identifier}: {reason}")
        for version in candidates:
            print(f"{'Candidate' if args.apply else 'Would uninstall'} {version.identifier}")
        if not candidates:
            print("No verified extra versions to uninstall.")
        elif args.apply:
            prune.apply(candidates, pins)
        return 0
    except subprocess.CalledProcessError as error:
        print(f"Mise cleanup command failed ({error.returncode}): {shlex.join(error.cmd)}", file=sys.stderr)
        return error.returncode if error.returncode > 0 else 1
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"Mise cleanup stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

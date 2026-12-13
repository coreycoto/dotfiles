"""Discover local version selectors outside Mise's tracked configuration."""

import json
import os
import re
import stat
import tomllib
from collections import defaultdict
from pathlib import Path


VERSION_FILES = {
    ".bun-version": "bun",
    ".node-version": "node",
    ".nvmrc": "node",
    ".python-version": "python",
    ".ruby-version": "ruby",
    ".go-version": "go",
    "rust-toolchain": "rust",
}
CONFIG_FILES = {
    ".tool-versions", "mise.toml", ".mise.toml", "mise.lock", ".mise.lock",
    "package.json", "bun.lock", "package-lock.json", "pnpm-lock.yaml",
    "rust-toolchain.toml", "pyvenv.cfg", "devcontainer.json",
} | VERSION_FILES.keys()
GENERATED = {
    ".git", ".turbo", ".next", ".cache", ".venv", ".artifacts", ".ci-artifacts",
    ".wrangler", "dist", "coverage", "node_modules", "bun_modules", "vendor",
}
DATALESS = getattr(stat, "SF_DATALESS", 0)
VERSION = re.compile(r"v?(\d+(?:\.\d+)*)(?:\.[xX*])?")


def version_key(text):
    # Prefer stable versions over prereleases with the same numeric version.
    main, separator, suffix = text.removeprefix("v").partition("-")
    numeric = re.fullmatch(r"\d+(?:\.\d+)*", main)
    return (numeric is not None, tuple(map(int, main.split("."))) if numeric else (),
            not separator, suffix, text)


def selector_file(name):
    return name in CONFIG_FILES or (
        name.startswith(("mise.", ".mise.")) and name.endswith(".toml")
    )


class ProjectPins:
    def __init__(self, home, versions, extra_roots, env):
        defaults = (home / "Projects", home / ".codex/worktrees")
        self.required_roots = {root.resolve() for root in extra_roots}
        self.roots = [root.resolve() for root in defaults] + sorted(self.required_roots)
        self.config = Path(env.get("MISE_CONFIG_DIR",
                                  Path(env.get("XDG_CONFIG_HOME", home / ".config")) / "mise"))
        state = Path(env.get("XDG_STATE_HOME", home / ".local/state"))
        mise_state = Path(env.get("MISE_STATE_DIR", state / "mise"))
        self.tracked = mise_state / "tracked-configs"
        self.stubs = mise_state / "tracked-stubs"
        self.versions = versions
        self.aliases = defaultdict(set)
        for tool in versions:
            self.aliases[tool].add(tool)
            self.aliases[tool.rsplit(":", 1)[-1].rsplit("/", 1)[-1]].add(tool)
        if "codex" in versions:
            self.aliases["@openai/codex"].add("codex")
        self.reasons = {}
        self.errors = []
        self.signatures = {}

    def pin(self, alias, spec, path, selector=False):
        if isinstance(spec, dict):
            spec = spec.get("version", spec.get("versions"))
        if isinstance(spec, list):
            for value in spec:
                self.pin(alias, value, path, selector)
            return
        if not isinstance(spec, str):
            return
        spec = spec.strip().removeprefix("prefix:")
        canonical = alias.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
        for tool in self.aliases.get(alias, self.aliases.get(canonical, set())):
            installed = self.versions[tool]
            match = VERSION.fullmatch(spec)
            if match:
                selector_version = match[1]
                if selector_version in installed:
                    matches = {selector_version}
                else:
                    prefix = [v for v in installed if v.startswith(selector_version + ".")]
                    matches = {max(prefix, key=version_key)} if prefix else set()
            elif spec in {"latest", "system", ""} or spec.startswith("path:"):
                matches = set()
            elif selector:
                # Moving labels, templates and other unresolved selectors are ambiguous.
                matches = installed
            else:
                # A dependency range is not an exact pin; lockfile selections are checked separately.
                matches = set()
            for version in matches:
                self.reasons.setdefault((tool, version), path)

    def paths(self):
        seen = set()
        for path in self.config.glob("**/*.toml"):
            if path.is_file():
                seen.add(path)
                yield path

        def onerror(error):
            self.errors.append(Path(error.filename))
        for root in self.roots:
            if not root.is_dir():
                if root in self.required_roots or root.exists():
                    self.errors.append(root)
                continue
            for directory, dirs, files in os.walk(root, followlinks=False, onerror=onerror):
                parent = Path(directory)
                has_venv = ".venv" in dirs
                dirs[:] = [
                    name for name in dirs
                    if name not in GENERATED and not (parent / name).is_symlink()
                    and not (getattr((parent / name).lstat(), "st_flags", 0) & DATALESS)
                ]
                paths = [parent / name for name in files
                         if selector_file(name) or (
                             parent.name == "workflows" and parent.parent.name == ".github"
                             and name.endswith((".yml", ".yaml"))
                         )]
                if has_venv and (parent / ".venv/pyvenv.cfg").is_file():
                    paths.append(parent / ".venv/pyvenv.cfg")
                for path in paths:
                    if path not in seen:
                        seen.add(path)
                        yield path
        if self.tracked.is_dir():
            for link in self.tracked.iterdir():
                if link.is_symlink():
                    path = link.resolve()
                    if path not in seen and path.exists() and not GENERATED.intersection(path.parts):
                        seen.add(path)
                        yield path

    def collect(self):
        if self.stubs.is_dir():
            for stub in self.stubs.iterdir():
                if stub.is_symlink():
                    self.read_stub(str(stub.resolve()), stub)
                elif stub.is_file():
                    try:
                        self.read_stub(stub.read_text(), stub)
                    except (OSError, UnicodeError):
                        self.errors.append(stub)
        aliases = "|".join(re.escape(a) for a in sorted(self.aliases, key=len, reverse=True))
        references = re.compile(r"(?<![\w./:-])(" + aliases + r")@v?(\d+(?:\.\d+)*)(?![\d.])")
        absolute = re.compile(r"/mise/installs/([^/\s]+)/(\d+(?:\.\d+)*)(?=/|[\s\'\"]|$)")
        workflow = re.compile(r"^\s*(" + aliases + r")(?:[-_]version)?\s*:\s*['\"v]?([\d.]+)")
        self.input_paths = set(self.paths())
        for path in sorted(self.input_paths):
            try:
                info = path.stat()
                if getattr(info, "st_flags", 0) & DATALESS:
                    if any(path.is_relative_to(root) for root in self.roots):
                        self.errors.append(path)
                    # Tracked archival copies may exist only in cloud storage.
                    continue
                body = path.read_text()
                self.signatures[path] = (info.st_mtime_ns, info.st_size)
                self.read(path, body, references, workflow, absolute)
            except FileNotFoundError:
                continue
            except json.JSONDecodeError:
                # Invalid package manifests cannot select an installed tool version.
                continue
            except (OSError, ValueError, UnicodeError):
                self.errors.append(path)

    def read_stub(self, body, path):
        references = re.findall(r"/mise/installs/([^/\s]+)/([\d.]+)", body)
        references.extend(re.findall(r"([\w:/.-]+)@v?(\d+(?:\.\d+)+)", body))
        if not references:
            self.errors.append(path)
        for alias, version in references:
            self.pin(alias, version.rstrip("."), path, selector=True)

    def read(self, path, body, references, workflow, absolute):
        name = path.name
        if name in VERSION_FILES:
            for line in body.splitlines():
                self.pin(VERSION_FILES[name], line.partition("#")[0], path, selector=True)
        elif name == ".tool-versions":
            for line in body.splitlines():
                fields = line.partition("#")[0].split()
                if fields:
                    self.pin(fields[0], fields[1:], path, selector=True)
        elif name.endswith(".toml") or name in {"mise.lock", ".mise.lock"}:
            data = tomllib.loads(body)
            for tool, version in data.get("tools", {}).items():
                self.pin(tool, version, path, selector=True)
            if name in {"mise.lock", ".mise.lock"}:
                for tool, version in data.items():
                    self.pin(tool, version, path, selector=True)
            if name == "rust-toolchain.toml":
                self.pin("rust", data.get("toolchain", {}).get("channel"), path, selector=True)
        elif name == "package.json":
            data = json.loads(body)
            runner, _, version = data.get("packageManager", "").rpartition("@")
            self.pin(runner, version.split("+")[0], path)
            for section in ("dependencies", "devDependencies", "optionalDependencies", "volta", "engines"):
                for tool, version in (data.get(section) or {}).items():
                    self.pin(tool, version, path)
        elif name == "package-lock.json":
            for location, data in json.loads(body).get("packages", {}).items():
                if "node_modules/" in location:
                    self.pin(location.rsplit("node_modules/", 1)[1], data.get("version"), path)
        if name in {"bun.lock", "pnpm-lock.yaml", "devcontainer.json"} or name.endswith((".yml", ".yaml")):
            for alias, version in references.findall(body):
                self.pin(alias, version, path)
        if name.endswith((".yml", ".yaml")):
            for line in body.splitlines():
                match = workflow.match(line)
                if match:
                    self.pin(*match.groups(), path, selector=True)
        for alias, version in absolute.findall(body):
            self.pin(alias, version, path)

    def same_paths(self):
        return self.input_paths == set(self.paths()) and not self.errors

    def unchanged(self):
        try:
            for path, previous in self.signatures.items():
                current = path.stat()
                if (current.st_mtime_ns, current.st_size) != previous:
                    return False
        except OSError:
            return False
        return True

#!/usr/bin/env python3
# Copyright (c) 2026 Brendan Bank
# SPDX-License-Identifier: BSD-2-Clause

"""Fix the npm advisories that Dependabot leaves open.

Driven by ``.github/workflows/pnpm-audit-fix.yml``; runnable locally
too (it only edits ``package.json`` files and pnpm lockfiles).

Dependabot's security updates move a version in ``package.json`` or in
the lockfile. Most of atrium's vulnerable npm packages are transitive
and pinned through ``pnpm.overrides``, which Dependabot never edits, so
those alerts sit open until someone raises the override floor by hand
(semver, postcss-selector-parser and minimatch all went that way).
This script takes that step for every advisory ``pnpm audit``
reports, in both pnpm projects:

- ``.``        the root workspace (packages/*, the hello-world example)
- ``frontend`` the SPA, locked standalone with ``--ignore-workspace``

For each advisory with a patched version:

1. If ``pnpm.overrides`` has an entry for the package on the same major
   as the fix, raise its floor to ``^<first patched>``.
2. Otherwise run ``pnpm update --depth Infinity`` for the package, which
   is enough when every dependent's range already admits the fix.

Then it relocks, dedupes (CI's ``pnpm dedupe --check`` gate), audits
again, and writes a Markdown summary listing what it fixed and what
still needs a person: an advisory with no patched release, a fix on a
different major than the override, or a dependent that pins the
vulnerable range.

Usage:
  ./scripts/pnpm-audit-fix.py [--summary PATH]

Exit status: 0 when the tree changed, 3 when there was nothing to
change, 1 on error.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (project dir, extra pnpm flags). frontend/ is deliberately outside the
# workspace; ``--ignore-workspace`` is needed even though its .npmrc sets
# it, because ``pnpm update`` does not honour that setting.
PROJECTS: list[tuple[str, list[str]]] = [
    (".", []),
    ("frontend", ["--ignore-workspace"]),
]

NOTHING_TO_DO = 3

_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


@dataclass
class Advisory:
    module: str
    ghsa: str
    severity: str
    title: str
    url: str
    vulnerable: str
    patched: str

    @property
    def first_patched(self) -> tuple[int, int, int] | None:
        """Lowest version in ``patched``, or None when there is none.

        pnpm reports ``<0.0.0`` for an advisory with no fix.
        """
        m = re.search(r">=\s*v?(\d+\.\d+\.\d+)", self.patched)
        return _parse(m.group(1)) if m else None


def _parse(text: str) -> tuple[int, int, int] | None:
    m = _VERSION_RE.search(text)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def _fmt(v: tuple[int, int, int]) -> str:
    return ".".join(map(str, v))


def _pnpm(
    project: str, flags: list[str], *args: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    cmd = ["pnpm", *args, *flags]
    proc = subprocess.run(cmd, cwd=ROOT / project, text=True, capture_output=True)
    if check and proc.returncode != 0:
        sys.exit(f"`{' '.join(cmd)}` in {project} failed:\n{proc.stdout}\n{proc.stderr}")
    return proc


def audit(project: str, flags: list[str]) -> list[Advisory]:
    # pnpm audit exits non-zero whenever it finds something; read the JSON.
    proc = _pnpm(project, flags, "audit", "--json", check=False)
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        sys.exit(f"pnpm audit in {project} returned no JSON:\n{proc.stderr}")
    if "advisories" not in data:
        sys.exit(f"pnpm audit in {project} failed:\n{proc.stdout}\n{proc.stderr}")
    found = []
    for a in data["advisories"].values():
        found.append(
            Advisory(
                module=a["module_name"],
                ghsa=a.get("github_advisory_id") or str(a.get("id")),
                severity=a.get("severity", "unknown"),
                title=a.get("title", ""),
                url=a.get("url", ""),
                vulnerable=a.get("vulnerable_versions", ""),
                patched=a.get("patched_versions", ""),
            )
        )
    return sorted(found, key=lambda a: (a.module, a.ghsa))


def raise_override(project: str, adv: Advisory) -> str | None:
    """Raise the package's override floor. Returns a note, or None if it has no override."""
    path = ROOT / project / "package.json"
    text = path.read_text()
    overrides = json.loads(text).get("pnpm", {}).get("overrides", {})
    if adv.module not in overrides:
        return None
    current = overrides[adv.module]
    floor = _parse(current)
    fix = adv.first_patched
    assert fix is not None
    if floor is None or not re.fullmatch(r"[\^~]?\d+\.\d+\.\d+", current):
        return f"override `{current}` is not a plain floor; left alone"
    if floor[0] != fix[0]:
        return f"override is on {floor[0]}.x but the fix is in {fix[0]}.x; left alone"
    if floor >= fix:
        return f"override `{current}` already admits the fix"
    new = f"^{_fmt(fix)}"
    # Edit the one line in place so the file keeps its formatting.
    pattern = re.compile(rf'("{re.escape(adv.module)}"\s*:\s*")' + re.escape(current) + '"')
    text, n = pattern.subn(lambda m: f'{m.group(1)}{new}"', text, count=1)
    if n != 1:
        return f"could not find the `{adv.module}` override line; left alone"
    path.write_text(text)
    return f"override floor `{current}` -> `{new}`"


def fix_project(project: str, flags: list[str]) -> tuple[list[str], list[str]]:
    """Returns (fixed lines, manual lines) for the summary."""
    before = audit(project, flags)
    if not before:
        return [], []

    notes: dict[str, str] = {}
    to_update: list[str] = []
    for adv in before:
        if adv.first_patched is None:
            notes[adv.ghsa] = "no patched release yet"
            continue
        note = raise_override(project, adv)
        if note is None:
            to_update.append(adv.module)
            notes[adv.ghsa] = "`pnpm update --depth Infinity`"
        else:
            notes[adv.ghsa] = note

    update_flags = ["-r"] if project == "." else []
    for module in sorted(set(to_update)):
        _pnpm(
            project,
            flags,
            "update",
            *update_flags,
            "--depth",
            "Infinity",
            "--lockfile-only",
            "--ignore-scripts",
            module,
        )
    _pnpm(project, flags, "install", "--lockfile-only", "--ignore-scripts")
    _pnpm(project, flags, "dedupe", "--lockfile-only", "--ignore-scripts")

    still = {a.ghsa for a in audit(project, flags)}
    fixed, manual = [], []
    for adv in before:
        line = (
            f"`{adv.module}` {adv.vulnerable} ({adv.severity}, "
            f"[{adv.ghsa}]({adv.url}): {adv.title}) - {notes[adv.ghsa]}"
        )
        (manual if adv.ghsa in still else fixed).append(line)
    return fixed, manual


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--summary", type=Path, help="write a Markdown summary here")
    args = parser.parse_args()

    sections: list[str] = []
    any_fixed = False
    for project, flags in PROJECTS:
        lock = "pnpm-lock.yaml" if project == "." else f"{project}/pnpm-lock.yaml"
        fixed, manual = fix_project(project, flags)
        if not fixed and not manual:
            continue
        any_fixed |= bool(fixed)
        lines = [f"### `{lock}`", ""]
        if fixed:
            lines += ["Fixed:", "", *[f"- {f}" for f in fixed], ""]
        if manual:
            lines += ["Still open, needs a person:", "", *[f"- {m}" for m in manual], ""]
        sections.append("\n".join(lines))

    changed = subprocess.run(
        [
            "git",
            "status",
            "--porcelain",
            "--",
            "package.json",
            "pnpm-lock.yaml",
            "frontend/package.json",
            "frontend/pnpm-lock.yaml",
        ],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()

    summary = "\n".join(sections) if sections else "No advisories reported by `pnpm audit`."
    print(summary)
    if args.summary:
        args.summary.write_text(summary + "\n")
    return 0 if (changed and any_fixed) else NOTHING_TO_DO


if __name__ == "__main__":
    sys.exit(main())

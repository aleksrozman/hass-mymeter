#!/usr/bin/env python3
"""Compute next semantic version, update version files, and build release notes.

Used by `.github/workflows/release.yml` and runnable locally for dry runs:
    python scripts/bump_version.py --dry-run
    python scripts/bump_version.py --bump minor --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = REPO_ROOT / "custom_components" / "mymeter" / "manifest.json"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_BREAKING_SUBJECT_RE = re.compile(r"^[a-z]+(?:\([^)]+\))?!:")
_FEAT_RE = re.compile(r"^feat(?:\(([^)]+)\))?:\s*(.+)$", re.IGNORECASE)
_FIX_RE = re.compile(r"^fix(?:\(([^)]+)\))?:\s*(.+)$", re.IGNORECASE)
_PYPROJECT_VERSION_RE = re.compile(r'(?m)^(version\s*=\s*")([^"]+)(")')


@dataclass(frozen=True, slots=True)
class CommitInfo:
    """A git commit summarized for version bumping and release notes."""

    sha: str
    subject: str
    body: str = ""


@dataclass(frozen=True, slots=True)
class ReleasePlan:
    """Computed release decision and version metadata."""

    should_release: bool
    reason: str
    previous_tag: str | None
    current_version: str
    next_version: str
    bump_type: str
    commits: list[CommitInfo]


def parse_semver(raw: str) -> tuple[int, int, int]:
    """Parse a semantic version string (`0.1.0` or `v0.1.0`) into `(major, minor, patch)`."""
    match = _SEMVER_RE.match(raw.strip())
    if not match:
        raise ValueError(f"Invalid semantic version: {raw!r}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def format_semver(parts: tuple[int, int, int]) -> str:
    """Format `(major, minor, patch)` as `MAJOR.MINOR.PATCH`."""
    return f"{parts[0]}.{parts[1]}.{parts[2]}"


def detect_bump_type(commits: list[CommitInfo]) -> str:
    """Determine `major`, `minor`, or `patch` from commit messages using Conventional Commits."""
    has_minor = False
    for commit in commits:
        if _BREAKING_SUBJECT_RE.match(commit.subject) or "BREAKING CHANGE:" in commit.body:
            return "major"
        if _FEAT_RE.match(commit.subject):
            has_minor = True
    return "minor" if has_minor else "patch"


def bump_semver(version: str, bump_type: str) -> str:
    """Increment a semantic version according to `major`, `minor`, or `patch`."""
    major, minor, patch = parse_semver(version)
    if bump_type == "major":
        return format_semver((major + 1, 0, 0))
    if bump_type == "minor":
        return format_semver((major, minor + 1, 0))
    if bump_type == "patch":
        return format_semver((major, minor, patch + 1))
    raise ValueError(f"Unsupported bump type: {bump_type!r}")


def plan_release(
    *,
    current_version: str,
    previous_tag: str | None,
    commits: list[CommitInfo],
    requested_bump: str = "auto",
    explicit_version: str | None = None,
) -> ReleasePlan:
    """Compute whether to release and what the next semantic version should be."""
    relevant_commits = [
        c
        for c in commits
        if not c.subject.lower().startswith("chore(release):") and "[skip release]" not in c.subject
    ]

    if explicit_version:
        normalized = format_semver(parse_semver(explicit_version))
        return ReleasePlan(
            should_release=True,
            reason="explicit_version",
            previous_tag=previous_tag,
            current_version=current_version,
            next_version=normalized,
            bump_type="explicit",
            commits=relevant_commits,
        )

    if previous_tag is None:
        if requested_bump == "auto":
            return ReleasePlan(
                should_release=True,
                reason="initial_release",
                previous_tag=None,
                current_version=current_version,
                next_version=format_semver(parse_semver(current_version)),
                bump_type="initial",
                commits=relevant_commits,
            )
        next_ver = bump_semver(current_version, requested_bump)
        return ReleasePlan(
            should_release=True,
            reason=f"manual_{requested_bump}_bump",
            previous_tag=None,
            current_version=current_version,
            next_version=next_ver,
            bump_type=requested_bump,
            commits=relevant_commits,
        )

    if not relevant_commits and requested_bump == "auto":
        return ReleasePlan(
            should_release=False,
            reason="no_new_commits",
            previous_tag=previous_tag,
            current_version=current_version,
            next_version=current_version,
            bump_type="none",
            commits=[],
        )

    cur_tuple = parse_semver(current_version)
    prev_tuple = parse_semver(previous_tag)

    # If the version in manifest.json was already bumped ahead of the last tag,
    # honor it directly in auto mode instead of double-bumping.
    if requested_bump == "auto" and cur_tuple > prev_tuple:
        return ReleasePlan(
            should_release=True,
            reason="manifest_already_bumped",
            previous_tag=previous_tag,
            current_version=current_version,
            next_version=format_semver(cur_tuple),
            bump_type="manual_manifest",
            commits=relevant_commits,
        )

    base_version = format_semver(max(cur_tuple, prev_tuple))
    bump_type = detect_bump_type(relevant_commits) if requested_bump == "auto" else requested_bump
    next_ver = bump_semver(base_version, bump_type)

    return ReleasePlan(
        should_release=True,
        reason=f"{bump_type}_bump",
        previous_tag=previous_tag,
        current_version=current_version,
        next_version=next_ver,
        bump_type=bump_type,
        commits=relevant_commits,
    )


def format_release_notes(
    plan: ReleasePlan,
    *,
    repository: str | None = None,
) -> str:
    """Build categorized Markdown release notes from commits in `plan`."""
    breaking: list[str] = []
    features: list[str] = []
    fixes: list[str] = []
    other: list[str] = []

    for commit in plan.commits:
        short_sha = commit.sha[:7]
        entry = f"- {commit.subject} ({short_sha})"
        if _BREAKING_SUBJECT_RE.match(commit.subject) or "BREAKING CHANGE:" in commit.body:
            breaking.append(entry)
        elif _FEAT_RE.match(commit.subject):
            features.append(entry)
        elif _FIX_RE.match(commit.subject):
            fixes.append(entry)
        else:
            other.append(entry)

    sections: list[str] = [f"## What's Changed in v{plan.next_version}"]
    if breaking:
        sections.append("### Breaking Changes\n" + "\n".join(breaking))
    if features:
        sections.append("### Features\n" + "\n".join(features))
    if fixes:
        sections.append("### Bug Fixes\n" + "\n".join(fixes))
    if other:
        sections.append("### Other Changes\n" + "\n".join(other))

    if not (breaking or features or fixes or other):
        if plan.previous_tag is None:
            sections.append("- Initial release of `hass-mymeter`.")
        else:
            sections.append("- Maintenance release.")

    if repository and plan.previous_tag:
        sections.append(
            f"**Full Changelog**: https://github.com/{repository}/compare/"
            f"{plan.previous_tag}...v{plan.next_version}"
        )

    return "\n\n".join(sections) + "\n"


def update_version_files(
    new_version: str,
    *,
    manifest_path: Path = MANIFEST_PATH,
    pyproject_path: Path = PYPROJECT_PATH,
) -> None:
    """Update the version string in both `manifest.json` and `pyproject.toml`."""
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_data["version"] = new_version
    manifest_path.write_text(json.dumps(manifest_data, indent=2) + "\n", encoding="utf-8")

    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    updated_pyproject, count = _PYPROJECT_VERSION_RE.subn(
        rf"\g<1>{new_version}\g<3>", pyproject_text, count=1
    )
    if count != 1:
        raise RuntimeError(f"Failed to update version in {pyproject_path}")
    pyproject_path.write_text(updated_pyproject, encoding="utf-8")


def _run_git(args: list[str], cwd: Path = REPO_ROOT) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def get_latest_semver_tag(cwd: Path = REPO_ROOT) -> str | None:
    """Return the highest semantic version tag (`vX.Y.Z`) reachable in git, or `None`."""
    tags_raw = _run_git(["tag", "--list", "v*"], cwd=cwd)
    parsed: list[tuple[tuple[int, int, int], str]] = []
    for tag in tags_raw.splitlines():
        tag = tag.strip()
        try:
            parsed.append((parse_semver(tag), tag))
        except ValueError:
            continue
    if not parsed:
        return None
    parsed.sort(key=lambda item: item[0])
    return parsed[-1][1]


def get_commits_since(previous_tag: str | None, cwd: Path = REPO_ROOT) -> list[CommitInfo]:
    """Return commits since `previous_tag` (or all commits if no tag exists yet)."""
    rev_range = f"{previous_tag}..HEAD" if previous_tag else "HEAD"
    raw = _run_git(
        ["log", rev_range, "--no-merges", "--format=%H%x1f%s%x1f%b%x1e"],
        cwd=cwd,
    )
    if not raw:
        return []
    commits: list[CommitInfo] = []
    for record in raw.split("\x1e"):
        record = record.strip()
        if not record:
            continue
        parts = record.split("\x1f", maxsplit=2)
        if len(parts) < 2:
            continue
        sha = parts[0].strip()
        subject = parts[1].strip()
        body = parts[2].strip() if len(parts) > 2 else ""
        if sha and subject:
            commits.append(CommitInfo(sha=sha, subject=subject, body=body))
    return commits


def _write_github_outputs(outputs: dict[str, str]) -> None:
    gh_output = os.environ.get("GITHUB_OUTPUT")
    if not gh_output:
        return
    with Path(gh_output).open("a", encoding="utf-8") as fh:
        for key, value in outputs.items():
            fh.write(f"{key}={value}\n")


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="Plan and apply a hass-mymeter version release.")
    parser.add_argument(
        "--bump",
        choices=("auto", "patch", "minor", "major"),
        default="auto",
        help="Version bump strategy (default: auto via Conventional Commits)",
    )
    parser.add_argument(
        "--version",
        dest="explicit_version",
        help="Explicit target version (e.g. 0.2.0), overriding --bump",
    )
    parser.add_argument(
        "--notes-file",
        type=Path,
        help="Optional path to write Markdown release notes",
    )
    parser.add_argument(
        "--repository",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="GitHub repository slug (`owner/repo`) for compare URLs",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute version and release notes without modifying files",
    )
    args = parser.parse_args()

    manifest_data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    current_version = str(manifest_data["version"])
    previous_tag = get_latest_semver_tag()
    commits = get_commits_since(previous_tag)

    plan = plan_release(
        current_version=current_version,
        previous_tag=previous_tag,
        commits=commits,
        requested_bump=args.bump,
        explicit_version=args.explicit_version,
    )

    notes = format_release_notes(plan, repository=args.repository or None)
    if args.notes_file:
        args.notes_file.write_text(notes, encoding="utf-8")

    if plan.should_release and not args.dry_run:
        update_version_files(plan.next_version)

    _write_github_outputs(
        {
            "should_release": "true" if plan.should_release else "false",
            "version": plan.next_version,
            "tag": f"v{plan.next_version}",
            "previous_tag": plan.previous_tag or "",
            "bump_type": plan.bump_type,
        }
    )

    print(
        f"should_release={plan.should_release} reason={plan.reason} "
        f"previous_tag={plan.previous_tag} current={plan.current_version} "
        f"next={plan.next_version}"
    )
    if args.dry_run:
        print("\n--- Release Notes Preview ---\n" + notes)


if __name__ == "__main__":
    main()

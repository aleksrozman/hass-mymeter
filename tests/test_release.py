"""Unit tests for the automated release version bumper and release-notes generator."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.bump_version import (
    CommitInfo,
    bump_semver,
    detect_bump_type,
    format_release_notes,
    parse_semver,
    plan_release,
    update_version_files,
)


class TestVersionBumping:
    """Tests for semver parsing, Conventional Commits detection, and release planning."""

    def test_parse_and_bump_semver(self) -> None:
        assert parse_semver("0.1.0") == (0, 1, 0)
        assert parse_semver("v1.2.3") == (1, 2, 3)
        assert bump_semver("0.1.0", "patch") == "0.1.1"
        assert bump_semver("0.1.0", "minor") == "0.2.0"
        assert bump_semver("0.1.0", "major") == "1.0.0"

        with pytest.raises(ValueError, match="Invalid semantic version"):
            parse_semver("not-a-version")

    def test_detect_bump_type_from_conventional_commits(self) -> None:
        assert detect_bump_type([CommitInfo("aaaa111", "fix: handle empty CSV")]) == "patch"
        assert (
            detect_bump_type(
                [
                    CommitInfo("aaaa111", "fix: small bug"),
                    CommitInfo("bbbb222", "feat(config): select accounts"),
                ]
            )
            == "minor"
        )
        assert detect_bump_type([CommitInfo("cccc333", "feat!: drop legacy format")]) == "major"
        assert (
            detect_bump_type(
                [CommitInfo("dddd444", "refactor: cleanup", "BREAKING CHANGE: new config schema")]
            )
            == "major"
        )

    def test_initial_release_publishes_current_version(self) -> None:
        plan = plan_release(
            current_version="0.1.0",
            previous_tag=None,
            commits=[CommitInfo("1111111", "feat: initial integration")],
            requested_bump="auto",
        )
        assert plan.should_release is True
        assert plan.next_version == "0.1.0"
        assert plan.reason == "initial_release"

    def test_subsequent_release_bumps_patch_minor_major(self) -> None:
        patch_plan = plan_release(
            current_version="0.1.0",
            previous_tag="v0.1.0",
            commits=[CommitInfo("2222222", "fix: parse negative balance")],
            requested_bump="auto",
        )
        assert patch_plan.should_release is True
        assert patch_plan.next_version == "0.1.1"

        minor_plan = plan_release(
            current_version="0.1.0",
            previous_tag="v0.1.0",
            commits=[CommitInfo("3333333", "feat: add brand icons")],
            requested_bump="auto",
        )
        assert minor_plan.should_release is True
        assert minor_plan.next_version == "0.2.0"

    def test_skips_when_only_release_commit_exists(self) -> None:
        plan = plan_release(
            current_version="0.1.1",
            previous_tag="v0.1.1",
            commits=[CommitInfo("4444444", "chore(release): v0.1.1 [skip ci]")],
            requested_bump="auto",
        )
        assert plan.should_release is False
        assert plan.reason == "no_new_commits"

    def test_honors_manual_manifest_bump_without_double_bumping(self) -> None:
        plan = plan_release(
            current_version="0.2.0",
            previous_tag="v0.1.0",
            commits=[CommitInfo("5555555", "feat: big update")],
            requested_bump="auto",
        )
        assert plan.should_release is True
        assert plan.next_version == "0.2.0"
        assert plan.reason == "manifest_already_bumped"

    def test_format_release_notes_groups_sections_and_compare_link(self) -> None:
        plan = plan_release(
            current_version="0.1.0",
            previous_tag="v0.1.0",
            commits=[
                CommitInfo("abc1234567", "feat: select accounts in config flow"),
                CommitInfo("def7654321", "fix: warn on missing widget HTML"),
                CommitInfo("9876543210", "docs: update Marketplace instructions"),
            ],
            requested_bump="auto",
        )
        notes = format_release_notes(plan, repository="aleksrozman/hass-mymeter")
        assert "## What's Changed in v0.2.0" in notes
        assert "### Features" in notes
        assert "### Bug Fixes" in notes
        assert "### Other Changes" in notes
        assert "abc1234" in notes
        assert "https://github.com/aleksrozman/hass-mymeter/compare/v0.1.0...v0.2.0" in notes

    def test_update_version_files_updates_manifest_and_pyproject(self, tmp_path: Path) -> None:
        manifest = tmp_path / "manifest.json"
        pyproject = tmp_path / "pyproject.toml"
        manifest.write_text(json.dumps({"domain": "mymeter", "version": "0.1.0"}, indent=2) + "\n")
        pyproject.write_text('[project]\nname = "hass-mymeter"\nversion = "0.1.0"\n')

        update_version_files("0.1.1", manifest_path=manifest, pyproject_path=pyproject)

        assert json.loads(manifest.read_text())["version"] == "0.1.1"
        assert 'version = "0.1.1"' in pyproject.read_text()

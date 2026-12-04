from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from fixture import add_module, commit, create_fixture, git, init

from verify_submodules import (
    Result,
    Rule,
    VerificationError,
    load_config,
    main,
    resolve_expected,
    verify,
    web_url_from_remote,
    write_summary,
)

LEAF = "vendor/outer/nested/middle/leaf with spaces"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return create_fixture(tmp_path)


def test_recursive_committed_pointers_and_named_submodules(repo: Path) -> None:
    results = verify(repo, "unused-fallback", {})
    assert [item.path for item in results] == [
        "vendor/outer",
        "vendor/outer/nested/middle",
        LEAF,
    ]
    assert all(item.status == "OK" for item in results)
    assert all(item.current_sha == item.expected_sha for item in results)


@pytest.mark.parametrize("tag", ["lightweight", "annotated"])
def test_tag_pins(repo: Path, tag: str) -> None:
    results = verify(repo, "main", {LEAF: Rule(tag=tag)})
    assert results[-1].status == "OK"
    assert results[-1].target == f"tag {tag}"


def test_branch_drift_and_full_commit_pin(repo: Path) -> None:
    remote = repo.parent / "leaf"
    pinned = git(remote, "rev-parse", "HEAD")
    (remote / "content.txt").write_text("new\n")
    commit(remote)
    assert verify(repo, "main", {})[-1].status == "OUT_OF_SYNC"
    assert verify(repo, "main", {LEAF: Rule(commit=pinned)})[-1].status == "OK"
    assert (
        verify(repo, "main", {LEAF: Rule(commit="f" * 40)})[-1].status == "OUT_OF_SYNC"
    )
    assert verify(repo, "main", {LEAF: Rule(tag="absent")})[-1].status == "ERROR"


def test_default_branch_and_yaml_override(repo: Path) -> None:
    git(repo, "config", "-f", ".gitmodules", "--unset", "submodule.named.outer.branch")
    commit(repo)
    assert verify(repo, "main", {})[0].status == "OK"
    assert verify(repo, "absent", {})[0].status == "ERROR"
    assert (
        verify(repo, "absent", {"vendor/outer": Rule(branch="main")})[0].status == "OK"
    )
    git(repo, "config", "-f", ".gitmodules", "submodule.named.outer.branch", ".")
    commit(repo)
    assert verify(repo, "main", {})[0].status == "OK"


def test_explicit_branch_wins_over_gitmodules(repo: Path) -> None:
    results = verify(repo, "main", {LEAF: Rule(branch="absent")})
    assert results[-1].status == "ERROR"


def test_exclusion_skips_descendants_and_unknown_paths_fail(repo: Path) -> None:
    results = verify(
        repo,
        "main",
        {"vendor/outer": Rule(exclude=True), LEAF: Rule(tag="absent")},
    )
    assert len(results) == 1
    assert results[0].status == "EXCLUDED"
    assert verify(repo, "main", {"typo": Rule()})[-1].status == "ERROR"


def test_uninitialized_checkout_is_not_silently_skipped(repo: Path) -> None:
    git(repo, "submodule", "deinit", "-f", "--", "vendor/outer")
    result = verify(repo, "main", {})[0]
    assert result.status == "ERROR"
    assert "Uninitialized" in result.detail


def test_checkout_head_does_not_replace_committed_gitlink(repo: Path) -> None:
    child = repo / LEAF
    git(child, "config", "user.name", "Fixture")
    git(child, "config", "user.email", "fixture@example.invalid")
    (child / "content.txt").write_text("local\n")
    new_head = commit(child)
    result = verify(repo, "main", {LEAF: Rule(commit=new_head)})[-1]
    assert result.status == "ERROR"
    assert result.current_sha != new_head
    assert "differs from committed gitlink" in result.detail


def test_canonical_remote_override_and_inaccessible_remote(repo: Path) -> None:
    git(repo / LEAF, "remote", "set-url", "origin", str(repo.parent / "absent"))
    result = verify(repo, "main", {})[-1]
    assert result.status == "ERROR"
    assert result.target == "branch main"
    results = verify(repo, "main", {LEAF: Rule(remote=str(repo.parent / "leaf"))})
    assert results[-1].status == "OK"


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        (
            "https://user:secret@github.com/ufs-community/HELM.git",
            "https://github.com/ufs-community/HELM",
        ),
        (
            "ssh://git@github.com/ufs-community/HELM.git",
            "https://github.com/ufs-community/HELM",
        ),
        (
            "git@github.com:ufs-community/HELM.git",
            "https://github.com/ufs-community/HELM",
        ),
        (
            "https://github.com/ufs-community/library%20with%20spaces.git",
            "https://github.com/ufs-community/library%20with%20spaces",
        ),
        ("/tmp/local-repository", None),
        ("file:///tmp/local-repository", None),
        ("https://github.com", None),
        ("https://bad host/org/repo.git", None),
    ],
)
def test_web_url_from_remote(remote: str, expected: str | None) -> None:
    assert web_url_from_remote(remote) == expected


def test_summary_links_use_effective_remotes_without_credentials(
    repo: Path, tmp_path: Path
) -> None:
    child = repo / LEAF
    current_sha = git(child, "rev-parse", "HEAD")
    canonical_remote = "https://user:secret@github.com/ufs-community/library.git"
    result = verify(
        repo,
        "develop",
        {LEAF: Rule(commit=current_sha, remote=canonical_remote)},
    )[-1]
    assert result.web_url == "https://github.com/ufs-community/library"

    summary = tmp_path / "summary.md"
    write_summary(
        [result],
        summary,
        "develop",
        "https://github.com/ufs-community/ufs-weather-model",
    )
    report = summary.read_text(encoding="utf-8")
    assert (
        "**Target Parent Branch:** "
        "[develop](https://github.com/ufs-community/ufs-weather-model/tree/develop)"
        in report
    )
    assert f"[{LEAF}](https://github.com/ufs-community/library)" in report
    assert (
        f"[`{current_sha[:8]}`]"
        f"(https://github.com/ufs-community/library/commit/{current_sha})" in report
    )
    assert f"commit {current_sha}" not in report
    assert "secret" not in report

    refs_summary = tmp_path / "refs-summary.md"
    write_summary(
        [
            Result(
                path="vendor/branch",
                current_sha=current_sha,
                expected_sha=current_sha,
                target="branch develop",
                web_url="https://github.com/ufs-community/branch-library",
                status="OK",
            ),
            Result(
                path="vendor/tag",
                current_sha=current_sha,
                expected_sha=current_sha,
                target="tag v1.2.3",
                web_url="https://github.com/ufs-community/tag-library",
                status="OK",
            ),
        ],
        refs_summary,
        "develop",
    )
    refs_report = refs_summary.read_text(encoding="utf-8")
    for kind in ("branch", "tag"):
        url = f"https://github.com/ufs-community/{kind}-library"
        sha_link = f"[`{current_sha[:8]}`]({url}/commit/{current_sha})"
        assert f"| [vendor/{kind}]({url}) | {sha_link} | {sha_link} | ✅ OK |" in (
            refs_report
        )
    assert "branch develop" not in refs_report
    assert "tag v1.2.3" not in refs_report


def test_verified_parent_descendants_are_checked_after_remote_error(repo: Path) -> None:
    git(
        repo / "vendor/outer",
        "remote",
        "set-url",
        "origin",
        str(repo.parent / "absent"),
    )
    results = verify(repo, "main", {LEAF: Rule(tag="annotated")})
    by_path = {result.path: result for result in results}
    assert by_path["vendor/outer"].status == "ERROR"
    assert by_path["vendor/outer/nested/middle"].status == "OK"
    assert by_path[LEAF].status == "OK"


def test_missing_ref_error_redacts_remote_url(repo: Path) -> None:
    remote = "https://user:secret@example.invalid/repository.git"
    with patch(
        "verify_submodules.git",
        side_effect=["", f"{'a' * 40}\trefs/heads/other\n"],
    ):
        with pytest.raises(VerificationError, match="from configured remote") as error:
            resolve_expected(repo, remote, Rule(), "main")
    assert remote not in str(error.value)


def test_committed_metadata_ignores_worktree_branch_edits(repo: Path) -> None:
    git(repo, "config", "-f", ".gitmodules", "submodule.named.outer.branch", "absent")
    assert verify(repo, "main", {})[0].status == "OK"


def test_valueless_gitmodules_entry_is_reported(repo: Path) -> None:
    gitmodules = repo / ".gitmodules"
    content = gitmodules.read_text(encoding="utf-8")
    assert "branch = main" in content
    gitmodules.write_text(
        content.replace("branch = main", "branch", 1), encoding="utf-8"
    )
    commit(repo)
    with pytest.raises(VerificationError, match="Malformed .gitmodules entry"):
        verify(repo, "main", {})


def test_missing_committed_metadata_fails(repo: Path) -> None:
    git(repo, "rm", ".gitmodules")
    commit(repo)
    with pytest.raises(VerificationError, match=".gitmodules paths do not match"):
        verify(repo, "main", {})


def test_declared_but_uncommitted_submodule_is_not_silently_skipped(
    tmp_path: Path,
) -> None:
    root = init(tmp_path / "root")
    (root / ".gitmodules").write_text(
        '[submodule "missing"]\npath = missing\nurl = /does/not/exist\n'
    )
    commit(root)
    with pytest.raises(VerificationError, match=".gitmodules paths do not match"):
        verify(root, "main", {})


@pytest.mark.parametrize(
    "content",
    [
        "",
        "other: {}",
        "submodules: []",
        "submodules: {../escape: {}}",
        "submodules: {/absolute: {}}",
        "submodules: {'.': {}}",
        "submodules: {a//b: {}}",
        "submodules: {a: {unknown: x}}",
        "submodules: {a: {commit: abc}}",
        "submodules: {a: {commit: 123}}",
        "submodules: {a: {commit: '" + "a" * 40 + "', tag: v1}}",
        "submodules: {a: {exclude: 'yes'}}",
        "submodules: {a: {exclude: true, branch: main}}",
        "submodules: {a: {branch: ''}}",
        "submodules: {a: {tag: '-bad'}}",
        "submodules: {a: {remote: '-bad'}}",
        "submodules: {a: {}, a: {}}",
        "submodules: {a: {branch: main, branch: other}}",
        "submodules: {a: !!python/object:builtins.object {}}",
    ],
)
def test_invalid_config_is_rejected(tmp_path: Path, content: str) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(content)
    with pytest.raises(VerificationError):
        load_config(config)


def test_valid_config_and_missing_file(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "submodules:\n"
        "  vendor/outer:\n"
        "    branch: main\n"
        "    remote: https://example.invalid/upstream\n"
        f"  '{LEAF}':\n"
        "    tag: annotated\n"
    )
    rules = load_config(config)
    assert rules[LEAF].tag == "annotated"
    assert rules["vendor/outer"].branch == "main"
    assert load_config(None) == {}
    with pytest.raises(VerificationError, match="Cannot read"):
        load_config(tmp_path / "missing.yaml")


def test_shallow_checkout_can_use_nonadvertised_commit_pin(tmp_path: Path) -> None:
    remote = init(tmp_path / "remote")
    pinned = git(remote, "rev-parse", "HEAD")
    (remote / "content.txt").write_text("new\n")
    commit(remote)
    root = init(tmp_path / "root")
    add_module(root, remote, "child")
    git(root / "child", "checkout", pinned)
    commit(root)
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", "--depth=1", root.as_uri(), str(clone))
    git(clone, "submodule", "update", "--init", "--depth=1")
    assert verify(clone, "main", {"child": Rule(commit=pinned)})[0].status == "OK"


def test_cli_exit_codes_json_and_summary(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    args = [
        "--repo-root",
        str(repo),
        "--target-branch",
        "main",
        "--json",
        "--step-summary",
        str(summary),
    ]
    git(
        repo,
        "remote",
        "add",
        "origin",
        "https://user:secret@github.com/ufs-community/ufs-weather-model.git",
    )
    assert main(args) == 0
    json_results = json.loads(capsys.readouterr().out)
    assert len(json_results) == 3
    assert json_results[0]["target"] == "branch main"
    report = summary.read_text()
    assert "## Submodule Verification Report" in report
    assert (
        "**Target Parent Branch:** "
        "[main](https://github.com/ufs-community/ufs-weather-model/tree/main)" in report
    )
    assert "secret" not in report
    assert (
        "| Submodule Path | Current SHA | Expected SHA | Status | Details |"
        in report
    )
    assert "✅ All 3 submodule(s) are in sync with their targets." in report
    git(repo / LEAF, "remote", "set-url", "origin", str(tmp_path / "missing"))
    assert main(args) == 1
    report = summary.read_text()
    assert "❌ **ERROR**" in report
    assert "> [!WARNING]" in report
    assert json.loads(capsys.readouterr().out)[-1]["status"] == "ERROR"
    assert main([*args, "--config", str(tmp_path / "missing.yaml")]) == 2
    assert main([*args, "--repo-root", str(tmp_path / "missing-repo")]) == 2


def test_action_script_summary_and_exit_codes(repo: Path, tmp_path: Path) -> None:
    project = Path(__file__).resolve().parents[1]
    action_path = project.parents[1] / "actions/verify-submodules/action.yml"
    action = yaml.safe_load(action_path.read_text(encoding="utf-8"))
    action_steps = action["runs"]["steps"]
    assert all("uses" not in step for step in action_steps)
    setup_script = action_steps[0]["run"]
    verify_script = action_steps[1]["run"]
    config = repo / "expected.yaml"
    summary = tmp_path / "summary.md"
    venv = tmp_path / "action-venv"
    env = {
        **os.environ,
        "TOOL_PROJECT": str(project),
        "VERIFY_VENV": str(venv),
        "VERIFY_PYTHON": str(venv / "bin/python"),
        "VERIFY_REPO": str(repo),
        "VERIFY_CONFIG": config.name,
        "VERIFY_BRANCH": "main",
        "GITHUB_STEP_SUMMARY": str(summary),
    }

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", verify_script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    setup = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", setup_script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert setup.returncode == 0, setup.stderr

    config.write_text(
        "submodules:\n  vendor/outer:\n    commit: '" + "f" * 40 + "'\n",
        encoding="utf-8",
    )
    mismatch = run()
    assert mismatch.returncode == 1, mismatch.stderr
    assert any(
        "| vendor/outer |" in line and "❌ **OUT_OF_SYNC**" in line
        for line in summary.read_text(encoding="utf-8").splitlines()
    )

    config.write_text("invalid: {}\n", encoding="utf-8")
    invalid = run()
    assert invalid.returncode == 2, invalid.stderr

    config.write_text("submodules: {}\n", encoding="utf-8")
    env["GITHUB_STEP_SUMMARY"] = ""
    success = run()
    assert success.returncode == 0, success.stderr


def test_summary_separates_excluded_submodules(repo: Path, tmp_path: Path) -> None:
    summary = tmp_path / "summary.md"
    results = verify(repo, "main", {"vendor/outer": Rule(exclude=True)})
    write_summary(results, summary, "main")
    report = summary.read_text(encoding="utf-8")
    assert "No submodules found." not in report
    assert "**Excluded from verification (1):** `vendor/outer`" in report
    assert "Target Parent Branch" in report


def test_empty_repository_and_summary_escaping(tmp_path: Path) -> None:
    root = init(tmp_path / "empty")
    assert verify(root, "main", {}) == []
    summary = tmp_path / "summary.md"
    summary.write_text("Existing summary\n")
    write_summary(
        [Result(path="a|b", current_sha="", detail="<script>\nfailure")],
        summary,
        "main",
    )
    text = summary.read_text()
    assert text.startswith("Existing summary\n")
    assert "a&#124;b" in text
    assert "&lt;script&gt; failure" in text
    assert "❌ **ERROR**" in text


def test_git_timeout_becomes_visible_error(repo: Path) -> None:
    with patch(
        "verify_submodules.subprocess.run",
        side_effect=subprocess.TimeoutExpired("git", 60),
    ):
        with pytest.raises(VerificationError, match="Git operation failed"):
            verify(repo, "main", {})


def test_remote_timeout_does_not_expose_credentials(
    repo: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    remote = "https://user:secret@example.invalid/repository.git"
    config = tmp_path / "config.yaml"
    config.write_text(f"submodules:\n  '{LEAF}':\n    remote: {remote}\n")
    summary = tmp_path / "summary.md"
    real_run = subprocess.run

    def run(
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        capture_output: bool,
        text: bool,
        timeout: int,
        check: bool,
    ) -> subprocess.CompletedProcess[str]:
        if "ls-remote" in args and remote in args:
            raise subprocess.TimeoutExpired(args, timeout)
        return real_run(
            args,
            cwd=cwd,
            env=env,
            capture_output=capture_output,
            text=text,
            timeout=timeout,
            check=check,
        )

    with patch("verify_submodules.subprocess.run", side_effect=run):
        assert (
            main(
                [
                    "--repo-root",
                    str(repo),
                    "--target-branch",
                    "main",
                    "--config",
                    str(config),
                    "--json",
                    "--step-summary",
                    str(summary),
                ]
            )
            == 1
        )

    output = capsys.readouterr()
    result = json.loads(output.out)[-1]
    assert result["status"] == "ERROR"
    assert "timed out after 60 seconds" in result["detail"]
    for text in (output.out, output.err, caplog.text, summary.read_text()):
        assert "secret" not in text
        assert remote not in text


def test_cli_help() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parents[1] / "verify_submodules.py"),
            "--help",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--target-branch" in completed.stdout

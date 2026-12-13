import os
from pathlib import Path
import subprocess

def _run_git(repo_dir: Path, args: list[str]) -> tuple[bool, str]:
    """Runs a git command inside repo_dir and returns (success, output)."""
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        out = (res.stdout or res.stderr).strip()
        return res.returncode == 0, out
    except FileNotFoundError:
        return False, "git binary not found"


def is_git_enabled(repo_dir: Path) -> bool:
    """Checks if auto-commit is allowed and repo_dir is inside a Git worktree."""
    flag = os.getenv("DBR_GIT_AUTO", "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if not repo_dir.exists():
        return False
    ok, out = _run_git(repo_dir, ["rev-parse", "--is-inside-work-tree"])
    return ok and out == "true"


def git_commit_repo(
    repo_dir: Path,
    message: str,
    paths: list[str] | None = None,
) -> tuple[bool, str]:
    """
    Stages specified relative paths (or all changes in repo_dir)
    and creates a Git commit if there are staged changes.
    """
    if not is_git_enabled(repo_dir):
        return False, "Git auto-commit skipped (not a git repo or disabled)"

    target_paths = paths if paths else ["."]
    ok, out = _run_git(repo_dir, ["add", "--", *target_paths])
    if not ok:
        return False, f"git add failed: {out}"

    # Check if anything is actually staged
    has_diff_ok, _ = _run_git(repo_dir, ["diff", "--cached", "--quiet"])
    if has_diff_ok:
        return True, "No file changes to commit"

    ok, out = _run_git(repo_dir, ["commit", "-m", message])
    if not ok:
        return False, f"git commit failed: {out}"

    return True, out


def git_tag_release(
    repo_dir: Path, version_tag: str, message: str
) -> tuple[bool, str]:
    """Creates or updates an annotated Git tag for a deployed release."""
    if not is_git_enabled(repo_dir):
        return False, "Git tagging skipped"

    tag_name = f"db-{version_tag}"
    ok, out = _run_git(
        repo_dir, ["tag", "-a", tag_name, "-f", "-m", message]
    )
    if not ok:
        return False, f"git tag failed: {out}"

    return True, f"Created Git tag {tag_name}"

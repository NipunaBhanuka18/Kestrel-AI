"""Pure git helpers for local benchmark fixtures (no ``app`` imports).

A fixture is a tiny git repository that models exactly one pull request:

* ``main`` points at the PR's **base** commit;
* exactly one other branch (the PR's head ref) points at the **head** commit, whose message is the PR title and
  body.

Every git call runs with an isolated configuration (no system or global config, no templates, no hooks,
``core.autocrlf=false``) so fixture commits hash to the same SHAs on every machine and the user's own git settings
(signing, line-ending conversion, hooks) cannot leak in.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from benchmarks.schema import BenchmarkCase

BASE_BRANCH = "main"
GIT_TIMEOUT_SECONDS = 30
_ISOLATED_CONFIG = ("-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.hooksPath=",
                    "-c", "core.fsmonitor=false", "-c", "gc.auto=0")


class FixtureError(Exception):
    """A local fixture is missing, malformed, or does not match the manifest."""


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    })
    env.update(extra or {})
    return env


def git(repo: Path, *args: str, env: dict[str, str] | None = None, check: bool = True) -> bytes:
    """Run ``git -C repo <args>`` with the isolated config; returns stdout bytes."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *_ISOLATED_CONFIG, *args],
        capture_output=True, env=git_env(env), timeout=GIT_TIMEOUT_SECONDS, check=False,
    )
    if check and proc.returncode != 0:
        raise FixtureError(f"git {' '.join(args[:3])} failed in {repo}: "
                           f"{proc.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return proc.stdout


def git_text(repo: Path, *args: str) -> str:
    return git(repo, *args).decode("utf-8").strip()


def resolve_fixture(manifest_dir: Path, case: BenchmarkCase) -> Path:
    if case.local_fixture_dir is None:
        raise FixtureError(f"{case.case_id} is not a local fixture case")
    return (manifest_dir / case.local_fixture_dir).resolve()


@dataclass(frozen=True)
class FixturePR:
    """Pull request metadata read from a fixture repository."""

    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    title: str
    body: str
    author: str


def read_pr(repo: Path) -> FixturePR:
    if not (repo / ".git").exists():
        raise FixtureError(f"fixture repository not found: {repo} (run scripts/build_benchmark_fixtures.py)")
    branches = git_text(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
    heads = [b for b in branches if b != BASE_BRANCH]
    if BASE_BRANCH not in branches or len(heads) != 1:
        raise FixtureError(f"{repo}: expected branch '{BASE_BRANCH}' plus exactly one PR branch, got {branches}")
    head_ref = heads[0]
    base_sha = git_text(repo, "rev-parse", f"refs/heads/{BASE_BRANCH}^{{commit}}")
    head_sha = git_text(repo, "rev-parse", f"refs/heads/{head_ref}^{{commit}}")
    message = git_text(repo, "log", "-1", "--format=%B", head_sha)
    title, _, body = message.partition("\n")
    author = git_text(repo, "log", "-1", "--format=%an", head_sha)
    return FixturePR(BASE_BRANCH, base_sha, head_ref, head_sha, title.strip(), body.strip(), author)


def changed_paths(repo: Path, base_sha: str, head_sha: str) -> list[str]:
    out = git_text(repo, "diff", "--name-only", "--no-renames", base_sha, head_sha)
    return [p for p in out.splitlines() if p]


def check_fixture(manifest_dir: Path, case: BenchmarkCase) -> list[str]:
    """Problems that would make the case unscoreable (empty list = wiring OK). Never raises."""
    try:
        repo = resolve_fixture(manifest_dir, case)
        pr = read_pr(repo)
    except FixtureError as exc:
        return [str(exc)]
    problems = []
    if pr.base_sha != case.base_sha:
        problems.append(f"base drift: {BASE_BRANCH}={pr.base_sha[:12]} manifest={case.base_sha[:12]}")
    if pr.head_sha != case.head_sha:
        problems.append(f"head drift: {pr.head_ref}={pr.head_sha[:12]} manifest={case.head_sha[:12]}")
    if not problems:
        merge_base = git_text(repo, "merge-base", pr.base_sha, pr.head_sha)
        if merge_base != pr.base_sha:
            problems.append("head is not a descendant of base")
        if case.target_file not in changed_paths(repo, pr.base_sha, pr.head_sha):
            problems.append(f"target file {case.target_file} is not changed by the PR")
    return problems

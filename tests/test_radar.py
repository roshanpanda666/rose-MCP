"""Project radar: scans throwaway git repos (never ~/0x) and fakes gh."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from rose import radar

OLD = "2020-01-01T12:00:00"


def git(repo: Path, *args: str, date: str = "") -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    if date:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout


def make_repo(path: Path, date: str = "") -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("hi\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "init", date=date)
    return path


@pytest.fixture
def projects(tmp_path, settings, monkeypatch):
    base = tmp_path / "projects"
    base.mkdir()
    settings(radar_root=str(base))
    monkeypatch.setattr(radar, "_local_run", lambda repo: None)
    return base


def by_name(data: dict) -> dict:
    return {r["name"]: r for r in data["repos"]}


def test_discover_finds_top_level_and_grouped_repos(projects):
    make_repo(projects / "alpha")
    make_repo(projects / "group" / "beta")
    (projects / "notes").mkdir()
    (projects / "alpha" / "node_modules" / "dep").mkdir(parents=True)
    assert [p.relative_to(projects).as_posix() for p in radar.discover()] == ["alpha", "group/beta"]


def test_scan_flags_uncommitted_stale_and_unpushed(projects):
    a = make_repo(projects / "alpha", date=OLD)
    git(a, "branch", "old-merged")                     # merged into main, last commit in 2020
    git(a, "checkout", "-qb", "wip")
    (a / "x.txt").write_text("x\n")
    git(a, "add", ".")
    git(a, "commit", "-qm", "wip work")                # fresh, not in main
    git(a, "remote", "add", "origin", str(projects / "nowhere.git"))
    git(a, "checkout", "-q", "main")
    (a / "README.md").write_text("changed\n")
    (a / "new.txt").write_text("new\n")
    make_repo(projects / "clean")

    data = radar.collect(stale_days=30, ci=False)
    r = by_name(data)["alpha"]
    assert r["default_branch"] == "main" and r["branch"] == "main"
    assert r["uncommitted"]["changed"] == 1 and r["uncommitted"]["untracked"] == 1
    assert r["stale_branches"] == [{"branch": "old-merged", "days": r["stale_branches"][0]["days"], "merged": True}]
    assert r["stale_branches"][0]["days"] > 365
    assert r["unpushed"] == [{"branch": "wip", "ahead": 1, "local_only": True}]
    assert r["flags"] == {"failing": False, "uncommitted": True, "unpushed": True, "stale": True, "quiet": False}
    assert not any(by_name(data)["clean"]["flags"].values())

    s = radar.summarize(data)
    assert (s["scanned"], s["attention"], s["uncommitted"], s["stale"], s["unpushed"]) == (2, 1, 1, 1, 1)
    md = radar.render(data, s)
    assert "## Uncommitted work" in md and "1 changed, 1 untracked" in md
    assert "`old-merged`" in md and "safe to delete" in md
    assert "`wip` 1 commits, no upstream" in md
    assert "## All clear\n\nclean" in md
    assert "## Failing builds" not in md


def test_repo_without_commits_names_its_branch(projects):
    (projects / "fresh").mkdir()
    git(projects / "fresh", "init", "-q", "-b", "main")
    (projects / "fresh" / "a.txt").write_text("a\n")
    r = by_name(radar.collect(ci=False))["fresh"]
    assert r["branch"] == "main" and r["uncommitted"]["untracked"] == 1


def test_quiet_repo_and_broken_repo(projects):
    make_repo(projects / "dusty", date=OLD)
    (projects / "broken" / ".git").mkdir(parents=True)  # looks like a repo, isn't one
    data = radar.collect(ci=False)
    assert by_name(data)["dusty"]["flags"]["quiet"]
    assert "error" in by_name(data)["broken"]
    md = radar.render(data)
    assert "## Quiet repos" in md and "## Could not check" in md


def test_ci_failures_only_latest_completed_run_per_workflow_and_branch(monkeypatch):
    runs = [  # newest first, as gh returns them
        {"workflowName": "CI", "headBranch": "main", "status": "in_progress", "conclusion": "",
         "createdAt": "2026-12-12T10:00:00Z"},
        {"workflowName": "CI", "headBranch": "main", "status": "completed", "conclusion": "failure",
         "createdAt": "2026-12-11T10:00:00Z", "url": "https://example.com/run/2"},
        {"workflowName": "CI", "headBranch": "main", "status": "completed", "conclusion": "success",
         "createdAt": "2026-12-10T10:00:00Z"},
        {"workflowName": "CI", "headBranch": "feature", "status": "completed", "conclusion": "success",
         "createdAt": "2026-12-10T09:00:00Z"},
        {"workflowName": "CI", "headBranch": "feature", "status": "completed", "conclusion": "failure",
         "createdAt": "2026-12-09T09:00:00Z"},
        {"workflowName": "CI", "headBranch": "deleted-branch", "status": "completed", "conclusion": "failure",
         "createdAt": "2026-12-08T09:00:00Z"},
    ]
    import rose.tools.github as gh
    seen = {}
    monkeypatch.setattr(gh, "github_ci_runs", lambda repo, branch, limit: seen.update(repo=repo, branch=branch) or runs)
    out = radar._ci("someone/thing", {"main", "feature"})
    assert seen == {"repo": "someone/thing", "branch": ""}
    assert out == {"runs_checked": 2, "failing": [{"workflow": "CI", "branch": "main", "conclusion": "failure",
                                                   "url": "https://example.com/run/2", "when": "2026-12-11"}]}


def test_github_origin_gets_ci_checked(projects, monkeypatch):
    a = make_repo(projects / "alpha")
    git(a, "remote", "add", "origin", "git@github.com:someone/alpha.git")
    monkeypatch.setattr(radar, "_ci", lambda slug, branches: {"runs_checked": 1, "failing": [
        {"workflow": "CI", "branch": "main", "conclusion": "failure", "url": "u", "when": "2026-12-11"}]})
    data = radar.collect(ci=True)
    r = by_name(data)["alpha"]
    assert r["github"] == "someone/alpha" and r["flags"]["failing"]
    assert "**alpha**: CI `CI` failure on `main`" in radar.render(data)


def test_gh_error_is_reported_not_fatal(projects, monkeypatch):
    a = make_repo(projects / "alpha")
    git(a, "remote", "add", "origin", "https://github.com/someone/alpha")

    def boom(slug, branches):
        raise radar.ToolError("gh is not logged in. Run: gh auth login")
    monkeypatch.setattr(radar, "_ci", boom)
    data = radar.collect(ci=True)
    assert "gh is not logged in" in by_name(data)["alpha"]["builds"]["ci_error"]
    assert "CI not checked" in radar.render(data)


def test_failed_local_run_counts_as_failing_build(projects, monkeypatch):
    make_repo(projects / "alpha")
    monkeypatch.setattr(radar, "_local_run", lambda repo: {"task": "test", "exit": 1, "days": 2})
    data = radar.collect(ci=False)
    assert by_name(data)["alpha"]["flags"]["failing"]
    assert "last local `test` run failed (exit 1, 2 days ago)" in radar.render(data)


def test_report_saves_digest(projects):
    make_repo(projects / "alpha")
    r = radar.report(ci=False, save=True)
    assert r["scanned"] == 1 and Path(r["saved"]).read_text() == r["markdown"]


def test_weekly_due_once_per_week(settings):
    settings(radar_day="friday", radar_time="09:30")
    st: dict = {}
    fri = datetime(2026, 11, 27, 9, 29)
    assert not radar.weekly_due(st, fri)
    assert radar.weekly_due(st, fri.replace(minute=31))
    assert not radar.weekly_due(st, fri.replace(hour=15))
    assert not radar.weekly_due(st, datetime(2026, 11, 28, 10))

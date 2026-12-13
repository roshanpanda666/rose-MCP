"""Project radar: a weekly health check of every git repo under radar_root (default ~/0x/projects).

Per repo it looks for:
* Failing builds: the latest GitHub Actions run of each workflow on each local branch (via gh, repos with a
  github.com origin only; the 30 newest runs), and the latest local `project_run` of the repo (~/rose/runs) if it exited non-zero.
  The radar never runs a build itself: building every repo weekly is slow and runs arbitrary repo code.
* Uncommitted work: changed and untracked files, and how long the oldest change has been sitting there.
* Unpushed commits: branches ahead of their upstream, and local-only branches with commits not in the default branch.
* Stale branches: local branches with no commit for radar_stale_days (default 30); merged ones are marked safe to delete.
* Quiet repos: no commit on any branch for QUIET_DAYS.

Read-only: only `git status`, `for-each-ref`, `rev-list`, `log` (hooks and fsmonitor off) and `gh run list`.
The digest is saved as markdown in ~/rose/reports/radar-YYYY-MM-DD.md. rose-watch writes it weekly
(radar_day / radar_time) and pushes a summary; `rose radar` and the project_radar tool give it any time.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from rose.common import ToolError
from rose.config import ROSE_HOME, load_config

REPORTS = ROSE_HOME / "reports"
QUIET_DAYS = 90
MAX_DEPTH = 2           # ~/0x/projects/<name> and ~/0x/projects/<group>/<name>
MAX_MTIME_FILES = 200   # files looked at for the age of the oldest uncommitted change
CI_BAD = {"failure", "timed_out", "startup_failure", "action_required"}
_GITHUB = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
_TRACK = re.compile(r"ahead (\d+)")
SKIP_DIRS = {"node_modules", ".venv", "venv", "__pycache__", ".git", "dist", "build", ".next"}


def _git(path: Path, *args: str, timeout: float = 20):
    from rose.tools.dev import _git as dev_git  # same safe flags as the git_* tools
    return dev_git(path, *args, timeout=timeout, check=False)


def root() -> Path:
    return Path(load_config().get("radar_root") or "~/0x/projects").expanduser()


def discover(base: Path | None = None) -> list[Path]:
    """Git repos directly under base, or one level deeper for folders that only group repos."""
    base = base or root()
    found: list[Path] = []

    def walk(d: Path, depth: int) -> None:
        try:
            children = sorted(p for p in d.iterdir() if p.is_dir() and not p.is_symlink()
                              and not p.name.startswith(".") and p.name not in SKIP_DIRS)
        except OSError:
            return
        for p in children:
            if (p / ".git").exists():
                found.append(p)
            elif depth < MAX_DEPTH:
                walk(p, depth + 1)

    if base.is_dir():
        walk(base, 1)
    return found


def _days(ts: float, now: float) -> int:
    return max(0, int((now - ts) // 86400))


def _default_branch(repo: Path, heads: set[str], current: str) -> str:
    p = _git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if p.returncode == 0 and "/" in p.stdout.strip():
        name = p.stdout.strip().split("/", 1)[1]
        if name in heads:
            return name
    for name in ("main", "master"):
        if name in heads:
            return name
    return current


def _uncommitted(repo: Path, lines: list[str], now: float) -> dict:
    changed = [ln for ln in lines if ln and not ln.startswith("##")]
    untracked = sum(1 for ln in changed if ln.startswith("??"))
    oldest = None
    for ln in changed[:MAX_MTIME_FILES]:
        name = ln[3:].split(" -> ")[-1].strip().strip('"')
        try:
            m = (repo / name).stat().st_mtime
        except OSError:
            continue  # deleted files have no mtime
        oldest = m if oldest is None else min(oldest, m)
    return {"changed": len(changed) - untracked, "untracked": untracked,
            "oldest_days": _days(oldest, now) if oldest else None}


def _local_run(repo: Path) -> dict | None:
    """Latest finished `project_run` of this repo (any task), if it failed."""
    try:
        from rose.tools.dev import _runs
        runs = [r for r in _runs() if Path(str(r.get("path", ""))).resolve() == repo.resolve() and r["exit"] is not None]
    except Exception:
        return None
    if not runs or runs[0]["exit"] == 0:
        return None
    r = runs[0]
    return {"task": r.get("task", "?"), "exit": r["exit"], "days": _days(r["mtime"], datetime.now().timestamp())}


def _ci(slug: str, branches: set[str]) -> dict:
    """Latest completed run per (workflow, branch) among the recent runs, for branches that still exist locally;
    the failing ones. A branch whose newest run passed is fine even if an older one failed."""
    from rose.tools.github import github_ci_runs
    latest: dict[tuple[str, str], dict] = {}
    for r in github_ci_runs(slug, "", 30):  # newest first
        key = (r.get("workflowName") or "?", r.get("headBranch") or "")
        if r.get("status") == "completed" and key[1] in branches:
            latest.setdefault(key, r)
    failing = [{"workflow": w, "branch": b, "conclusion": r.get("conclusion"), "url": r.get("url", ""),
                "when": (r.get("createdAt") or "")[:10]}
               for (w, b), r in latest.items() if r.get("conclusion") in CI_BAD]
    return {"runs_checked": len(latest), "failing": failing}


def scan_repo(repo: Path, stale_days: int = 30, ci: bool = True, now: float | None = None) -> dict:
    now = now or datetime.now().timestamp()
    out: dict = {"name": str(repo.relative_to(root())) if repo.is_relative_to(root()) else repo.name,
                 "path": str(repo)}
    st = _git(repo, "status", "--porcelain=v1", "-b")
    if st.returncode != 0:
        out["error"] = (st.stderr or st.stdout).strip()[:200] or "git status failed"
        return out
    lines = st.stdout.splitlines()
    head = lines[0][3:] if lines and lines[0].startswith("## ") else ""
    head = head.removeprefix("No commits yet on ").removeprefix("Initial commit on ")
    current = re.split(r"\.\.\.| ", head, maxsplit=1)[0]
    out["branch"] = current
    out["uncommitted"] = _uncommitted(repo, lines, now)

    refs = _git(repo, "for-each-ref", "refs/heads",
                "--format=%(refname:short)%00%(committerdate:unix)%00%(upstream:short)%00%(upstream:track)")
    branches = []
    for ln in refs.stdout.splitlines():
        parts = ln.split("\x00")
        if len(parts) == 4 and parts[1].isdigit():
            branches.append({"name": parts[0], "ts": int(parts[1]), "upstream": parts[2], "track": parts[3]})
    heads = {b["name"] for b in branches}
    default = _default_branch(repo, heads, current)
    out["default_branch"] = default
    merged = set(_git(repo, "branch", "--merged", default, "--format=%(refname:short)").stdout.split()) \
        if default in heads else set()
    out["last_commit_days"] = _days(max((b["ts"] for b in branches), default=now), now) if branches else None

    stale, unpushed = [], []
    remote = _git(repo, "remote").stdout.split()
    for b in branches:
        if m := _TRACK.search(b["track"]):
            unpushed.append({"branch": b["name"], "ahead": int(m.group(1))})
        elif remote and not b["upstream"] and b["name"] not in merged:
            n = _git(repo, "rev-list", "--count", f"{default}..{b['name']}").stdout.strip()
            if n.isdigit() and int(n):
                unpushed.append({"branch": b["name"], "ahead": int(n), "local_only": True})
        if b["name"] not in (current, default) and _days(b["ts"], now) >= stale_days:
            stale.append({"branch": b["name"], "days": _days(b["ts"], now), "merged": b["name"] in merged})
    out["stale_branches"] = sorted(stale, key=lambda s: -s["days"])
    out["unpushed"] = unpushed

    builds: dict = {}
    if run := _local_run(repo):
        builds["local"] = run
    url = _git(repo, "remote", "get-url", "origin").stdout.strip() if "origin" in remote else ""
    if ci and (m := _GITHUB.search(url)):
        out["github"] = m.group(1)
        try:
            builds["ci"] = _ci(m.group(1), heads)
        except ToolError as e:
            builds["ci_error"] = str(e)[:200]
    out["builds"] = builds
    return out


def _flags(r: dict) -> dict:
    u = r.get("uncommitted") or {}
    b = r.get("builds") or {}
    return {"failing": bool(b.get("local") or (b.get("ci") or {}).get("failing")),
            "uncommitted": bool(u.get("changed") or u.get("untracked")),
            "unpushed": bool(r.get("unpushed")), "stale": bool(r.get("stale_branches")),
            "quiet": (r.get("last_commit_days") or 0) >= QUIET_DAYS}


def collect(stale_days: int | None = None, ci: bool | None = None) -> dict:
    cfg = load_config()
    stale_days = int(stale_days if stale_days is not None else cfg.get("radar_stale_days", 30))
    ci = bool(cfg.get("radar_ci", True)) if ci is None else ci
    repos = discover()
    now = datetime.now().timestamp()

    def one(p: Path) -> dict:
        try:
            return scan_repo(p, stale_days, ci, now)
        except Exception as e:  # one broken repo never sinks the digest
            return {"name": p.name, "path": str(p), "error": f"{type(e).__name__}: {e}"[:200]}

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one, repos))
    for r in results:
        r["flags"] = _flags(r)
    return {"root": str(root()), "stale_days": stale_days, "ci": ci, "repos": results,
            "date": datetime.now().strftime("%Y-%m-%d")}


def summarize(data: dict) -> dict:
    repos = data["repos"]

    def count(k: str) -> int:
        return sum(1 for r in repos if r.get("flags", {}).get(k))

    attention = [r["name"] for r in repos if r.get("error") or any(
        v for k, v in r.get("flags", {}).items() if k != "quiet")]
    return {"scanned": len(repos), "attention": len(attention), "failing_builds": count("failing"),
            "uncommitted": count("uncommitted"), "unpushed": count("unpushed"), "stale": count("stale"),
            "quiet": count("quiet"), "errors": sum(1 for r in repos if r.get("error"))}


def _ago(days: int | None) -> str:
    if days is None:
        return "?"
    return "today" if days == 0 else "1 day ago" if days == 1 else f"{days} days ago"


def render(data: dict, s: dict | None = None) -> str:
    s = s or summarize(data)
    repos = data["repos"]
    lines = [f"# Project radar ({data['date']})", "",
             f"{s['scanned']} repos under `{data['root']}`; {s['attention']} need attention.", ""]

    def section(title: str, rows: list[str]) -> None:
        if rows:
            lines.extend([f"## {title}", "", *rows, ""])

    failing = []
    for r in repos:
        b = r.get("builds") or {}
        for f in (b.get("ci") or {}).get("failing", []):
            failing.append(f"- **{r['name']}**: CI `{f['workflow']}` {f['conclusion']} on "
                           f"`{f['branch']}` ({f['when']}) {f['url']}".rstrip())
        if loc := b.get("local"):
            failing.append(f"- **{r['name']}**: last local `{loc['task']}` run failed "
                           f"(exit {loc['exit']}, {_ago(loc['days'])})")
    section("Failing builds", failing)

    section("Uncommitted work", [
        f"- **{r['name']}** (`{r.get('branch')}`): {u['changed']} changed, {u['untracked']} untracked"
        + (f"; oldest change {_ago(u['oldest_days'])}" if u.get("oldest_days") is not None else "")
        for r in sorted(repos, key=lambda r: -((r.get("uncommitted") or {}).get("oldest_days") or 0))
        if r.get("flags", {}).get("uncommitted") and (u := r["uncommitted"])])

    section("Unpushed commits", [
        f"- **{r['name']}**: " + ", ".join(
            f"`{p['branch']}` " + (f"{p['ahead']} commits, no upstream" if p.get("local_only") else f"ahead {p['ahead']}")
            for p in r["unpushed"])
        for r in repos if r.get("unpushed")])

    section(f"Stale branches (no commit for {data['stale_days']}+ days)", [
        f"- **{r['name']}**: " + ", ".join(
            f"`{b['branch']}` {b['days']}d" + (" (merged, safe to delete)" if b["merged"] else "")
            for b in r["stale_branches"][:8])
        + (f", +{len(r['stale_branches']) - 8} more" if len(r["stale_branches"]) > 8 else "")
        for r in repos if r.get("stale_branches")])

    section(f"Quiet repos (no commit for {QUIET_DAYS}+ days)", [
        f"- {r['name']}: last commit {_ago(r['last_commit_days'])}"
        for r in sorted(repos, key=lambda r: -(r.get("last_commit_days") or 0)) if r.get("flags", {}).get("quiet")])

    notes = [f"- **{r['name']}**: {r['error']}" for r in repos if r.get("error")]
    notes += [f"- **{r['name']}**: CI not checked ({r['builds']['ci_error']})"
              for r in repos if (r.get("builds") or {}).get("ci_error")]
    section("Could not check", notes)

    clear = [r["name"] for r in repos if not r.get("error") and not any(r.get("flags", {}).values())]
    if clear:
        lines.extend(["## All clear", "", ", ".join(clear), ""])
    if not repos:
        lines.append("No git repos found.")
    return "\n".join(lines).rstrip() + "\n"


def report(stale_days: int | None = None, ci: bool | None = None, save: bool = False) -> dict:
    data = collect(stale_days, ci)
    s = summarize(data)
    md = render(data, s)
    out = {**s, "markdown": md}
    if save:
        REPORTS.mkdir(parents=True, exist_ok=True)
        path = REPORTS / f"radar-{data['date']}.md"
        path.write_text(md)
        out["saved"] = str(path)
    return out


def project_radar(stale_days: int = 30, check_ci: bool = True) -> dict:
    """Health digest of every git repo under ~/0x/projects: failing builds (GitHub Actions + last project_run),
    uncommitted work, unpushed commits, stale branches (stale_days 7-365). Read-only; counts + markdown."""
    return report(max(7, min(int(stale_days), 365)), bool(check_ci))


def weekly_due(state: dict, now: datetime | None = None) -> bool:
    """True once per week at radar_day / radar_time (records it in state)."""
    cfg = load_config()
    day = str(cfg.get("radar_day", "mon") or "").lower()[:3]
    days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    now = now or datetime.now()
    if day not in days or now.weekday() != days.index(day):
        return False
    try:
        h, m = map(int, str(cfg.get("radar_time", "09:30")).split(":"))
    except ValueError:
        h, m = 9, 30
    if (now.hour, now.minute) < (h, m) or state.get("radar_last") == now.strftime("%Y-%m-%d"):
        return False
    state["radar_last"] = now.strftime("%Y-%m-%d")
    return True


def send_weekly() -> dict:
    from rose.push import push
    r = report(save=True)
    parts = [f"{r[k]} {label}" for k, label in (("failing_builds", "failing builds"), ("uncommitted", "with uncommitted work"),
                                                 ("unpushed", "with unpushed commits"), ("stale", "with stale branches"))
             if r[k]]
    push("🛰️ ROSE project radar",
         f"{r['scanned']} repos: " + ("; ".join(parts) or "all clear") + f". Full digest: {r.get('saved', '')}",
         tags="satellite")
    return r

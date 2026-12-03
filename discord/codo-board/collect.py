"""Report on the discord repo's worktrees and agent sessions on this workspace.

codo-board pipes this script to python3 over ssh, with one argument: base64
JSON parameters, {"repos": [paths], "claude": [ids], "codex": [ids]}, where
the ids are agent session ids from Zed's threads. It prints one line, MARKER
followed by a JSON report.

This runs on the workspace's system python (3.10), so it uses only the stdlib,
and it only reads: no fetching, no changes to any worktree, and no locks.
"""

import base64
import concurrent.futures
import glob
import json
import os
import re
import subprocess
import sys
import time

MARKER = "CODO_BOARD:"
MAIN = "origin/main"
# How many changed files and branch commits to report per worktree.
MAX_CHANGES = 50
MAX_COMMITS = 15
GIT_TIMEOUT = 60

# Claude Code writes the checkout's branch and cwd on every transcript entry.
# A nested (escaped) JSON string can't match, since it has \" not ".
CLAUDE_BRANCH = re.compile(r'"gitBranch":"([^"]*)"')
CLAUDE_CWD = re.compile(r'"cwd":"([^"]*)"')
# Read this much of a transcript's end, then more if no entry had a branch.
TAIL_SIZES = (256 * 1024, 4 * 1024 * 1024)


# Files in a worktree's git dir that mean an operation is part way through,
# and what to call it. The first that exists wins.
OPERATIONS = (
    ("rebase-merge", "rebasing"),
    ("rebase-apply", "rebasing"),
    ("MERGE_HEAD", "merging"),
    ("CHERRY_PICK_HEAD", "cherry-picking"),
    ("REVERT_HEAD", "reverting"),
    ("BISECT_LOG", "bisecting"),
)


class GitError(Exception):
    pass


def git(cwd, *args):
    # No optional locks: status would otherwise take index.lock to save what
    # it refreshed, and make git fail for an agent working in the worktree.
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} timed out")
    if proc.returncode:
        lines = proc.stderr.strip().splitlines()
        raise GitError(lines[-1] if lines else f"git {args[0]} failed")
    return proc.stdout


def find_repo(repos):
    for repo in repos:
        if os.path.exists(os.path.join(repo, ".git")):
            return repo
    return None


def list_worktrees(repo):
    """`git worktree list`, main worktree first."""
    trees = []
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            trees.append({"path": value, "branch": None, "detached": False})
        elif not trees or not key:
            continue
        elif key == "HEAD":
            trees[-1]["head"] = value
        elif key == "branch":
            trees[-1]["branch"] = value.removeprefix("refs/heads/")
        elif key in ("detached", "locked", "prunable", "bare"):
            trees[-1][key] = True
    for i, tree in enumerate(trees):
        tree["is_main"] = i == 0
    return trees


def parse_status(text):
    """`git status --porcelain=v2 --branch` as counts and a sample of paths."""
    status = {"staged": 0, "unstaged": 0, "untracked": 0, "conflicts": 0}
    changes = []
    for line in text.splitlines():
        if line.startswith("# branch.upstream "):
            status["upstream"] = line.split(" ", 2)[2]
        elif line.startswith("# branch.ab "):
            ahead, behind = line.split(" ")[2:4]
            status["ahead"], status["behind"] = int(ahead), -int(behind)
        elif line[:2] in ("1 ", "2 "):
            xy = line[2:4]
            status["staged"] += xy[0] != "."
            status["unstaged"] += xy[1] != "."
            # Renames (2) end "<path>\t<original path>".
            fields = line.split(" ", 9 if line[0] == "2" else 8)
            changes.append((xy.replace(".", " "), fields[-1].split("\t")[0]))
        elif line.startswith("u "):
            status["conflicts"] += 1
            changes.append(("UU", line.split(" ", 10)[-1]))
        elif line.startswith("? "):
            status["untracked"] += 1
            changes.append(("??", line[2:]))
    status["changes"] = changes[:MAX_CHANGES]
    return status


def read_file(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def operation(gitdir):
    """The operation in progress in a worktree, if any: {"kind", ...}.

    For a rebase, also the branch being rebased and how far along it is.
    """
    for name, kind in OPERATIONS:
        state = os.path.join(gitdir, name)
        if not os.path.exists(state):
            continue
        found = {"kind": kind}
        if name == "rebase-apply" and os.path.exists(os.path.join(state, "applying")):
            found["kind"] = "applying patches"  # git am, not a rebase.
        if name.startswith("rebase-"):
            step_file, total_file = (
                ("msgnum", "end") if name == "rebase-merge" else ("next", "last")
            )
            step = read_file(os.path.join(state, step_file))
            total = read_file(os.path.join(state, total_file))
            if step and total and step.isdigit() and total.isdigit():
                found["step"], found["total"] = int(step), int(total)
            head = read_file(os.path.join(state, "head-name")) or ""
            if head.startswith("refs/heads/"):
                found["branch"] = head.removeprefix("refs/heads/")
        return found
    return None


def describe(tree):
    """Fill in a worktree's status, last commit, and how it compares to main."""
    path = tree["path"]
    if tree.get("prunable") or not os.path.isdir(path):
        tree["error"] = "worktree directory is missing"
        return tree
    errors = []
    try:
        gitdir = git(path, "rev-parse", "--absolute-git-dir").strip()
    except GitError as e:
        gitdir = None
        errors.append(f"rev-parse: {e}")
    lock = os.path.join(gitdir, "index.lock") if gitdir else None
    # Another git process (a checkout, a rebase's next step) is rewriting the
    # index, so status would count every file it's part way through.
    busy = bool(lock and os.path.exists(lock))
    if gitdir and (op := operation(gitdir)):
        tree["operation"] = op
        # A rebase detaches HEAD; report the branch it's rebasing.
        if op.get("branch") and not tree.get("branch"):
            tree["branch"] = op["branch"]
    try:
        tree.update(parse_status(git(path, "status", "--porcelain=v2", "--branch")))
    except GitError as e:
        errors.append(f"status: {e}")
    if busy or (lock and os.path.exists(lock)):
        tree["busy"] = True
    try:
        sha, subject, when, author = git(
            path, "log", "-1", "--format=%H%x00%s%x00%ct%x00%an"
        ).split("\0")
        tree["commit"] = {
            "sha": sha,
            "subject": subject,
            "time": int(when),
            "author": author.strip(),
        }
    except (GitError, ValueError) as e:
        errors.append(f"log: {e}")
    try:
        behind, ahead = git(
            path, "rev-list", "--left-right", "--count", f"{MAIN}...HEAD"
        ).split()
        tree["main_ahead"], tree["main_behind"] = int(ahead), int(behind)
        log = git(
            path,
            "log",
            f"--max-count={MAX_COMMITS}",
            "--format=%H%x00%s%x00%ct",
            f"{MAIN}..HEAD",
        )
        tree["commits"] = [
            {"sha": sha, "subject": subject, "time": int(when)}
            for sha, subject, when in (
                line.split("\0") for line in log.splitlines() if line
            )
        ]
    except (GitError, ValueError) as e:
        errors.append(f"vs {MAIN}: {e}")
    if errors:
        tree["error"] = "; ".join(errors)
    return tree


def read_tail(path, size):
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - size))
        return f.read().decode(errors="replace")


def claude_session(session_id):
    paths = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session_id}.jsonl"))
    if not paths:
        return None
    path = max(paths, key=os.path.getmtime)
    info = {"agent": "claude", "path": path, "modified": os.path.getmtime(path)}
    size = os.path.getsize(path)
    for chunk in TAIL_SIZES:
        tail = read_tail(path, chunk)
        if branches := CLAUDE_BRANCH.findall(tail):
            info["branch"] = branches[-1]
            if cwds := CLAUDE_CWD.findall(tail):
                info["cwd"] = cwds[-1]
            break
        if chunk >= size:
            break
    return info


def codex_sessions(session_ids):
    """Codex keeps rollouts at sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl."""
    wanted = set(session_ids)
    found = {}
    if not wanted:
        return found
    root = os.path.expanduser("~/.codex/sessions")
    for dirpath, _, filenames in os.walk(root):
        for filename in filenames:
            if not filename.endswith(".jsonl"):
                continue
            session_id = filename[: -len(".jsonl")][-36:]
            if session_id not in wanted:
                continue
            path = os.path.join(dirpath, filename)
            info = {"agent": "codex", "path": path, "modified": os.path.getmtime(path)}
            try:
                with open(path) as f:
                    meta = json.loads(f.readline()).get("payload") or {}
                info["cwd"] = meta.get("cwd")
                info["branch"] = (meta.get("git") or {}).get("branch")
            except (OSError, ValueError):
                pass
            found[session_id] = info
    return found


# clyde's dev tunnel: its process (once the launcher has set up), and the
# services `clyde tunnels expose` saved, which clyde writes with
# yaml.safe_dump: "  NAME: PORT", or "  NAME:" with "    port: PORT" below.
TUNNEL_COMMAND = "-m discord_clyde tunnels run"
TUNNEL_CONFIG = "~/.config/clyde/tunnels.yaml"


def run(*args):
    """A command's output, or None if it failed or isn't installed."""
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def tunnel_services():
    services, section, name = [], False, None
    try:
        with open(os.path.expanduser(TUNNEL_CONFIG)) as f:
            lines = f.read().splitlines()
    except OSError:
        return services
    for line in lines:
        if line.startswith("services:"):
            section = True
        elif line[:1] not in ("", " "):
            section = False
        elif section and line.startswith("  ") and line[2:3] != " ":
            name, _, value = line.strip().partition(":")
            if value.strip().isdigit():
                services.append([name, int(value)])
        elif section and name and line.startswith("    port:"):
            if (value := line.partition(":")[2].strip()).isdigit():
                services.append([name, int(value)])
    return services


def tunnel():
    """clyde's dev tunnel: whether it's up (and for how long), what's exposed,
    and which TCP ports something is listening on."""
    info = {
        "domain": os.environ.get("CLOUDFLARE_TUNNEL_DOMAIN") or None,
        "uptime": None,
        "services": tunnel_services(),
        "listening": [],
    }
    pids = (run("pgrep", "-f", "--", TUNNEL_COMMAND) or "").split()
    if pids and (up := (run("ps", "-o", "etimes=", "-p", pids[0]) or "").strip()):
        if up.isdigit():
            info["uptime"] = int(up)
    ports = set()
    for line in (run("ss", "-Hltn") or "").splitlines():
        fields = line.split()
        if len(fields) >= 4 and (port := fields[3].rpartition(":")[2]).isdigit():
            ports.add(int(port))
    info["listening"] = sorted(ports)
    return info


def main():
    params = json.loads(base64.b64decode(sys.argv[1]))
    report = {"time": time.time(), "worktrees": [], "sessions": {}}
    report["tunnel"] = tunnel()
    repo = find_repo(params.get("repos") or [])
    if repo is None:
        report["error"] = f"no repo at {', '.join(params.get('repos') or [])}"
    else:
        report["repo"] = repo
        try:
            report["origin"] = git(repo, "remote", "get-url", "origin").strip()
        except GitError:
            pass
        try:
            trees = list_worktrees(repo)
        except GitError as e:
            report["error"] = f"git worktree list: {e}"
            trees = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            report["worktrees"] = list(pool.map(describe, trees))
    for session_id in params.get("claude") or []:
        if info := claude_session(session_id):
            report["sessions"][session_id] = info
    report["sessions"].update(codex_sessions(params.get("codex") or []))
    print(MARKER + json.dumps(report))


if __name__ == "__main__":
    main()

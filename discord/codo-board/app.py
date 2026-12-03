#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["flask"]
# ///
"""A local web page of my work on Coder workspaces.

There's a page for each worktree of the discord repo on each workspace, with
its branch, pull request, and the Claude and Codex threads Zed has in it.

What it learns from workspaces and GitHub is cached in SQLite. Viewing a page
refreshes the cache in the background once it's a minute old; nothing polls
on a timer, since ssh sessions count as activity and would keep idle
workspaces from auto-stopping. Stopped workspaces are never started: they show
what they had when last seen.
"""

import argparse
import base64
import concurrent.futures
import contextlib
import dataclasses as dc
import fnmatch
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import flask.cli
from flask import Flask, abort, redirect, render_template, request, url_for

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE.parent / "codo.toml"
COLLECTOR = HERE / "collect.py"
MARKER = "CODO_BOARD:"  # collect.py's report line starts with this.

STATE_DIR = (
    Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "codo"
)
CACHE_PATH = STATE_DIR / "board.sqlite"
ZED_DB = Path.home() / "Library/Application Support/Zed/db/0-stable/db.sqlite"
CODER_URL_FILE = Path.home() / "Library/Application Support/coderv2/url"

DEFAULT_REPO = "/home/discord/dev/discord/discord"
DEFAULT_PORT = 7788
# What serves the tunnel's main address (discord-web; see `clyde tunnels run`).
TUNNEL_MAIN_PORT = 3333
# A page view refreshes the cache once it's this old.
STALE_SECONDS = 60
# How long pull request details last, by state (None: there was no PR).
PULL_TTL = {"OPEN": 300, None: 300, "MERGED": 3600, "CLOSED": 3600}
# PRs in the merge queue change faster, so they're re-checked this often.
QUEUED_TTL = 60
# Branches per GraphQL query; each is an aliased pullRequests lookup.
PULL_BATCH = 40
SSH_TIMEOUT = 120
# Threads idle longer than this fold away under "older threads".
RECENT_SECONDS = 14 * 24 * 3600
# Branches that never have a PR of their own. Claude records a detached
# HEAD as "HEAD".
TRUNKS = {"main", "master", "HEAD"}

BUSY_BUILDS = {"pending", "starting", "stopping", "canceling", "deleting"}
KIND_ORDER = {"ok": 0, "busy": 1, "warning": 2, "failed": 3, "stopped": 4}
AGENTS = {"claude-acp": ("Claude", "claude"), "codex-acp": ("Codex", "codex")}

GITHUB_REMOTE = re.compile(
    r"github\.com[:/](?P<owner>[^/]+)/(?P<name>[^/]+?)(?:\.git)?/?$"
)

PULL_FIELDS = """
number title url state isDraft reviewDecision createdAt updatedAt mergedAt
baseRefName headRefOid additions deletions changedFiles
author { login }
commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
"""

# Discord's merge queue is a bot that comments on PRs, not GitHub's own merge
# queue. Its wording varies for fun ("meowged", "mewged", uwu), so this reads
# only what's stable: its login, the summary marker on outcomes, and one line
# per required check, "<:emoji:> [Name](build URL)", which it edits as builds
# finish.
QUEUE_BOT = "phibi-merge-queue"  # GraphQL logins drop the [bot] suffix.
QUEUE_MARKER = "<!-- phibi merge queue comment -->"
QUEUE_SUMMARY = re.compile(
    r"<!--MergeQueueSummary\s*(?P<text>.*?)\s*MergeQueueSummary-->", re.S
)
QUEUE_CHECK = re.compile(
    r"^:(?P<emoji>[a-z_]+): \[(?P<name>[^\]]+)\]\((?P<url>https?://[^)\s]+)\)", re.M
)
QUEUE_LINK = re.compile(r"\[[^\]]*\]\((?P<url>https?://[^)\s]+)\)")
CHECK_STATES = {"white_check_mark": "passed", "x": "failed", "yellow_circle": "running"}
# Short labels for outcomes, by a pattern in the summary; the rest show as
# "left queue" with the bot's text as a tooltip. Loose, since uwu mode turns
# l and r into w ("successfuwwy mewged").
QUEUE_OUTCOMES = (
    (re.compile(r"succe", re.I), "merged", "ok"),
    (re.compile(r"tests? fai[lw]ed", re.I), "tests failed", "bad"),
    (re.compile(r"HEAD commit changed", re.I), "branch changed", "bad"),
    (re.compile(r"cance[lw]{1,2}ed", re.I), "canceled", "bad"),
    (re.compile(r"[rw]eview", re.I), "needs reviews", "bad"),
    (re.compile(r"conf[lw]ict", re.I), "conflicts", "bad"),
    (re.compile(r"on[lw]y support|other than `main`", re.I), "not against main", "bad"),
    (re.compile(r"d[rw]aft", re.I), "draft", "bad"),
)
# The bot's emoji lag behind its builds (a failed job shows as failed while
# the rest still run, or while it's retried), so for PRs in the queue the
# builds' own states come from Buildkite, via the bk CLI.
BUILDKITE_BUILD = re.compile(
    r"^https://buildkite\.com/(?P<org>[^/]+)/(?P<pipeline>[^/]+)/builds/(?P<number>\d+)"
)
# Buildkite build states: what to call each, and whether it's still going.
BUILD_STATES = {
    "passed": "passed",
    "failed": "failed",
    "failing": "failing",  # A job failed, but others (or a retry) still run.
    "running": "running",
    "scheduled": "running",
    "creating": "running",
    "blocked": "blocked",
    "canceling": "canceled",
    "canceled": "canceled",
    "skipped": "skipped",
    "not_run": "skipped",
}
# Comments to read per PR to find the latest attempt.
QUEUE_COMMENTS = 50

log = logging.getLogger("codo-board")
# What werkzeug's reloader says, which dev mode shows.
RELOADER_WORDS = ("Detected change", "Restarting")


class CommandError(Exception):
    pass


@dc.dataclass
class Config:
    excludes: list[str]
    repos: list[str]
    port: int
    # How ssh reaches a workspace; `coder config-ssh` sets up coder.<name>.
    ssh_host: str

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Config":
        data = tomllib.loads(path.read_text()) if path.exists() else {}
        board = data.get("board", {})
        return cls(
            excludes=list(data.get("exclude", [])),
            repos=list(data.get("repos", [DEFAULT_REPO])),
            port=int(board.get("port", DEFAULT_PORT)),
            ssh_host=board.get("ssh_host", "coder.{name}"),
        )

    def host(self, workspace: str) -> str:
        return self.ssh_host.format(name=workspace)

    def excluded(self, workspace: str) -> bool:
        return any(fnmatch.fnmatchcase(workspace, p) for p in self.excludes)


# --- The cache ---------------------------------------------------------------

SCHEMA = """
PRAGMA journal_mode = WAL;
-- Each workspace's entry from `coder list`, as of the last refresh.
CREATE TABLE IF NOT EXISTS workspaces (
    name TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    seen_at REAL NOT NULL
);
-- collect.py's last good report from each workspace, and why the latest
-- attempt failed, if it did.
CREATE TABLE IF NOT EXISTS reports (
    workspace TEXT PRIMARY KEY,
    data TEXT,
    collected_at REAL,
    error TEXT,
    attempted_at REAL NOT NULL
);
-- The pull request for each branch; data is NULL if there wasn't one.
CREATE TABLE IF NOT EXISTS pulls (
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    data TEXT,
    fetched_at REAL NOT NULL,
    PRIMARY KEY (repo, branch)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class Cache:
    def __init__(self, path: Path = CACHE_PATH) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = path
        with self.connect() as db:
            db.executescript(SCHEMA)

    @contextlib.contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:  # Commits, or rolls back on an exception.
                yield db
        finally:
            db.close()

    def save_workspaces(self, workspaces: list[dict]) -> None:
        now = time.time()
        with self.connect() as db:
            db.execute("DELETE FROM workspaces")
            db.executemany(
                "INSERT INTO workspaces VALUES (?, ?, ?)",
                [(w["name"], json.dumps(w), now) for w in workspaces],
            )

    def workspaces(self) -> dict[str, dict]:
        with self.connect() as db:
            rows = db.execute("SELECT name, data FROM workspaces").fetchall()
        return {name: json.loads(data) for name, data in rows}

    def save_report(self, workspace: str, report: dict) -> None:
        now = time.time()
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO reports VALUES (?, ?, ?, NULL, ?)",
                (workspace, json.dumps(report), now, now),
            )

    def save_report_error(self, workspace: str, error: str) -> None:
        """Note a failed collection, keeping the last good report."""
        with self.connect() as db:
            db.execute(
                "INSERT INTO reports (workspace, error, attempted_at)"
                " VALUES (?, ?, ?) ON CONFLICT (workspace) DO UPDATE"
                " SET error = excluded.error, attempted_at = excluded.attempted_at",
                (workspace, error, time.time()),
            )

    def reports(self) -> dict[str, tuple[dict | None, float | None, str | None]]:
        """Each workspace's (report, collected_at, error)."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT workspace, data, collected_at, error FROM reports"
            ).fetchall()
        return {
            name: (json.loads(data) if data else None, collected, error)
            for name, data, collected, error in rows
        }

    def save_pulls(self, repo: str, pulls: dict[str, dict | None]) -> None:
        now = time.time()
        with self.connect() as db:
            db.executemany(
                "INSERT OR REPLACE INTO pulls VALUES (?, ?, ?, ?)",
                [
                    (repo, branch, json.dumps(pull) if pull else None, now)
                    for branch, pull in pulls.items()
                ],
            )

    def pulls(self, repo: str) -> dict[str, tuple[dict | None, float]]:
        """Each branch's (pull request or None, fetched_at)."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT branch, data, fetched_at FROM pulls WHERE repo = ?", (repo,)
            ).fetchall()
        return {b: (json.loads(d) if d else None, at) for b, d, at in rows}

    def set_meta(self, key: str, value: Any) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value))
            )

    def meta(self, key: str) -> Any:
        with self.connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None


# --- Zed's agent threads -----------------------------------------------------


@dc.dataclass
class Thread:
    """An agent thread in Zed's sidebar."""

    session_id: str
    agent: str  # Zed's agent id, e.g. claude-acp.
    title: str
    updated: datetime
    created: datetime | None
    folders: list[str]
    workspace: str | None  # The Coder workspace it runs on, if any.
    archived: bool
    # Showing in the agent panel of a window open in Zed.
    active: bool = False
    # From the agent's transcript on the workspace: the branch its last turn
    # ran on, and when it last wrote to the transcript.
    branch: str | None = None
    touched: float | None = None
    # The PR for `branch`, if that's not the worktree's own branch.
    pull: dict | None = None

    @property
    def agent_name(self) -> str:
        return AGENTS.get(self.agent, (self.agent, ""))[0]

    @property
    def agent_class(self) -> str:
        return AGENTS.get(self.agent, ("", "other"))[1]

    @property
    def activity(self) -> float:
        return max(self.updated.timestamp(), self.touched or 0)


@dc.dataclass
class Zed:
    threads: list[Thread] = dc.field(default_factory=list)
    # (Coder workspace, folder) for each folder open in a Zed window.
    open_folders: set[tuple[str, str]] = dc.field(default_factory=set)
    error: str | None = None


def coder_workspace(host: str | None) -> str | None:
    """The Coder workspace an ssh host names: coder.<name>[.<agent>] or <name>.coder."""
    if not host:
        return None
    if host.startswith("coder."):
        return host.removeprefix("coder.").split(".")[0] or None
    if host.endswith(".coder"):
        return host.removesuffix(".coder").split(".")[0] or None
    return None


def ssh_host(connection: str | None) -> str | None:
    """The host in a thread's remote_connection, e.g.
    {"Ssh": {"host": {"Hostname": "coder.wumpus"}, ...}}."""
    try:
        host = (json.loads(connection or "null") or {}).get("Ssh", {}).get("host")
    except (ValueError, AttributeError):
        return None
    if isinstance(host, dict):
        host = host.get("Hostname") or next(iter(host.values()), None)
    return host if isinstance(host, str) else None


def parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def read_zed(path: Path = ZED_DB) -> Zed:
    """Zed's agent threads, and what its open windows show.

    Read-only, so it never gets in the way of a running Zed. A window is open
    if its workspace belongs to Zed's current session.
    """
    uri = f"file:{urllib.parse.quote(str(path))}?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error as e:
        return Zed(error=f"Couldn't open Zed's database: {e}")
    try:
        row = db.execute("SELECT value FROM kv_store WHERE key = 'session_id'")
        session = (row.fetchone() or [None])[0]
        windows = db.execute(
            "SELECT w.workspace_id, w.paths, r.host FROM workspaces w"
            " LEFT JOIN remote_connections r ON r.id = w.remote_connection_id"
            " WHERE w.session_id = ?",
            (session,),
        ).fetchall()
        panels = dict(
            db.execute(
                "SELECT key, value FROM scoped_kv_store WHERE namespace = 'agent_panel'"
            ).fetchall()
        )
        rows = db.execute(
            "SELECT session_id, agent_id, COALESCE(NULLIF(title_override, ''), title),"
            " updated_at, created_at, folder_paths, archived, remote_connection"
            " FROM sidebar_threads WHERE session_id IS NOT NULL"
        ).fetchall()
    except sqlite3.Error as e:
        return Zed(error=f"Couldn't read Zed's threads: {e}")
    finally:
        db.close()

    zed = Zed()
    active = set()
    for workspace_id, paths, host in windows:
        name = coder_workspace(host)
        for folder in (paths or "").splitlines():
            if name and folder:
                zed.open_folders.add((name, folder))
        try:
            panel = json.loads(panels.get(str(workspace_id)) or "{}")
            active.add((panel.get("last_active_thread") or {}).get("session_id"))
        except ValueError:
            pass
    for session_id, agent, title, updated, created, folders, archived, remote in rows:
        zed.threads.append(
            Thread(
                session_id=session_id,
                agent=agent or "",
                title=title or "Untitled",
                updated=datetime.fromisoformat(updated),
                created=parse_time(created),
                folders=[f for f in (folders or "").splitlines() if f],
                workspace=coder_workspace(ssh_host(remote)),
                archived=bool(archived),
                active=session_id in active,
            )
        )
    return zed


# --- Coder and the workspaces ------------------------------------------------


def run(cmd: list[str], **kwargs: Any) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    except FileNotFoundError:
        raise CommandError(f"{cmd[0]} isn't on PATH")
    except subprocess.TimeoutExpired:
        raise CommandError(f"{cmd[0]} timed out")
    if proc.returncode:
        raise CommandError(last_line(proc) or f"{cmd[0]} exited {proc.returncode}")
    return proc.stdout


def last_line(proc: subprocess.CompletedProcess) -> str:
    for stream in (proc.stderr, proc.stdout):
        if lines := (stream or "").strip().splitlines():
            return lines[-1].strip()
    return ""


def agents(workspace: dict) -> list[dict]:
    resources = workspace["latest_build"].get("resources") or []
    return [a for r in resources for a in r.get("agents") or []]


def summarize(workspace: dict) -> tuple[str, str]:
    """(kind, label) for a `coder list` entry, as `codo status` shows it."""
    status = workspace["latest_build"]["status"]
    if status in BUSY_BUILDS:
        return "busy", status
    if status == "stopped":
        return "stopped", status
    if status != "running":
        return "failed", status
    for agent in agents(workspace):
        if agent["status"] == "connecting":
            return "busy", "waiting for agent"
        if agent["status"] != "connected":
            return "warning", f"agent {agent['status']}"
        if agent["lifecycle_state"] in ("created", "starting"):
            return "busy", "running startup scripts"
    return "ok", status


def is_active(workspace: dict) -> bool:
    """Running with its agents connected, so ssh works right away."""
    statuses = [agent["status"] for agent in agents(workspace)]
    running = workspace["latest_build"]["status"] == "running"
    return running and bool(statuses) and all(s == "connected" for s in statuses)


def collect(config: Config, workspace: str, sessions: dict[str, list[str]]) -> dict:
    """Run collect.py on a workspace; `sessions` has session ids by agent."""
    params = {"repos": config.repos, **sessions}
    arg = base64.b64encode(json.dumps(params).encode()).decode()
    output = run(
        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30"]
        + [config.host(workspace), "python3", "-", arg],
        input=COLLECTOR.read_text(),
        timeout=SSH_TIMEOUT,
        # Belt and braces: we only connect to running workspaces, but the
        # coder.* ProxyCommand would otherwise start a stopped one.
        env={**os.environ, "CODER_SSH_DISABLE_AUTOSTART": "true"},
    )
    for line in output.splitlines():
        if line.startswith(MARKER):
            return json.loads(line.removeprefix(MARKER))
    raise CommandError("collect.py printed no report")


# --- GitHub ------------------------------------------------------------------


def github_repo(origin: str | None) -> str | None:
    """owner/name, for a GitHub remote URL."""
    match = GITHUB_REMOTE.search(origin or "")
    return f"{match['owner']}/{match['name']}" if match else None


def pulls_query(count: int) -> str:
    variables = "".join(f", $b{i}: String!" for i in range(count))
    lookups = "".join(
        f" b{i}: pullRequests(headRefName: $b{i}, first: 5,"
        " orderBy: {field: CREATED_AT, direction: DESC}) { nodes { ...pull } }"
        for i in range(count)
    )
    return (
        f"query($owner: String!, $name: String!{variables}) {{"
        f" repository(owner: $owner, name: $name) {{{lookups} }} }}"
        f" fragment pull on PullRequest {{ {PULL_FIELDS} }}"
    )


def flatten_pull(node: dict) -> dict:
    commits = (node.pop("commits", None) or {}).get("nodes") or [{}]
    rollup = (commits[0].get("commit") or {}).get("statusCheckRollup") or {}
    node["checks"] = rollup.get("state")
    node["author"] = (node.get("author") or {}).get("login")
    return node


def queue_status(comments: list[dict]) -> dict | None:
    """The merge queue bot's view of a PR, from its comments (oldest first).

    The latest attempt is its last comment listing checks (one per `/merge`);
    the attempt is over once it posts anything after that, like a summary of
    why it merged or left the queue. A PR it turned away outright has no
    attempt, just that message. Returns {"state": "queued" or "left",
    "checks": [...], ...}, or None if the PR was never queued.
    """
    ours = [
        c
        for c in comments
        if (c.get("author") or {}).get("login", "").startswith(QUEUE_BOT)
        and QUEUE_MARKER in c.get("body", "")
        and "Break Glass Instructions" not in c["body"]
    ]
    attempts = [i for i, c in enumerate(ours) if QUEUE_CHECK.search(c["body"])]
    if attempts:
        attempt = ours[attempts[-1]]
        after = ours[attempts[-1] + 1 :]
    elif ours:
        # Turned away before it was queued (a draft, or not against main).
        attempt, after = None, ours[-1:]
    else:
        return None
    status: dict[str, Any] = {
        "state": "queued",
        "since": attempt["createdAt"] if attempt else None,
        "checks": [
            {
                "name": m["name"],
                "url": m["url"],
                "state": CHECK_STATES.get(m["emoji"], "pending"),
            }
            for m in QUEUE_CHECK.finditer(attempt["body"] if attempt else "")
        ],
    }
    if after:
        end = after[0]
        if summary := QUEUE_SUMMARY.search(end["body"]):
            text = summary["text"]
            # "Tests failed. ... - [View tests](<build URL>)": keep the link.
            if link := QUEUE_LINK.search(text):
                status["url"] = link["url"]
                text = QUEUE_LINK.sub("", text).rstrip(" -")
        else:  # e.g. "Sorry, this PR is still a draft", with no marker.
            body = end["body"].replace(QUEUE_MARKER, "")
            text = re.sub(r"<[^>]+>", "", body).strip().splitlines()[0]
        label, style = next(
            (
                (lbl, sty)
                for pattern, lbl, sty in QUEUE_OUTCOMES
                if pattern.search(text)
            ),
            ("left queue", "bad"),
        )
        status.update(
            state="left", label=label, style=style, text=text, at=end["createdAt"]
        )
    return status


def fetch_build(url: str) -> dict | None:
    """A Buildkite build's state and job counts, or None if bk can't say."""
    if not (match := BUILDKITE_BUILD.match(url)):
        return None
    # bk prefixes paths with the organization it's signed in to, so a build
    # from another organization fails to load (and keeps the bot's state).
    path = f"/pipelines/{match['pipeline']}/builds/{match['number']}"
    try:
        build = json.loads(run(["bk", "api", path], timeout=30))
        if (build.get("web_url") or "").rstrip("/") != url.rstrip("/"):
            raise ValueError(f"bk returned {build.get('web_url')}")
    except (CommandError, ValueError) as e:
        log.info("couldn't read %s from Buildkite: %s", url, e)
        return None
    counts = (build.get("job_state_counts") or {}).get("states") or {}
    return {
        "state": BUILD_STATES.get(build.get("state"), "pending"),
        "finished": bool(build.get("finished_at")),
        "failed_jobs": counts.get("failed", 0) + counts.get("broken", 0),
        "running_jobs": counts.get("running", 0) + counts.get("scheduled", 0),
    }


def update_from_buildkite(queues: list[dict]) -> None:
    """Replace queued checks' states (from the bot's emoji) with Buildkite's."""
    checks = [c for q in queues if q["state"] == "queued" for c in q["checks"]]
    if not checks:
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(checks)) as pool:
        builds = list(pool.map(lambda c: fetch_build(c["url"]), checks))
    for check, build in zip(checks, builds):
        if build:
            check["bot_state"] = check["state"]
            check.update(build)


def fetch_queue(repo: str, numbers: list[int]) -> dict[int, dict | None]:
    """The merge queue status of each PR, read from the bot's comments."""
    owner, name = repo.split("/", 1)
    found: dict[int, dict | None] = {}
    for start in range(0, len(numbers), PULL_BATCH):
        batch = numbers[start : start + PULL_BATCH]
        variables = "".join(f", $n{i}: Int!" for i in range(len(batch)))
        lookups = "".join(
            f" p{i}: pullRequest(number: $n{i}) {{ comments(last: {QUEUE_COMMENTS})"
            " { nodes { author { login } body createdAt } } }"
            for i in range(len(batch))
        )
        query = (
            f"query($owner: String!, $name: String!{variables}) {{"
            f" repository(owner: $owner, name: $name) {{{lookups} }} }}"
        )
        args = ["-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"]
        for i, number in enumerate(batch):
            args += ["-F", f"n{i}={number}"]
        data = json.loads(run(["gh", "api", "graphql", *args], timeout=60))
        results = data["data"]["repository"]
        for i, number in enumerate(batch):
            nodes = ((results.get(f"p{i}") or {}).get("comments") or {}).get("nodes")
            found[number] = queue_status(nodes or [])
    update_from_buildkite([q for q in found.values() if q])
    return found


def fetch_pulls(repo: str, branches: list[str]) -> dict[str, dict | None]:
    """Each branch's pull request (an open one if any, else the newest)."""
    owner, name = repo.split("/", 1)
    found: dict[str, dict | None] = {}
    for start in range(0, len(branches), PULL_BATCH):
        batch = branches[start : start + PULL_BATCH]
        args = ["-f", f"query={pulls_query(len(batch))}"]
        args += ["-f", f"owner={owner}", "-f", f"name={name}"]
        for i, branch in enumerate(batch):
            args += ["-f", f"b{i}={branch}"]
        data = json.loads(run(["gh", "api", "graphql", *args], timeout=60))
        results = data["data"]["repository"]
        for i, branch in enumerate(batch):
            nodes = results[f"b{i}"]["nodes"]
            pull = next((n for n in nodes if n["state"] == "OPEN"), None)
            pull = pull or (nodes[0] if nodes else None)
            found[branch] = flatten_pull(pull) if pull else None
    # Merged and closed PRs say so themselves; only open ones can be queued.
    numbers = sorted(
        {p["number"] for p in found.values() if p and p["state"] == "OPEN"}
    )
    if numbers:
        queues = fetch_queue(repo, numbers)
        for pull in found.values():
            if pull and pull["number"] in queues:
                pull["queue"] = queues[pull["number"]]
    return found


# --- Refreshing --------------------------------------------------------------


def session_ids(zed: Zed) -> dict[str, dict[str, list[str]]]:
    """Session ids to look up on each workspace, by agent: {name: {claude: [..]}}."""
    wanted: dict[str, dict[str, list[str]]] = {}
    for thread in zed.threads:
        agent = AGENTS.get(thread.agent, ("", ""))[1]
        if thread.workspace and agent:
            by_agent = wanted.setdefault(thread.workspace, {})
            by_agent.setdefault(agent, []).append(thread.session_id)
    return wanted


def refresh(cache: Cache, config: Config, force: bool = False) -> None:
    """Update the cache: workspaces, then their worktrees, then pull requests."""
    try:
        listed = json.loads(run(["coder", "list", "--output", "json"], timeout=60))
    except (CommandError, ValueError) as e:
        cache.set_meta("error", f"coder list failed: {e}")
        return
    listed = [w for w in listed if not config.excluded(w["name"])]
    cache.save_workspaces(listed)

    sessions = session_ids(read_zed())
    active = [w["name"] for w in listed if is_active(w)]
    if active:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(active)) as pool:
            futures = {
                pool.submit(collect, config, name, sessions.get(name, {})): name
                for name in active
            }
            for future in concurrent.futures.as_completed(futures):
                name = futures[future]
                try:
                    cache.save_report(name, future.result())
                except (CommandError, ValueError) as e:
                    log.warning("collecting from %s failed: %s", name, e)
                    cache.save_report_error(name, str(e))

    try:
        refresh_pulls(cache, force)
        cache.set_meta("pull_error", None)
    except (CommandError, KeyError, TypeError, ValueError) as e:
        log.warning("fetching pull requests failed: %s", e)
        cache.set_meta("pull_error", f"Couldn't fetch pull requests: {e}")
    cache.set_meta("error", None)
    cache.set_meta("refreshed_at", time.time())


def refresh_pulls(cache: Cache, force: bool) -> None:
    """Fetch PRs for every branch seen, unless (or even if forced) still fresh."""
    branches: dict[str, set[str]] = {}
    for report, _, _ in cache.reports().values():
        if not report or not (repo := github_repo(report.get("origin"))):
            continue
        seen = branches.setdefault(repo, set())
        seen.update(t["branch"] for t in report["worktrees"] if t.get("branch"))
        seen.update(s["branch"] for s in report["sessions"].values() if s.get("branch"))
    now = time.time()
    for repo, names in branches.items():
        cached = cache.pulls(repo)
        stale = sorted(
            branch
            for branch in names - TRUNKS
            if force
            or branch not in cached
            or now - cached[branch][1] >= pull_ttl(cached[branch][0])
        )
        if stale:
            cache.save_pulls(repo, fetch_pulls(repo, stale))


def pull_ttl(pull: dict | None) -> float:
    """How long a cached PR (or the lack of one) is good for."""
    if pull and (pull.get("queue") or {}).get("state") == "queued":
        return QUEUED_TTL
    return PULL_TTL.get((pull or {}).get("state"), PULL_TTL[None])


class Refresher:
    """Runs one refresh at a time, in the background."""

    def __init__(self, cache: Cache, config: Config) -> None:
        self.cache, self.config = cache, config
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        # From the cache, so restarting (as the dev reloader does on every
        # save) doesn't refresh again while the last refresh is still fresh.
        self.finished = float(cache.meta("refreshed_at") or 0)

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def kick(self, force: bool = False) -> None:
        """Start a refresh, if one isn't running and (unless forced) it's due."""
        with self.lock:
            if self.running:
                return
            if not force and time.time() - self.finished < STALE_SECONDS:
                return
            self.thread = threading.Thread(
                target=self._run, args=(force,), name="refresh", daemon=True
            )
            self.thread.start()

    def _run(self, force: bool) -> None:
        try:
            refresh(self.cache, self.config, force)
        except Exception as e:
            log.exception("refresh failed")
            self.cache.set_meta("error", f"Refresh failed: {e}")
        finally:
            self.finished = time.time()


# --- What the pages show -----------------------------------------------------


@dc.dataclass
class Worktree:
    workspace: str
    info: dict  # From collect.py.
    repo: str | None  # owner/name on GitHub.
    slug: str = ""
    threads: list[Thread] = dc.field(default_factory=list)
    pull: dict | None = None
    open_in_zed: bool = False

    @property
    def path(self) -> str:
        return self.info["path"]

    @property
    def branch(self) -> str | None:
        return self.info.get("branch")

    @property
    def name(self) -> str:
        """The directory name, or for worktrees/<name>/discord, <name>."""
        parts = [p for p in self.path.split("/") if p]
        if not self.info.get("is_main") and len(parts) > 1 and parts[-1] == "discord":
            return parts[-2]
        return parts[-1] if parts else self.path

    @property
    def live_threads(self) -> list[Thread]:
        return [t for t in self.threads if not t.archived]

    @property
    def recent_threads(self) -> list[Thread]:
        """Live threads active lately (or open in Zed); the rest are "older"."""
        cutoff = time.time() - RECENT_SECONDS
        return [t for t in self.live_threads if t.active or t.activity >= cutoff]

    @property
    def older_threads(self) -> list[Thread]:
        recent = self.recent_threads
        return [t for t in self.live_threads if t not in recent]

    @property
    def archived_threads(self) -> list[Thread]:
        return [t for t in self.threads if t.archived]

    @property
    def activity(self) -> float:
        times = [(self.info.get("commit") or {}).get("time") or 0]
        return max(times + [t.activity for t in self.live_threads])

    @property
    def changed(self) -> bool:
        keys = ("staged", "unstaged", "untracked", "conflicts")
        return any(self.info.get(key) for key in keys)

    @property
    def done(self) -> bool:
        """Its PR is merged or closed, and nothing's left uncommitted."""
        state = (self.pull or {}).get("state")
        finished = state in ("MERGED", "CLOSED") and not self.changed
        return finished and not self.operation

    @property
    def operation(self) -> str | None:
        """What git is in the middle of, e.g. "rebasing 3/7" or "git busy"."""
        if op := self.info.get("operation"):
            label = op.get("kind", "busy")
            if op.get("step") and op.get("total"):
                label += f" {op['step']}/{op['total']}"
            return label
        return "git busy" if self.info.get("busy") else None

    @property
    def facts(self) -> list[tuple[str, str]]:
        """Short notes on its state, each with a CSS class (or "")."""
        info, facts = self.info, []
        if (ahead := info.get("main_ahead")) is not None:
            behind = info.get("main_behind") or 0
            if self.branch in TRUNKS:
                facts.append((f"{behind} behind origin/main" if behind else "", ""))
            else:
                facts.append((f"{ahead} ahead · {behind} behind main", ""))
        to_push, to_pull = info.get("ahead") or 0, info.get("behind") or 0
        if "staged" in info and "upstream" not in info and self.branch not in TRUNKS:
            facts.append(("not pushed", "warn"))
        elif to_push and to_pull:
            facts.append(("diverged from upstream", "warn"))
        elif to_push:
            facts.append((f"{to_push} to push", "warn"))
        elif to_pull:
            facts.append((f"{to_pull} to pull", ""))
        counts = (
            ("conflicts", "conflicted", "bad"),
            ("staged", "staged", "warn"),
            ("unstaged", "modified", "warn"),
            ("untracked", "untracked", ""),
        )
        # While another git process rewrites the index, status counts every
        # file it's part way through; those numbers mean nothing.
        if info.get("busy"):
            counts = ()
        for key, label, style in counts:
            if count := info.get(key):
                facts.append((f"{count} {label}", style))
        if info.get("error"):
            facts.append((info["error"], "bad"))
        return [(text, style) for text, style in facts if text]


@dc.dataclass
class Workspace:
    name: str
    entry: dict  # From `coder list`.
    kind: str
    label: str
    collected_at: float | None
    error: str | None
    worktrees: list[Worktree]
    host: str  # What ssh (and so Zed) calls it.
    # clyde's dev tunnel, from collect.py's tunnel(), if the report has one.
    tunnel: dict | None = None

    @property
    def tunnel_up(self) -> bool:
        return bool(self.tunnel and self.tunnel.get("uptime") is not None)

    @property
    def tunnel_addresses(self) -> list[tuple[str, str, int | None, bool]]:
        """(name, url, port, listening) for each of the tunnel's addresses.

        Made as clyde makes them (see its get_service_url).
        """
        if not self.tunnel or not (domain := self.tunnel.get("domain")):
            return []
        prefix = domain.removesuffix(".devtun.to")
        found = [
            ("main", f"https://{domain}", TUNNEL_MAIN_PORT),
            ("meta", f"https://{domain}/~meta", None),
        ]
        for name, port in sorted(self.tunnel.get("services") or []):
            dns_name = name.replace("_", "-")
            found.append((name, f"https://{dns_name}--{prefix}.devtun.to", port))
        listening = set(self.tunnel.get("listening") or [])
        return [
            (n, url, port, port is None or port in listening) for n, url, port in found
        ]

    @property
    def repo_path(self) -> str | None:
        """Where the main worktree is."""
        main = next((t for t in self.worktrees if t.info.get("is_main")), None)
        return main.path if main else None


def owning_worktree(trees: list[Worktree], folder: str) -> Worktree | None:
    """The worktree a folder is in: the deepest one containing it."""
    matches = [t for t in trees if folder == t.path or folder.startswith(t.path + "/")]
    return max(matches, key=lambda t: len(t.path), default=None)


def build_board(cache: Cache, config: Config, zed: Zed) -> list[Workspace]:
    reports = cache.reports()
    workspaces = []
    for name, entry in cache.workspaces().items():
        kind, label = summarize(entry)
        report, collected_at, error = reports.get(name, (None, None, None))
        report = report or {"worktrees": [], "sessions": {}}
        repo = github_repo(report.get("origin"))
        pulls = cache.pulls(repo) if repo else {}
        trees = [Worktree(name, info, repo) for info in report["worktrees"]]

        slugs: set[str] = set()
        for tree in trees:
            slug, n = tree.name, 1
            while slug in slugs:
                n += 1
                slug = f"{tree.name}-{n}"
            slugs.add(slug)
            tree.slug = slug
            tree.pull = (pulls.get(tree.branch or "") or (None, 0))[0]
            tree.open_in_zed = (name, tree.path) in zed.open_folders

        for thread in zed.threads:
            if thread.workspace != name or not thread.folders:
                continue
            if not (tree := owning_worktree(trees, thread.folders[0])):
                continue
            if session := report["sessions"].get(thread.session_id):
                branch = session.get("branch")
                thread.branch = branch if branch not in (None, "", "HEAD") else None
                thread.touched = session.get("modified")
            if thread.branch and thread.branch != tree.branch:
                thread.pull = (pulls.get(thread.branch) or (None, 0))[0]
            tree.threads.append(thread)

        for tree in trees:
            tree.threads.sort(key=lambda t: (not t.active, -t.activity))
        trees.sort(key=lambda t: -t.activity)
        workspaces.append(
            Workspace(
                name,
                entry,
                kind,
                label,
                collected_at,
                error,
                trees,
                config.host(name),
                report.get("tunnel"),
            )
        )
    workspaces.sort(key=lambda w: (KIND_ORDER.get(w.kind, 9), w.name))
    return workspaces


@dc.dataclass
class PullRow:
    """A pull request, and where its branch is checked out or was worked on."""

    pull: dict
    branch: str
    repo: str | None
    # Worktrees with the branch checked out.
    worktrees: list[tuple[Workspace, Worktree]] = dc.field(default_factory=list)
    # Live agent threads on the branch: those in its worktrees (unless their
    # last turn was on another branch), and those whose last turn ran on it
    # in some other worktree.
    threads: list[tuple[Workspace, Worktree, Thread]] = dc.field(default_factory=list)

    @property
    def open(self) -> bool:
        return self.pull.get("state") == "OPEN"

    @property
    def updated(self) -> float:
        return timestamp(self.pull.get("updatedAt")) or 0

    @property
    def activity(self) -> float:
        """When it, or an agent working on it, last changed."""
        return max([self.updated] + [t.activity for _, _, t in self.threads])


def pull_rows(workspaces: list[Workspace]) -> list[PullRow]:
    """Every PR the board knows of, open ones first, then most recently active."""
    rows: dict[tuple[str | None, str], PullRow] = {}

    def row(repo: str | None, branch: str, pull: dict) -> PullRow:
        key = (repo, branch)
        if key not in rows:
            rows[key] = PullRow(pull, branch, repo)
        return rows[key]

    for ws in workspaces:
        for tree in ws.worktrees:
            if tree.pull and tree.branch:
                found = row(tree.repo, tree.branch, tree.pull)
                found.worktrees.append((ws, tree))
            for thread in tree.live_threads:
                if thread.branch and thread.branch != tree.branch:
                    # Last ran on another branch: count it there, if that has a PR.
                    if thread.pull:
                        found = row(tree.repo, thread.branch, thread.pull)
                        found.threads.append((ws, tree, thread))
                elif tree.pull and tree.branch:
                    found = row(tree.repo, tree.branch, tree.pull)
                    found.threads.append((ws, tree, thread))
    for found in rows.values():
        found.threads.sort(key=lambda entry: -entry[2].activity)
    return sorted(rows.values(), key=lambda r: (not r.open, -r.activity))


# --- Template helpers --------------------------------------------------------


def timestamp(value: Any) -> float | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        return datetime.fromisoformat(value).timestamp()
    return float(value)


def ago(value: Any) -> str:
    if (ts := timestamp(value)) is None:
        return ""
    minutes = int(max(0, time.time() - ts) // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes}m ago"
    if (hours := minutes // 60) < 48:
        return f"{hours}h ago"
    if (days := hours // 24) < 60:
        return f"{days}d ago"
    return datetime.fromtimestamp(ts).strftime("%b %-d, %Y")


def when(value: Any) -> str:
    ts = timestamp(value)
    return datetime.fromtimestamp(ts).strftime("%a %b %-d, %-I:%M %p") if ts else ""


def github(repo: str | None, *parts: str) -> str:
    path = "/".join(urllib.parse.quote(part, safe="/") for part in parts)
    return f"https://github.com/{repo}/{path}" if repo else ""


def zed_url(host: str, path: str) -> str:
    """A link that opens a remote folder in Zed (as ssh://<host><path>)."""
    return f"zed://ssh/{host}{urllib.parse.quote(path, safe='/')}"


def coder_url() -> str | None:
    try:
        return CODER_URL_FILE.read_text().strip().rstrip("/") or None
    except OSError:
        return None


# --- The app -----------------------------------------------------------------


def create_app(
    cache: Cache, config: Config, refresher: Refresher, dev: bool = False
) -> Flask:
    app = Flask(
        __name__, template_folder=HERE / "templates", static_folder=HERE / "static"
    )
    # In dev mode, pick up template edits without a restart.
    app.config["TEMPLATES_AUTO_RELOAD"] = dev
    app.jinja_env.filters.update(ago=ago, when=when)
    app.jinja_env.globals.update(
        github=github, zed_url=zed_url, coder_url=coder_url(), trunks=TRUNKS
    )

    def board() -> tuple[list[Workspace], dict]:
        refresher.kick()
        zed = read_zed()
        errors = [cache.meta("error"), cache.meta("pull_error"), zed.error]
        context = {
            "refreshing": refresher.running,
            "refreshed_at": cache.meta("refreshed_at"),
            "errors": [e for e in errors if e],
        }
        return build_board(cache, config, zed), context

    @app.get("/")
    def index() -> str:
        workspaces, context = board()
        # One table across workspaces, most recently active first.
        rows = sorted(
            ((ws, tree) for ws in workspaces for tree in ws.worktrees),
            key=lambda row: -row[1].activity,
        )
        return render_template(
            "index.html", workspaces=workspaces, rows=rows, **context
        )

    @app.get("/pulls")
    def pulls() -> str:
        workspaces, context = board()
        rows = pull_rows(workspaces)
        return render_template(
            "pulls.html",
            open_rows=[r for r in rows if r.open],
            closed_rows=[r for r in rows if not r.open],
            **context,
        )

    @app.get("/w/<workspace>")
    def workspace(workspace: str) -> str:
        workspaces, context = board()
        ws = next((w for w in workspaces if w.name == workspace), None)
        if ws is None:
            abort(404)
        # build_board sorts each workspace's worktrees, most recently active first.
        rows = [(ws, tree) for tree in ws.worktrees]
        return render_template("workspace.html", ws=ws, rows=rows, **context)

    @app.get("/w/<workspace>/<slug>")
    def worktree(workspace: str, slug: str) -> str:
        workspaces, context = board()
        ws = next((w for w in workspaces if w.name == workspace), None)
        tree = next((t for t in ws.worktrees if t.slug == slug), None) if ws else None
        if tree is None:
            abort(404)
        return render_template("worktree.html", ws=ws, wt=tree, **context)

    @app.get("/api/status")
    def status() -> Any:
        """For board.js: whether a refresh is running, and when one last finished.

        ?kick=1 (sent while the page is visible) starts a refresh if it's due,
        as viewing a page does.
        """
        if request.args.get("kick"):
            refresher.kick()
        return {
            "refreshing": refresher.running,
            "refreshed_at": cache.meta("refreshed_at"),
        }

    @app.post("/refresh")
    def refresh_now() -> Any:
        refresher.kick(force=True)
        # board.js posts here itself and updates the page in place.
        if request.headers.get("X-Requested-With") == "board.js":
            return "", 204
        target = request.form.get("next", "")
        # Only back to a page of ours.
        if not target.startswith("/") or target.startswith("//"):
            target = url_for("index")
        return redirect(target, code=303)

    return app


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, help="default: [board] port in codo.toml")
    parser.add_argument(
        "--open", action="store_true", help="open the page in a browser"
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="refresh the cache once and exit, instead of serving",
    )
    parser.add_argument(
        "--dev",
        action=argparse.BooleanOptionalAction,
        help="restart when app.py changes and reload templates as they change "
        "(default: on when run in a terminal)",
    )
    args = parser.parse_args()
    dev = args.dev if args.dev is not None else sys.stdin.isatty()
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")

    config = Config.load()
    cache = Cache()
    if args.refresh:
        started = time.time()
        refresh(cache, config, force=True)
        for message in (cache.meta("error"), cache.meta("pull_error")):
            if message:
                print(message, file=sys.stderr)
        board = build_board(cache, config, read_zed())
        for ws in board:
            note = f" ({ws.error})" if ws.error else ""
            print(f"{ws.name}: {ws.label}, {len(ws.worktrees)} worktrees{note}")
        print(f"Refreshed in {time.time() - started:.1f}s.")
        return 1 if cache.meta("error") else 0

    port = args.port or config.port
    url = f"http://127.0.0.1:{port}/"
    # With the reloader, this process only watches files, and runs the app
    # in a child process that it restarts on changes; werkzeug marks the child
    # with WERKZEUG_RUN_MAIN. Announce once, from the watcher.
    serving = not dev or os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    if not serving or not dev:
        mode = " (dev: restarts on changes)" if dev else ""
        print(f"codo-board: {url}{mode}", flush=True)
        if args.open:
            threading.Timer(0.5, webbrowser.open, args=(url,)).start()

    refresher = Refresher(cache, config)
    if serving:
        refresher.kick()
    app = create_app(cache, config, refresher, dev=dev)
    # Just the address, not Flask's banner and a line per request.
    flask.cli.show_server_banner = lambda *args, **kwargs: None
    werkzeug_log = logging.getLogger("werkzeug")
    if dev:
        # Keep just the reloader's lines ("Detected change in ...",
        # "Restarting with stat"), not the banner or a line per request.
        werkzeug_log.setLevel(logging.INFO)
        werkzeug_log.addFilter(
            lambda r: r.levelno >= logging.ERROR
            or any(word in r.getMessage() for word in RELOADER_WORDS)
        )
    else:
        werkzeug_log.setLevel(logging.ERROR)
    # Not Flask's debug mode: its in-browser debugger runs arbitrary code.
    app.run(host="127.0.0.1", port=port, threaded=True, use_reloader=dev)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)

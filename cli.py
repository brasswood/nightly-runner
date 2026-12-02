#!/usr/bin/env python3

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
import argparse
import datetime
import getpass
import gzip
import html
from html.parser import HTMLParser
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser


## Setup & config file

STATE_FILENAME = "state.json"
INDEX_PATH = "/"
API_PATH = "/api"
API_LOGS_PATH = "/api/logs"
API_REPORTS_PATH = "/api/reports"
LOG_PAGE_SIZE = 10
REPORTS_PATH = "/reports/"
SYNC_PATH = "/dryrun"
START_PATH = "/runnow"
SYNC_POLL_INTERVAL = 1.0


class CliError(Exception):
    pass


class MissingClientConfig(CliError):
    pass


class InvalidClientConfig(CliError):
    pass


@dataclass(frozen=True)
class ClientConfig:
    index_url: str
    username: str
    password: str

    def open(self, request: str | urllib.request.Request) -> urllib.response.addinfourl:
        password_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        password_mgr.add_password(None, self.index_url, self.username, self.password)
        opener = urllib.request.build_opener(urllib.request.HTTPBasicAuthHandler(password_mgr))
        return opener.open(request)

    def fetch(self, url: str) -> str:
        with self.open(urllib.parse.urljoin(self.index_url, url)) as response:
            return response.read().decode("utf-8", errors="replace")

    def fetch_json(self, url: str) -> dict[str, object]:
        try:
            payload = json.loads(self.fetch(url))
        except json.JSONDecodeError as exc:
            raise CliError(f"invalid JSON response from {url}: {exc}") from exc
        if not isinstance(payload, dict):
            raise CliError(f"invalid JSON response from {url}: expected an object")
        return payload

    def post(self, url: str, fields: dict[str, str]) -> None:
        request = urllib.request.Request(
            urllib.parse.urljoin(self.index_url, url),
            data=urllib.parse.urlencode(fields).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with self.open(request) as response:
            response.read()


def client_state_path() -> Path:
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "nightlies" / STATE_FILENAME
        return Path.home() / "AppData" / "Roaming" / "nightlies" / STATE_FILENAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "nightlies" / STATE_FILENAME
    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    if xdg_data_home:
        return Path(xdg_data_home) / "nightlies" / STATE_FILENAME
    return Path.home() / ".local" / "share" / "nightlies" / STATE_FILENAME


def save_client_config(client_config: ClientConfig) -> Path:
    path = client_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path.parent, 0o700)

    with path.open("w", encoding="utf-8") as handle:
        json.dump(
            {
                "nightly_url": client_config.index_url,
                "username": client_config.username,
                "password": client_config.password,
            },
            handle,
            indent=2,
        )
        handle.write("\n")
    if os.name != "nt":
        os.chmod(path, 0o600)
    return path


def load_client_config() -> ClientConfig:
    nightly_url = os.environ.get("NIGHTLIES_URL")
    username = os.environ.get("NIGHTLIES_USERNAME")
    password = os.environ.get("NIGHTLIES_PASSWORD")
    if any(value is not None for value in (nightly_url, username, password)):
        if not nightly_url or not username or not password:
            raise InvalidClientConfig(
                "environment configuration requires NIGHTLIES_URL, "
                "NIGHTLIES_USERNAME, and NIGHTLIES_PASSWORD"
            )
        return ClientConfig(nightly_url, username, password)

    path = client_state_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise MissingClientConfig("client is not configured") from exc
    except json.JSONDecodeError as exc:
        raise InvalidClientConfig(f"invalid client config {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise InvalidClientConfig(f"invalid client config {path}: expected a JSON object")

    nightly_url = payload.get("nightly_url")
    username = payload.get("username")
    password = payload.get("password")
    if not isinstance(nightly_url, str) or not isinstance(username, str) or not isinstance(password, str):
        raise InvalidClientConfig(
            f"invalid client config {path}: expected string fields nightly_url, username, and password"
        )
    return ClientConfig(nightly_url, username, password)


## Server API

@dataclass(frozen=True)
class StartTarget:
    repo: str
    branch: str
    disabled: bool
    queued: bool = False


@dataclass(frozen=True)
class RunningJob:
    repo: str
    branch: str
    log: str


@dataclass(frozen=True)
class IndexState:
    sync_disabled: bool
    start_targets: list[StartTarget]
    running_jobs: list[RunningJob] | None = None


def parse_control_state(payload: dict[str, object]) -> IndexState:
    sync_disabled = payload.get("sync_disabled")
    targets = payload.get("start_targets")
    if not isinstance(sync_disabled, bool) or not isinstance(targets, list):
        raise CliError("invalid control response")
    start_targets: list[StartTarget] = []
    for target in targets:
        if not isinstance(target, dict):
            raise CliError("invalid control response")
        repo = target.get("repo")
        branch = target.get("branch")
        disabled = target.get("disabled")
        queued = target.get("queued", False)
        if not isinstance(repo, str) or not isinstance(branch, str) or not isinstance(disabled, bool) \
                or not isinstance(queued, bool):
            raise CliError("invalid control response")
        start_targets.append(StartTarget(repo, branch, disabled, queued))

    running_jobs = None
    if "running_jobs" in payload:
        jobs = payload["running_jobs"]
        if not isinstance(jobs, list):
            raise CliError("invalid control response")
        running_jobs = []
        for job in jobs:
            if not isinstance(job, dict):
                raise CliError("invalid control response")
            repo = job.get("repo")
            branch = job.get("branch")
            log = job.get("log")
            if not isinstance(repo, str) or not isinstance(branch, str) or not isinstance(log, str):
                raise CliError("invalid control response")
            running_jobs.append(RunningJob(repo, branch, log))

    return IndexState(sync_disabled, start_targets, running_jobs)


def parse_log_entries(payload: dict[str, object]) -> list[str]:
    logs = payload.get("logs")
    if not isinstance(logs, list):
        raise CliError("invalid log response")
    entries: list[str] = []
    for log in logs:
        if not isinstance(log, dict):
            raise CliError("invalid log response")
        name = log.get("name")
        if not isinstance(name, str):
            raise CliError("invalid log response")
        entries.append(name)
    return entries


@dataclass(frozen=True)
class ReportSummary:
    commit: str
    count: int
    latest_url: str


@dataclass(frozen=True)
class ReportRecord:
    timestamp: int
    branch: str
    commit: str
    directory: str
    url: str


REPORT_DIRECTORY_RE = re.compile(
    r"(?P<timestamp>[0-9]+):(?P<branch>[^/:\\]+):(?P<commit>[0-9a-f]{7,40})"
)


def make_report_record(
    commit: str,
    directory: str,
    branch: str | None,
    client_config: ClientConfig,
    repo: str,
) -> ReportRecord:
    match = REPORT_DIRECTORY_RE.fullmatch(directory)
    if match is None or not (commit.startswith(match["commit"]) or match["commit"].startswith(commit)):
        raise CliError("invalid report response")
    if branch is None:
        branch = match["branch"].replace("_25", "%").replace("_2f", "/")
    path = REPORTS_PATH + urllib.parse.quote(repo, safe="") + "/" + urllib.parse.quote(directory, safe="") + "/"
    return ReportRecord(
        int(match["timestamp"]),
        branch,
        commit,
        directory,
        urllib.parse.urljoin(client_config.index_url, path),
    )


def summarize_report_entries(
    entries: Iterable[tuple[str, str]], client_config: ClientConfig, repo: str,
) -> list[ReportSummary]:
    summaries: dict[str, tuple[int, int, str]] = {}
    for commit, directory in set(entries):
        match = REPORT_DIRECTORY_RE.fullmatch(directory)
        if match is None or not (commit.startswith(match["commit"]) or match["commit"].startswith(commit)):
            continue
        report_commit = match["commit"]
        timestamp = int(match["timestamp"])
        previous = summaries.get(report_commit)
        if previous is None:
            summaries[report_commit] = (1, timestamp, directory)
        else:
            count, latest_timestamp, latest_directory = previous
            if (timestamp, directory) > (latest_timestamp, latest_directory):
                summaries[report_commit] = (count + 1, timestamp, directory)
            else:
                summaries[report_commit] = (count + 1, latest_timestamp, latest_directory)

    result: list[ReportSummary] = []
    for commit, (count, _timestamp, directory) in sorted(summaries.items()):
        path = REPORTS_PATH + urllib.parse.quote(repo, safe="") + "/" + urllib.parse.quote(directory, safe="") + "/"
        result.append(ReportSummary(commit, count, urllib.parse.urljoin(client_config.index_url, path)))
    return result


def parse_report_entries(payload: dict[str, object], client_config: ClientConfig, repo: str) -> list[ReportSummary]:
    records = parse_report_records(payload, client_config, repo)
    return summarize_report_entries(((record.commit, record.directory) for record in records), client_config, repo)


def parse_report_records(
    payload: dict[str, object], client_config: ClientConfig, repo: str,
) -> list[ReportRecord]:
    reports = payload.get("reports")
    if not isinstance(reports, list):
        raise CliError("invalid report response")
    records: list[ReportRecord] = []
    for report in reports:
        if not isinstance(report, dict):
            raise CliError("invalid report response")
        commit = report.get("commit")
        directory = report.get("directory")
        branch = report.get("branch")
        if (
            not isinstance(commit, str)
            or not re.fullmatch(r"[0-9a-f]{7,40}", commit)
            or not isinstance(directory, str)
            or (branch is not None and not isinstance(branch, str))
        ):
            raise CliError("invalid report response")
        records.append(make_report_record(commit, directory, branch, client_config, repo))
    return records


class ReportDirectoryParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.hrefs.extend(value for name, value in attrs if name == "href" and value is not None)


def parse_report_directory_index(index: str, client_config: ClientConfig, repo: str) -> list[ReportSummary]:
    records = parse_report_directory_records(index, client_config, repo)
    return summarize_report_entries(((record.commit, record.directory) for record in records), client_config, repo)


def parse_report_directory_records(index: str, client_config: ClientConfig, repo: str) -> list[ReportRecord]:
    parser = ReportDirectoryParser()
    parser.feed(index)
    records: list[ReportRecord] = []
    for href in parser.hrefs:
        path = urllib.parse.urlsplit(href).path
        if path.endswith("/"):
            name = urllib.parse.unquote(path.rstrip("/").rsplit("/", 1)[-1])
            match = REPORT_DIRECTORY_RE.fullmatch(name)
            if match:
                records.append(make_report_record(match["commit"], name, None, client_config, repo))
    return records


def fetch_report_records(client_config: ClientConfig, repo: str) -> list[ReportRecord]:
    query = urllib.parse.urlencode({"repo": repo})
    index_path = REPORTS_PATH + urllib.parse.quote(repo, safe="") + "/"
    try:
        payload = client_config.fetch_json(API_REPORTS_PATH + "?" + query)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        return parse_report_directory_records(client_config.fetch(index_path), client_config, repo)
    if "reports" not in payload:
        return parse_report_directory_records(client_config.fetch(index_path), client_config, repo)
    return parse_report_records(payload, client_config, repo)


def fetch_report_summaries(client_config: ClientConfig, repo: str) -> list[ReportSummary]:
    records = fetch_report_records(client_config, repo)
    return summarize_report_entries(((record.commit, record.directory) for record in records), client_config, repo)


def resolve_history_report_revisions(
    report_summaries: list[ReportSummary],
) -> tuple[list[str], list[ReportSummary]]:
    if not report_summaries:
        return [], []
    result = subprocess.run(
        ["git", "cat-file", "--batch-check=%(objectname) %(objecttype)"],
        input="".join(f"{report.commit}^{{commit}}\n" for report in report_summaries),
        capture_output=True,
        text=True,
        check=True,
    )
    checked = result.stdout.splitlines()
    assert len(checked) == len(report_summaries)
    revisions: list[str] = []
    missing: list[ReportSummary] = []
    for report, item in zip(report_summaries, checked):
        object_name, _, object_type = item.rpartition(" ")
        if object_type == "commit":
            revisions.append(object_name)
        else:
            missing.append(report)
    return revisions, missing


@dataclass(frozen=True)
class RunLog:
    name: str
    date: str
    time: str
    branch: str


@dataclass(frozen=True)
class RunSelector:
    branch: str | None
    date: str | None
    time: str | None


@dataclass(frozen=True)
class ManifestFile:
    remote_path: str
    local_path: str


@dataclass(frozen=True)
class Manifest:
    repo: str | None
    branch: str | None
    status: str | None
    commit: str | None
    started_at: str | None
    finished_at: str | None
    duration: str | float | int | None
    report_url: str | None
    log_url: str | None
    image_url: str | None
    files: list[ManifestFile]

    def text(self) -> str:
        lines: list[str] = []
        if self.repo is not None and self.branch is not None:
            lines.append(f"{self.repo} / {self.branch}")
            lines.append("")

        details: list[tuple[str, object]] = []
        if self.status is not None:
            details.append(("Status", self.status))
        if self.commit is not None:
            details.append(("Commit", self.commit))
        if self.started_at is not None:
            details.append(("Started", self.started_at))
        if self.finished_at is not None:
            details.append(("Finished", self.finished_at))
        if self.duration is not None:
            details.append(("Duration", self.duration))
        details.append(("Files", len(self.files)))
        if self.report_url is not None:
            details.append(("Report", self.report_url))
        if self.log_url is not None:
            details.append(("Log", self.log_url))
        if self.image_url is not None:
            details.append(("Image", self.image_url))

        for label, value in details:
            lines.append(f"{label:8} {value}")
        return "\n".join(lines)

## Log index

def iter_entries(
    client_config: ClientConfig,
    repo: str | None = None,
    selector: RunSelector | None = None,
) -> Iterator[str]:
    params: dict[str, str] = {}
    if repo is not None:
        params["repo"] = repo
    if selector is not None:
        if selector.branch is not None:
            params["branch"] = selector.branch
        if selector.date is not None:
            params["date"] = selector.date
        if selector.time is not None:
            params["time"] = selector.time
    params["limit"] = str(LOG_PAGE_SIZE)
    query = urllib.parse.urlencode(params)
    url = API_LOGS_PATH + ("?" + query if query else "")
    yield from parse_log_entries(client_config.fetch_json(url))


## Repo discovery

def github_repo_name(url: str) -> str | None:
    if url.startswith("git@github.com:"):
        path = url.removeprefix("git@github.com:")
    elif url.startswith("https://github.com/"):
        path = url.removeprefix("https://github.com/")
    else:
        return None
    path = path.removesuffix(".git")
    parts = path.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return parts[1]


def infer_repo(cwd: str) -> str:
    result = subprocess.run(
        ["git", "-C", cwd, "remote", "-v"],
        capture_output=True,
        text=True,
        check=True,
    )
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            repo = github_repo_name(parts[1])
            if repo is not None:
                return repo
    raise CliError(f"could not infer GitHub repo from git remotes in {cwd}")


def current_branch(cwd: str) -> str:
    result = subprocess.run(
        ["git", "-C", cwd, "branch", "--show-current"],
        capture_output=True,
        text=True,
        check=True,
    )
    branch = result.stdout.strip()
    if not branch:
        raise CliError(f"could not infer current Git branch in {cwd}")
    return branch


HISTORY_COMMIT_LINE_RE = re.compile(r"^(?P<prefix>.*?)(?P<commit>[0-9a-f]{4,40})(?= |$)")
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ANSI_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")
OSC8_OPEN = "\x1b]8;;"
OSC8_CLOSE = "\x1b]8;;\x1b\\"
HISTORY_FORMAT_OPTIONS = set("""
    --format --pretty --oneline --no-oneline --abbrev --no-abbrev
    --abbrev-commit --no-abbrev-commit --decorate-refs
    --decorate-refs-exclude --clear-decorations --source --no-source --parents --children
    --left-right --boundary --cherry-mark --show-signature --log-size --notes --no-notes
    --encoding --date --color --no-color --output --line-prefix --show-linear-break
    --src-prefix --dst-prefix --no-prefix --stat-width --stat-name-width --stat-count
    --stat-graph-width --output-indicator-new --output-indicator-old
    --output-indicator-context
    --count --quiet --objects --objects-edge --disk-usage --unpacked --header --no-header
    --patch --no-patch --raw --patch-with-raw --patch-with-stat --stat --numstat
    --shortstat --dirstat --dirstat-by-file --name-only --name-status --summary
    --compact-summary --check --binary --full-index --word-diff --word-diff-regex
    --color-words --color-moved --color-moved-ws --diff-merges --no-diff-merges
    --combined-all-paths --early-output --no-early-output -z -p -u -s -m -c -t
""".split())


def raw_history_position(line: str, visible_position: int) -> int:
    raw_position = 0
    current_visible_position = 0
    while raw_position < len(line):
        escape = ANSI_ESCAPE_RE.match(line, raw_position)
        if escape:
            raw_position = escape.end()
            continue
        if current_visible_position == visible_position:
            return raw_position
        raw_position += 1
        current_visible_position += 1
    return raw_position


def history_sgr_state(line: str, raw_position: int) -> str:
    state = ""
    for match in ANSI_SGR_RE.finditer(line, 0, raw_position):
        parameters = match.group(1).split(";")
        if not match.group(1) or "0" in parameters:
            state = ""
        if match.group(1):
            state += match.group(0)
    return state


def style_history_suffix(suffix: str, commit_offset: int, latest_url: str) -> str:
    line_ending = ""
    if suffix.endswith("\r\n"):
        suffix, line_ending = suffix[:-2], "\r\n"
    elif suffix.endswith(("\n", "\r")):
        suffix, line_ending = suffix[:-1], suffix[-1]

    def preserve_bold_underline(match: re.Match[str]) -> str:
        reset = match.group(1) == "" or "0" in match.group(1).split(";")
        return match.group(0) + ("\x1b[1;4m" if reset else "")

    prefix, commit_and_message = suffix[:commit_offset], suffix[commit_offset:]
    styled = ANSI_SGR_RE.sub(preserve_bold_underline, commit_and_message)
    return (
        prefix + OSC8_OPEN + latest_url + "\x1b\\"
        + "\x1b[1;4m" + styled + "\x1b[0m" + OSC8_CLOSE + line_ending
    )


def highlight_history(
    output: str,
    report_summaries: list[ReportSummary],
    use_color: bool,
    marker: str | None = None,
    graph: bool = False,
) -> str:
    if marker is None:
        marker = "\x1b[1;32m+\x1b[0m" if use_color else "+"
    marker_visible_length = len(ANSI_ESCAPE_RE.sub("", marker))
    lines: list[str] = []
    for line in output.splitlines(keepends=True):
        match = HISTORY_COMMIT_LINE_RE.match(ANSI_ESCAPE_RE.sub("", line))
        if match is None:
            lines.append(line)
            continue
        graph_node = match["prefix"].rfind("*") if graph else -1
        if graph and graph_node < 0:
            lines.append(line)
            continue
        matching_reports = [
            report for report in report_summaries
            if report.commit.startswith(match["commit"]) or match["commit"].startswith(report.commit)
        ]
        if not matching_reports:
            lines.append(("  " + line) if not graph else line)
            continue

        report = max(matching_reports, key=lambda item: len(item.commit))
        marker_position = raw_history_position(line, graph_node) if graph else 0
        commit_position = match.start("commit") + marker_visible_length + (1 if not graph else -1)
        commit_end = raw_history_position(line, match.end("commit"))
        if report.count > 1:
            count = f"[{report.count}]" if report.count <= 9 else "[9+]"
            count_text = f"\x1b[32m{count}\x1b[39m" if use_color else count
            if use_color:
                count_text += history_sgr_state(line, commit_end)
            line = line[:commit_end] + " " + count_text + line[commit_end:]
        if graph:
            line = line[:marker_position] + marker + line[marker_position + 1:]
        else:
            line = marker + " " + line
        if use_color:
            commit_start = raw_history_position(line, commit_position)
            line = line[:marker_position] + style_history_suffix(
                line[marker_position:], commit_start - marker_position, report.latest_url,
            )
        lines.append(line)
    return "".join(lines)


def missing_history_output(report_summaries: list[ReportSummary], use_color: bool, graph: bool) -> str:
    hash_start = "\x1b[33m" if use_color else ""
    hash_end = "\x1b[m" if use_color else ""
    marker = "\x1b[1;38;5;208m?\x1b[0m" if use_color else "?"
    graph_prefix = "* " if graph else ""
    output = "".join(
        f"{graph_prefix}{hash_start}{report.commit}{hash_end}\n"
        for report in report_summaries
    )
    return highlight_history(output, report_summaries, use_color, marker, graph)


def validate_history_args(git_args: list[str]) -> None:
    for argument in git_args:
        if argument == "--":
            return
        option = argument.split("=", 1)[0]
        if option in HISTORY_FORMAT_OPTIONS or argument.startswith(("-U", "-L")):
            raise CliError(f"{argument} changes or redirects log output and is not supported")


## Run logs

def parse_run_log(repo: str, name: str) -> RunLog | None:
    parts = Path(name).stem.split("-")
    if len(parts) < 5:
        return None
    if len(parts[0]) != 4 or len(parts[1]) != 2 or len(parts[2]) != 2:
        return None
    raw_time = parts[3]
    if len(raw_time) != 6 or not raw_time.isdigit():
        return None

    rest = parts[4:]
    if rest and rest[0].isdigit():
        rest = rest[1:]
    repo_parts = repo.split("-")
    if rest[: len(repo_parts)] != repo_parts:
        return None
    branch_parts = rest[len(repo_parts) :]
    if not branch_parts:
        return None
    return RunLog(
        name=name,
        date="-".join(parts[:3]),
        time=":".join([raw_time[:2], raw_time[2:4], raw_time[4:6]]),
        branch="-".join(branch_parts),
    )


def matching_run_logs(
    entries: Iterable[str],
    repo: str,
    selector: RunSelector,
) -> Iterator[RunLog]:
    for name in entries:
        run = parse_run_log(repo, name)
        if run is None:
            continue
        if selector.branch is not None and run.branch != selector.branch:
            continue
        if selector.date is not None and not run.date.startswith(selector.date):
            continue
        if selector.time is not None and run.time != selector.time:
            continue
        yield run


def log_url(client_config: ClientConfig, name: str) -> str:
    return urllib.parse.urljoin(
        client_config.index_url,
        "logs/" + urllib.parse.quote(name),
    )


## Server controls

def resolve_start_target(
    index_state: IndexState,
    repo: str,
    branch: str,
) -> StartTarget:
    for target in index_state.start_targets:
        if target.branch == branch and target.repo == repo:
            return target

    if repo in {target.repo for target in index_state.start_targets}:
        raise CliError(
            f"branch {branch!r} is not available for repo {repo!r}; "
            "if you just pushed it to GitHub, run `nightlies sync` and try again"
        )
    raise CliError(f"repo {repo!r} is not configured")


RUNNING_JOB_RE = re.compile(
    r'<tr>(?:(?!<tr>).)*?<form action="/logs/([^"?]+)"'
    r'(?:(?!<tr>).)*?Running\s*<kbd>([^<]*)</kbd>\s*on\s*<kbd>([^<]*)</kbd>',
    re.DOTALL,
)


def parse_running_jobs(payload: str) -> list[RunningJob]:
    return [
        RunningJob(
            repo=html.unescape(match.group(3)),
            branch=html.unescape(match.group(2)),
            log=urllib.parse.unquote(match.group(1)),
        )
        for match in RUNNING_JOB_RE.finditer(payload)
    ]


def wait_for_started_job(
    client_config: ClientConfig,
    repo: str,
    branch: str,
    wait: bool = False,
) -> RunningJob | None:
    queue_message_printed = False
    while True:
        state = parse_control_state(client_config.fetch_json(API_PATH))
        jobs = state.running_jobs
        if jobs is None:
            jobs = parse_running_jobs(client_config.fetch(INDEX_PATH))
        for job in jobs:
            if job.repo == repo and job.branch == branch:
                return job

        target_queued = any(
            target.repo == repo and target.branch == branch and target.queued
            for target in state.start_targets
        )
        other_jobs = [job for job in jobs if (job.repo, job.branch) != (repo, branch)]
        if target_queued and other_jobs and not queue_message_printed:
            job_word = "job" if len(other_jobs) == 1 else "jobs"
            other_job_names = ", ".join(f"{job.repo!r} branch {job.branch!r}" for job in other_jobs)
            pronoun = "it" if len(other_jobs) == 1 else "them"
            waiting_message = f" Waiting for {pronoun} to complete." if wait else ""
            print(
                f"Your nightly for {repo!r} branch {branch!r} is queued behind "
                f"{len(other_jobs)} other running nightly {job_word}: {other_job_names}."
                f"{waiting_message}"
            )
            queue_message_printed = True
            if not wait:
                return None
        time.sleep(SYNC_POLL_INTERVAL)


def reject_queued_job(client_config: ClientConfig, repo: str, branch: str) -> None:
    jobs = parse_running_jobs(client_config.fetch(INDEX_PATH))
    for job in jobs:
        if job.repo == repo and job.branch == branch:
            raise CliError(f"A previous run of branch {branch!r} on repo {repo!r} is still running")
    if jobs:
        job = jobs[0]
        raise CliError(
            f"Branch {branch!r} on repo {repo!r} is already queued; branch {job.branch!r} "
            f"on repo {job.repo!r} is running and must complete first"
        )
    raise CliError(f"Branch {branch!r} on repo {repo!r} is already queued but has not started")


def wait_for_job_completion(client_config: ClientConfig, repo: str, branch: str) -> None:
    while True:
        state = parse_control_state(client_config.fetch_json(API_PATH))
        target = resolve_start_target(state, repo, branch)
        if not target.disabled:
            return
        time.sleep(SYNC_POLL_INTERVAL)


def require_successful_job(client_config: ClientConfig, job: RunningJob) -> None:
    try:
        report_url = fetch_published_report(client_config, job.repo, job.log)
        manifest = fetch_manifest(client_config, report_url)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        raise CliError(
            f"Branch {job.branch!r} on repo {job.repo!r} did not publish nightly_info.json"
        ) from exc
    except CliError as exc:
        raise CliError(
            f"Branch {job.branch!r} on repo {job.repo!r} did not publish nightly_info.json"
        ) from exc
    if manifest.status != "success":
        raise CliError(
            f"Branch {job.branch!r} on repo {job.repo!r} finished with status {manifest.status!r}"
        )


## Logs

COMPLETE_RE = re.compile(r"^Nightly used memory=.*timeout=.*$", re.MULTILINE)


def tail_log(client_config: ClientConfig, url: str) -> None:
    offset = 0
    recent = ""
    while True:
        req = urllib.request.Request(urllib.parse.urljoin(client_config.index_url, url))
        req.add_header("Range", f"bytes={offset}-")
        try:
            with client_config.open(req) as response:
                data = response.read()
                if response.status == 206:
                    chunk = data.decode("utf-8", errors="replace")
                    offset += len(data)
                elif len(data) <= offset:
                    chunk = ""
                else:
                    chunk = data[offset:].decode("utf-8", errors="replace")
                    offset = len(data)
        except urllib.error.HTTPError as exc:
            if exc.code == 416:
                chunk = ""
            else:
                raise
        if chunk:
            sys.stdout.write(chunk)
            sys.stdout.flush()
            recent = (recent + chunk)[-4096:]
            if COMPLETE_RE.search(recent):
                return
        time.sleep(1)


## Reports

REPORT_PATH_CUTOFF = datetime.date(2025, 12, 28)
PUBLISH_RE = re.compile(r"^Publishing report directory .* to .*/reports/([^/]+)/([^/\n]+)$", re.MULTILINE)


def find_report_url_in_log(repo: str, log_text: str) -> str | None:
    matched: str | None = None
    for match in PUBLISH_RE.finditer(log_text):
        if match.group(1) != repo:
            continue
        matched = REPORTS_PATH + repo + "/" + match.group(2)
    return matched


def fetch_published_report(
    client_config: ClientConfig,
    repo: str,
    name: str,
) -> str:
    log_text = client_config.fetch(log_url(client_config, name))
    report_url = find_report_url_in_log(repo, log_text)
    if report_url is None:
        raise CliError("No published report found in log.")
    return report_url


def fetch_manifest(client_config: ClientConfig, report_url: str) -> Manifest:
    return parse_manifest(client_config.fetch(report_url + "/nightly_info.json"))


def parse_manifest(text: str) -> Manifest:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CliError(f"invalid nightly_info.json: {exc}") from exc
    if not isinstance(payload, dict):
        raise CliError("nightly_info.json did not contain a JSON object")

    def optional_str(key: str) -> str | None:
        value = payload.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise CliError(f"nightly_info.json field {key} was not a string")
        return value

    def optional_time(key: str) -> str | None:
        value = optional_str(key)
        if value is None:
            return None
        try:
            parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
        if parsed.utcoffset() == datetime.timedelta(0):
            return parsed.strftime("%Y-%m-%d %H:%M:%S UTC")
        return parsed.isoformat(sep=" ")

    def optional_duration() -> str | float | int | None:
        duration_human = payload.get("duration_human")
        if duration_human is not None:
            if not isinstance(duration_human, str):
                raise CliError("nightly_info.json field duration_human was not a string")
            return duration_human
        duration_seconds = payload.get("duration_seconds")
        if duration_seconds is None:
            return None
        if not isinstance(duration_seconds, int | float):
            raise CliError("nightly_info.json field duration_seconds was not a number")
        return duration_seconds

    files = payload.get("files")
    if not isinstance(files, list):
        raise CliError("nightly_info.json did not contain a files list")
    parsed_files: list[ManifestFile] = []
    for file_info in files:
        if not isinstance(file_info, dict):
            raise CliError("manifest file entry was not an object")
        path_value = file_info.get("path")
        gzip_value = file_info.get("gzip")
        if not isinstance(path_value, str):
            raise CliError("manifest file path was not a string")
        if not isinstance(gzip_value, bool):
            raise CliError("manifest gzip flag was not a boolean")
        path = Path(path_value)
        if path.is_absolute() or ".." in path.parts:
            raise CliError(f"unsafe manifest path {path_value!r}")
        if gzip_value and path_value.endswith(".gz"):
            parsed_files.append(ManifestFile(path_value, path_value.removesuffix(".gz")))
        elif gzip_value:
            parsed_files.append(ManifestFile(path_value + ".gz", path_value))
        else:
            parsed_files.append(ManifestFile(path_value, path_value))

    commit_short = optional_str("commit_short")
    image_url = optional_str("image_url")
    return Manifest(
        repo=optional_str("repo"),
        branch=optional_str("branch"),
        status=optional_str("status"),
        commit=commit_short if commit_short is not None else optional_str("commit"),
        started_at=optional_time("started_at"),
        finished_at=optional_time("finished_at"),
        duration=optional_duration(),
        report_url=optional_str("report_url"),
        log_url=optional_str("log_url"),
        image_url=image_url if image_url else None,
        files=parsed_files,
    )


CURL_PARALLEL_MAX = 32


def download_report_files(
    report_url: str,
    files: list[ManifestFile],
    output_dir: Path,
    client_config: ClientConfig,
) -> int:
    output_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as config_file:
        for file in files:
            remote_url = urllib.parse.urljoin(
                client_config.index_url,
                report_url + "/" + urllib.parse.quote(file.remote_path),
            )
            local_path = output_dir / file.remote_path
            print(f'url = "{remote_url}"', file=config_file)
            print(f'output = "{local_path.as_posix()}"', file=config_file)
        config_path = config_file.name
    try:
        subprocess.run(
            [
                "curl",
                "--fail",
                "--silent",
                "--show-error",
                "--location",
                "--create-dirs",
                "--parallel",
                "--parallel-max",
                str(min(CURL_PARALLEL_MAX, max(1, len(files)))),
                "--user",
                f"{client_config.username}:{client_config.password}",
                "--config",
                config_path,
            ],
            check=True,
        )
    finally:
        Path(config_path).unlink(missing_ok=True)

    for file in files:
        if file.remote_path == file.local_path:
            continue
        remote_path = output_dir / file.remote_path
        local_path = output_dir / file.local_path
        with gzip.open(remote_path, "rb") as f_in, local_path.open("wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        remote_path.unlink()
    return len(files)


## Error formatting

def format_http_error(exc: urllib.error.HTTPError) -> str:
    try:
        payload = exc.read().decode("utf-8", errors="replace")
    except OSError:
        payload = ""
    finally:
        exc.close()
    text = " ".join(re.sub(r"<[^>]+>", " ", payload).split())
    if "Nightly sync already running" in text:
        return "Nightly sync already running"
    queued_match = re.search(r"Job nightly:[^ ]+ already queued", text)
    if queued_match is not None:
        return queued_match.group(0)
    if text:
        return f"HTTP {exc.code}: {text}"
    return f"HTTP {exc.code}: {exc.reason}"


def format_error(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return format_http_error(exc)
    if isinstance(exc, urllib.error.URLError):
        return f"failed to fetch: {exc}"
    if isinstance(exc, subprocess.CalledProcessError):
        command = exc.cmd[0] if isinstance(exc.cmd, list) and exc.cmd else "command"
        return f"{command} failed with exit status {exc.returncode}"
    return str(exc)

## Individual commands

def cmd_setup(url: str) -> int:
    username = input("Username: ").strip()
    if not username:
        raise CliError("username must not be empty")
    password = getpass.getpass("Password: ")
    if not password:
        raise CliError("password must not be empty")
    client_config = ClientConfig(url.strip(), username, password)
    index_state = parse_control_state(client_config.fetch_json(API_PATH))
    if not index_state.start_targets:
        raise CliError(f"could not find nightly controls at {client_config.index_url}")
    path = save_client_config(client_config)
    print(f"Saved CLI config to {path}")
    return 0


def wait_for_sync(client_config: ClientConfig, started: bool) -> None:
    while True:
        index_state = parse_control_state(client_config.fetch_json(API_PATH))
        if index_state.sync_disabled:
            if not started:
                started = True
        elif started:
            return
        time.sleep(SYNC_POLL_INTERVAL)


def cmd_sync(client_config: ClientConfig, wait: bool = False) -> int:
    try:
        client_config.post(SYNC_PATH, {})
    except urllib.error.HTTPError as exc:
        if exc.code == 409:
            raise CliError("Nightly sync already running. It should finish within a minute or two.") from exc
        else:
            raise
    if wait:
        print("Waiting for sync to finish. This should take a minute or two...")
        wait_for_sync(client_config, started=False)
    else:
        print("Sync started. It should take a minute or two to finish.")
    return 0


def cmd_start(
    client_config: ClientConfig,
    repo: str,
    branch: str,
    wait: bool = False,
) -> int:
    state = parse_control_state(client_config.fetch_json(API_PATH))
    target = resolve_start_target(state, repo, branch)

    while True:
        try:
            client_config.post(START_PATH, {"repo": target.repo, "branch": target.branch})
        except urllib.error.HTTPError as exc:
            message = format_http_error(exc)
            if message == "Nightly sync already running":
                print("Waiting for nightly sync to finish, this should take one or two minutes...")
                wait_for_sync(client_config, started=True)
                continue
            if message.startswith("Job nightly:"):
                reject_queued_job(client_config, target.repo, target.branch)
            raise CliError(message) from exc
        print(f"Starting nightly on {target.repo!r} branch {target.branch!r}...")
        break

    job = wait_for_started_job(client_config, target.repo, target.branch, wait=wait)
    if job is None:
        return 0
    if not wait:
        print(f"Nightly started for {target.repo!r} branch {target.branch!r}.")
        return 0
    print(f"Nightly started for {target.repo!r} branch {target.branch!r}; waiting for it to complete...")
    wait_for_job_completion(client_config, target.repo, target.branch)
    require_successful_job(client_config, job)
    print(f"{target.repo!r} branch {target.branch!r} completed successfully.")
    return 0


def cmd_download(client_config: ClientConfig, repo: str, selector: RunSelector) -> int:
    run_log = next(matching_run_logs(iter_entries(client_config, repo, selector), repo, selector), None)
    if run_log is None:
        raise CliError("No matching log found.")

    report_url = fetch_published_report(client_config, repo, run_log.name)
    manifest = fetch_manifest(client_config, report_url)
    output_dir = Path(urllib.parse.urlsplit(report_url).path.rstrip("/")).name
    if sys.platform == "win32":
        output_dir = output_dir.replace(":", "_")
    file_count = download_report_files(report_url, manifest.files, Path(output_dir), client_config)
    print(f"Downloaded {file_count} files to {output_dir}/")
    return 0


def report_date_bound(values: list[str] | None, *, is_from: bool) -> float | None:
    if values is None:
        return None
    option = "--from-date" if is_from else "--to-date"
    if len(values) > 2:
        raise CliError(f"{option} accepts a date and optional time")

    report_date = datetime.date.today()
    time_value: str | None = None
    if values:
        first = values[0]
        if ":" in first:
            if len(values) != 1:
                raise CliError(f"{option} time cannot be followed by another value")
            time_value = first
        else:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", first):
                raise CliError(f"{option} date must use YYYY-MM-DD")
            try:
                report_date = datetime.date.fromisoformat(first)
            except ValueError as exc:
                raise CliError(f"{option} date must use YYYY-MM-DD") from exc
            if len(values) == 2:
                time_value = values[1]

    if time_value is not None:
        if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", time_value):
            raise CliError(f"{option} time must use HH:MM")
        try:
            report_time = datetime.time.fromisoformat(time_value)
        except ValueError as exc:
            raise CliError(f"{option} time must use HH:MM") from exc
        return datetime.datetime.combine(report_date, report_time).timestamp()
    if is_from:
        return datetime.datetime.combine(report_date, datetime.time.min).timestamp()
    next_day = report_date + datetime.timedelta(days=1)
    return datetime.datetime.combine(next_day, datetime.time.min).timestamp() - 1


def cmd_list(
    client_config: ClientConfig,
    repo: str,
    from_date: list[str] | None,
    to_date: list[str] | None,
    branch: str | None,
    commit: str | None,
) -> int:
    from_timestamp = report_date_bound(from_date, is_from=True)
    to_timestamp = report_date_bound(to_date, is_from=False)
    if from_timestamp is not None and to_timestamp is not None and from_timestamp > to_timestamp:
        raise CliError("--from-date must not be later than --to-date")

    reports = fetch_report_records(client_config, repo)
    if from_timestamp is not None:
        reports = [report for report in reports if report.timestamp >= from_timestamp]
    if to_timestamp is not None:
        reports = [report for report in reports if report.timestamp <= to_timestamp]
    if branch is not None:
        reports = [report for report in reports if report.branch == branch]
    if commit is not None:
        normalized_commit = commit.lower()
        reports = [
            report for report in reports
            if report.commit.startswith(normalized_commit) or normalized_commit.startswith(report.commit)
        ]

    for report in sorted(reports, key=lambda entry: (entry.timestamp, entry.branch, entry.commit), reverse=True):
        local_time = datetime.datetime.fromtimestamp(report.timestamp).astimezone()
        print(f"{local_time:%Y-%m-%d} {local_time:%H:%M} {report.branch} {report.commit} {report.url}")
    return 0


def cmd_log(client_config: ClientConfig, repo: str, selector: RunSelector, follow: bool) -> int:
    run_log = next(matching_run_logs(iter_entries(client_config, repo, selector), repo, selector), None)
    if run_log is None:
        raise CliError("No matching log found.")
    if follow:
        tail_log(client_config, log_url(client_config, run_log.name))
    else:
        sys.stdout.write(client_config.fetch(log_url(client_config, run_log.name)))
    return 0


def history_pager_command(paginate: bool | None, stdout_isatty: bool) -> str | None:
    if not stdout_isatty or paginate is False:
        return None

    command_config: str | None = None
    if paginate is None:
        configured = subprocess.run(["git", "config", "--get", "pager.log"], capture_output=True, text=True)
        if configured.returncode == 0:
            value = configured.stdout.rstrip("\n")
            boolean = subprocess.run(
                ["git", "config", "--bool", "--get", "pager.log"], capture_output=True, text=True,
            )
            if boolean.stdout.strip() == "false":
                return None
            if boolean.stdout.strip() != "true":
                command_config = value

    if "GIT_PAGER" in os.environ:
        command = os.environ["GIT_PAGER"]
    elif command_config is not None:
        command = command_config
    else:
        command = subprocess.run(
            ["git", "var", "GIT_PAGER"], capture_output=True, text=True, check=True,
        ).stdout.rstrip("\n")
    return None if command in {"", "cat"} else command


def history_decoration_option(stdout_isatty: bool) -> str:
    configured = subprocess.run(
        ["git", "config", "--get", "log.decorate"], capture_output=True, text=True,
    )
    if configured.returncode == 1:
        value = "auto"
    else:
        configured.check_returncode()
        value = configured.stdout.strip().lower()

    if value == "auto":
        value = "short" if stdout_isatty else "no"
    elif value in {"true", "yes", "on", "1"}:
        value = "short"
    elif value in {"false", "off", "0"}:
        value = "no"
    return f"--decorate={value}"


def cmd_history(client_config: ClientConfig, repo: str, git_args: list[str], paginate: bool | None = None) -> int:
    validate_history_args(git_args)
    reports = fetch_report_summaries(client_config, repo)
    stdout_isatty = sys.stdout.isatty()
    use_color = stdout_isatty and "NO_COLOR" not in os.environ
    color_arg = "--color=always" if use_color else "--color=never"
    decoration_arg = history_decoration_option(stdout_isatty)
    separator_index = git_args.index("--") if "--" in git_args else len(git_args)
    graph = False
    for argument in git_args[:separator_index]:
        if argument == "--graph":
            graph = True
        elif argument == "--no-graph":
            graph = False
    if "--decorate=auto" in git_args[:separator_index]:
        auto_decoration = "--decorate=short" if stdout_isatty else "--decorate=no"
        git_args = [
            auto_decoration if argument == "--decorate=auto" else argument
            for argument in git_args[:separator_index]
        ] + git_args[separator_index:]
    missing_reports: list[ReportSummary] = []
    if "--all" in git_args[:separator_index]:
        revisions, missing_reports = resolve_history_report_revisions(reports)
        revision_index = next(
            (index for index, argument in enumerate(git_args[:separator_index]) if argument == "--not"),
            separator_index,
        )
        git_args = [*git_args[:revision_index], *revisions, *git_args[revision_index:]]
    result = subprocess.run(
        ["git", "log", "--oneline", color_arg, decoration_arg, *git_args],
        capture_output=True, text=True, check=True,
    )
    output = missing_history_output(missing_reports, use_color, graph)
    history_output = highlight_history(result.stdout, reports, use_color, graph=graph)
    if missing_reports and history_output:
        output += "\n"
    output += history_output
    pager = history_pager_command(paginate, stdout_isatty)
    if pager is None:
        sys.stdout.write(output)
    else:
        pager_env = os.environ.copy()
        pager_env.setdefault("LESS", "FRX")
        pager_env.setdefault("LV", "-c")
        pager_env["GIT_PAGER_IN_USE"] = "true"
        subprocess.run(pager, shell=True, input=output, text=True, env=pager_env, check=True)
    return 0


def cmd_status(client_config: ClientConfig, repo: str, selector: RunSelector) -> int:
    run_log = next(matching_run_logs(iter_entries(client_config, repo, selector), repo, selector), None)
    if run_log is None:
        raise CliError("No matching log found.")
    log_text = client_config.fetch(log_url(client_config, run_log.name))
    report_url = find_report_url_in_log(repo, log_text)
    if report_url is None:
        if datetime.date.fromisoformat(run_log.date) < REPORT_PATH_CUTOFF:
            print("No report (run is too old). Run `uvx nightlies log` to view log details")
        else:
            print("No report. Run `uvx nightlies log` to view log details")
        return 0
    manifest = fetch_manifest(client_config, report_url)
    print(manifest.text())
    return 0


def cmd_open(client_config: ClientConfig, repo: str, selector: RunSelector) -> int:
    run_log = next(matching_run_logs(iter_entries(client_config, repo, selector), repo, selector), None)
    if run_log is None:
        raise CliError("No matching log found.")
    url = urllib.parse.urljoin(client_config.index_url, fetch_published_report(client_config, repo, run_log.name))
    if not webbrowser.open_new(url):
        raise CliError(f"could not open browser for {url}")
    return 0


## Main method and flag handling

def normalize_time(value: str | None) -> str | None:
    if value is None:
        return None
    digits = value.replace(":", "")
    if len(digits) == 6 and digits.isdigit():
        return ":".join([digits[:2], digits[2:4], digits[4:6]])
    return value


def add_run_selector_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("branch", nargs="?", default=None, help="Branch name.")
    parser.add_argument(
        "date",
        nargs="?",
        default=None,
        help="Run date as YYYY, YYYY-MM, or YYYY-MM-DD.",
    )
    parser.add_argument("time", nargs="?", default=None, type=normalize_time, help="Run time as HH:MM:SS or HHMMSS.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Query nightly.cs.washington.edu logs and reports.")
    parser.add_argument("-C", dest="cwd", default=".", help="Change to this directory first.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    setup_parser = subparsers.add_parser("setup", help="Save the nightly URL and credentials.")
    setup_parser.add_argument("url", help="Nightly base URL, such as https://nightly.cs.washington.edu/.")

    sync_parser = subparsers.add_parser("sync", help="Start a sync-with-GitHub dry run from the web UI.")
    sync_parser.add_argument("--wait", action="store_true", help="Wait until the sync finishes.")

    list_parser = subparsers.add_parser("list", help="List published reports for a repo.")
    list_parser.add_argument(
        "--from-date", nargs="*", metavar="DATE_OR_TIME",
        help="Include reports from [YYYY-MM-DD] [HH:MM] onward; omitted date means today.",
    )
    list_parser.add_argument(
        "--to-date", nargs="*", metavar="DATE_OR_TIME",
        help="Include reports through [YYYY-MM-DD] [HH:MM]; omitted date means today.",
    )
    list_parser.add_argument("--branch", help="Only include reports for this branch.")
    list_parser.add_argument("--commit", help="Only include reports for this commit or commit prefix.")

    start_parser = subparsers.add_parser(
        "start",
        help="Start a single repo branch run from the web UI.",
    )
    start_parser.add_argument("--wait", action="store_true", help="Wait until the branch run finishes.")
    start_parser.add_argument("branch", nargs="?", default=None, help="Branch name.")

    log_parser = subparsers.add_parser("log", help="Print a log for a repo branch.")
    log_parser.add_argument("-f", action="store_true", dest="follow", help="Follow the log until it completes.")
    add_run_selector_args(log_parser)

    history_parser = subparsers.add_parser(
        "history",
        help="Show Git history with nightly reports highlighted.",
        description=(
            "Show Git history with nightly reports highlighted.\n"
            "Defaults to `git log --oneline` output."
        ),
        epilog="""\
Git log options:
  Revision arguments and ranges can be given directly. Put pathspecs after `--`.
  Git log traversal, filtering, and ordering options are forwarded, for example
  `--all`, `--first-parent`, `--author`, `--since`, `--grep`, and `--reverse`.
  Graph output is off by default. Pass `--graph` to enable it; `--no-graph`
  disables it. The `--decorate`, `--no-decorate`, and
  `--decorate=short|full|auto|no` options are supported. `--all` also includes
  commits with nightly reports that are not reachable from local refs.

Output markers:
  `+` marks a locally available commit with a nightly report. `?` marks a
  report that exists on the server for a commit whose object is unavailable
  locally. `?` entries appear first, separated from local history by a blank
  line.
  A report count follows the hash only when more than one report is available:
  `[2]` through `[9]`, or `[9+]` for more than nine.

Output-formatting and output-redirection options are not supported because
history controls the output format. Examples include `--format`, `--pretty`,
`--oneline` (provided automatically), `--date`, `--color`, `--line-prefix`,
`--output`, `--decorate-refs`, `--clear-decorations`, `-p`, and `--stat`. `-L`
and `-U` are also unsupported.

Use `--paginate` or `-P, --no-pager` to control the pager.""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    history_parser.add_argument("--paginate", action="store_const", const=True, dest="paginate", help="Use Git's pager.")
    history_parser.add_argument("-P", "--no-pager", action="store_const", const=False, dest="paginate", help="Disable Git's pager.")
    history_parser.set_defaults(paginate=None)

    status_parser = subparsers.add_parser("status", help="Show published report status for a repo branch run.")
    add_run_selector_args(status_parser)

    download_parser = subparsers.add_parser("download", help="Download a published report for a repo branch run.")
    add_run_selector_args(download_parser)

    open_parser = subparsers.add_parser("open", help="Open a published report for a repo branch run in a browser.")
    add_run_selector_args(open_parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, git_args = parser.parse_known_args(argv)
    if git_args and args.command != "history":
        parser.error("unrecognized arguments: " + " ".join(git_args))
    try:
        os.chdir(args.cwd)
        if args.command == "setup":
            return cmd_setup(args.url)
        client_config = load_client_config()
        if args.command == "sync":
            return cmd_sync(client_config, args.wait)
        repo = infer_repo(".")
        if args.command == "history":
            return cmd_history(client_config, repo, git_args, args.paginate)
        if args.command in {"log", "start", "status", "open"} and args.branch is None:
            args.branch = current_branch(".")
        if args.command == "start":
            return cmd_start(client_config, repo, args.branch, args.wait)
        if args.command == "list":
            return cmd_list(client_config, repo, args.from_date, args.to_date, args.branch, args.commit)
        selector = RunSelector(args.branch, args.date, args.time)
        if args.command == "log":
            return cmd_log(client_config, repo, selector, args.follow)
        if args.command == "status":
            return cmd_status(client_config, repo, selector)
        if args.command == "download":
            return cmd_download(client_config, repo, selector)
        if args.command == "open":
            return cmd_open(client_config, repo, selector)
        raise CliError(f"unknown command {args.command}")
    except (MissingClientConfig, InvalidClientConfig) as exc:
        print(f"error: {exc}. Run `cli setup <url>` to fix.", file=sys.stderr)
        return 1
    except (CliError, EOFError, OSError, gzip.BadGzipFile, subprocess.CalledProcessError, urllib.error.URLError) as exc:
        print(f"error: {format_error(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

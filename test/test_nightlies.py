#!/usr/bin/env python3

from __future__ import annotations

import importlib
from pathlib import Path
import configparser
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.parse
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest import mock

# Ensure direct execution (uv run test/test_nightlies.py) resolves project modules from repo root.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nightlies import NightlyRunner
import nightlies
import northflank
import apt
import cli
import config
import runner


def log_name(name: str, url: str | None = None) -> str:
    return name


class FakeRunner:
    def __init__(self, dryrun: bool = False) -> None:
        self.dryrun = dryrun
        self.logs: list[tuple[int, str]] = []
        self.commands: list[list[str]] = []

    def log(self, level: int, message: str) -> None:
        self.logs.append((level, message))

    def exec(self, level: int, cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
        self.commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")


class FakeResponse:
    def __init__(self, data: bytes, status: int = 200) -> None:
        self.data = data
        self.status = status
        self.offset = 0

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = len(self.data) - self.offset
        start = self.offset
        end = min(len(self.data), start + size)
        self.offset = end
        return self.data[start:end]

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        return False


class FakeOpener:
    def __init__(self, responses: dict[str, bytes]) -> None:
        self.responses = responses
        self.requests: list[str] = []

    def open(self, request: str | object) -> FakeResponse:
        if isinstance(request, str):
            url = request
        else:
            url = cast(str, getattr(request, "full_url"))
        self.requests.append(url)
        return FakeResponse(self.responses[url])


class TestApt(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="apt-test-"))
        self.source_list = self.tmpdir / "sources.list"
        self.sources_dir = self.tmpdir / "sources.list.d"
        self.sources_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir)

    def test_add_repositories_skips_existing_ppa(self) -> None:
        (self.sources_dir / "owner-name.list").write_text(
            "deb https://ppa.launchpadcontent.net/owner/name/ubuntu noble main\n"
        )
        runner = FakeRunner()

        with mock.patch.object(apt, "_has_repository", return_value=True):
            failed = apt.add_repositories(cast(NightlyRunner, runner), ["ppa:owner/name"])

        self.assertEqual(failed, [])
        self.assertEqual(runner.commands, [])
        self.assertIn((1, "Apt repository ppa:owner/name already present; skipping"), runner.logs)

    def test_add_repositories_adds_missing_ppa(self) -> None:
        runner = FakeRunner()

        with mock.patch.object(apt, "_has_repository", return_value=False):
            failed = apt.add_repositories(cast(NightlyRunner, runner), ["ppa:owner/name"])

        self.assertEqual(failed, [])
        self.assertEqual(
            runner.commands,
            [["sudo", "add-apt-repository", "--yes", "ppa:owner/name"]],
        )

    def test_has_repository_matches_launchpad_sources(self) -> None:
        (self.source_list).write_text(
            "Types: deb\n"
            "URIs: https://ppa.launchpadcontent.net/owner/name/ubuntu\n"
            "Suites: noble\n"
            "Components: main\n"
        )

        self.assertTrue(apt._has_repository("ppa:owner/name", self.source_list, self.sources_dir))
        self.assertFalse(apt._has_repository("ppa:other/name", self.source_list, self.sources_dir))


class TestNorthflank(unittest.TestCase):
    def test_start_job_posts_runtime_environment(self) -> None:
        response = FakeResponse(b'{"data":{"id":"run-id","runName":"run-name"}}')
        secrets = configparser.ConfigParser()
        secrets["northflank"] = {"token": "secret"}
        job = northflank.Runner(secrets, "project/job")

        with mock.patch.object(northflank.urllib.request, "urlopen", return_value=response) as urlopen:
            result = job.start_job(
                "owner/repo",
                "feature/test",
                "deadbeef",
                timeout="6hr",
                ppa="ppa:owner/name",
                apt="racket",
            )

        self.assertEqual(result, "run-name")
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://api.northflank.com/v1/projects/project/jobs/job/runs",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")
        self.assertEqual(
            json.loads(cast(bytes, request.data)),
            {
                "runtimeEnvironment": {
                    "NIGHTLIES_REPO": "owner/repo",
                    "NIGHTLIES_BRANCH": "feature/test",
                    "NIGHTLIES_COMMIT": "deadbeef",
                    "NIGHTLIES_TIMEOUT": "6hr",
                    "NIGHTLIES_PPA": "ppa:owner/name",
                    "NIGHTLIES_APT": "racket",
                },
            },
        )


class TestCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cli-test-"))
        self.old_cwd = Path.cwd()
        self.env_patch = mock.patch.dict(
            os.environ,
            {"APPDATA": str(self.tmpdir), "HOME": str(self.tmpdir)},
            clear=False,
        )
        self.env_patch.start()
        self.client_env_names = ("NIGHTLIES_URL", "NIGHTLIES_USERNAME", "NIGHTLIES_PASSWORD")
        self.client_env = {name: os.environ.get(name) for name in self.client_env_names}
        for name in self.client_env_names:
            os.environ.pop(name, None)
        os.chdir(self.tmpdir)

    def tearDown(self) -> None:
        os.chdir(self.old_cwd)
        for name, value in self.client_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.env_patch.stop()
        shutil.rmtree(self.tmpdir)

    def client_config(self, base_url: str = "https://nightly.cs.washington.edu/") -> cli.ClientConfig:
        return cli.ClientConfig(base_url, "uwplse", "uwplse")

    def absolute_url(self, client_config: cli.ClientConfig, path: str) -> str:
        return urllib.parse.urljoin(client_config.index_url, path)

    def report_url(self, client_config: cli.ClientConfig, path: str) -> str:
        return urllib.parse.urljoin(client_config.index_url, cli.REPORTS_PATH + path)

    def client_open_patch(self, opener: object) -> Any:
        return mock.patch.object(
            cli.ClientConfig,
            "open",
            autospec=True,
            side_effect=lambda _client_config, request: cast(Any, opener).open(request),
        )

    def fake_curl_run(
        self,
        responses: dict[str, bytes],
    ) -> mock.Mock:
        def run(cmd: list[str], check: bool) -> subprocess.CompletedProcess[bytes]:
            self.assertTrue(check)
            config_path = Path(cmd[cmd.index("--config") + 1])
            lines = [line.strip() for line in config_path.read_text().splitlines() if line.strip()]
            for i in range(0, len(lines), 2):
                url = lines[i].removeprefix('url = "').removesuffix('"')
                output_value = lines[i + 1].removeprefix('output = "').removesuffix('"')
                self.assertNotIn("\\", output_value)
                output = Path(output_value)
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(responses[url])
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        return mock.Mock(side_effect=run)

    def test_cmd_download_fetches_manifest_and_ungzips_files(self) -> None:
        report_name = "1713570000:taylor-order0:deadbeef"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        manifest = {
            "files": [
                {"path": "index.html", "gzip": False},
                {"path": "nightly_info.json", "gzip": False},
                {"path": "results.json.gz", "gzip": True},
            ]
        }
        opener = FakeOpener(
            {
                self.absolute_url(
                    client_config,
                    cli.log_url(client_config, "2026-04-19-123456-1-herbie-taylor-order0.log"),
                ): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
                report_url + "/nightly_info.json": json.dumps(manifest).encode("utf-8"),
                report_url + "/index.html": b"<h1>ok</h1>\n",
                report_url + "/results.json.gz": gzip.compress(b"{\"ok\":true}\n"),
            }
        )
        entry = log_name(
            name="2026-04-19-123456-1-herbie-taylor-order0.log",
            url="/logs/taylor-order0.log",
        )

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch.object(cli.sys, "platform", "win32"),
            mock.patch.object(cli.subprocess, "run", self.fake_curl_run({
                report_url + "/index.html": b"<h1>ok</h1>\n",
                report_url + "/nightly_info.json": json.dumps(manifest).encode("utf-8"),
                report_url + "/results.json.gz": gzip.compress(b"{\"ok\":true}\n"),
            })),
        ):
            rc = cli.cmd_download(
                client_config,
                "herbie",
                cli.RunSelector("taylor-order0", "2026-04-19", "12:34:56"),
            )

        self.assertEqual(rc, 0)
        report_dir = self.tmpdir / report_name.replace(":", "_")
        self.assertEqual((report_dir / "index.html").read_text(), "<h1>ok</h1>\n")
        self.assertEqual(json.loads((report_dir / "nightly_info.json").read_text())["files"][2]["path"], "results.json.gz")
        self.assertEqual((report_dir / "results.json").read_text(), "{\"ok\":true}\n")

    def test_download_report_files_accepts_logical_manifest_paths_for_gzip(self) -> None:
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/1713570001:taylor-order0:feedface")

        with mock.patch.object(cli.subprocess, "run", self.fake_curl_run({
            report_url + "/results.json.gz": gzip.compress(b"{\"ok\":true}\n"),
        })):
            manifest = cli.parse_manifest(json.dumps({"files": [{"path": "results.json", "gzip": True}]}))
            file_count = cli.download_report_files(
                report_url,
                manifest.files,
                self.tmpdir / "downloaded",
                client_config,
            )

        self.assertEqual(file_count, 1)
        self.assertEqual((self.tmpdir / "downloaded" / "results.json").read_text(), "{\"ok\":true}\n")

    def test_cmd_download_reports_curl_failures_cleanly(self) -> None:
        report_name = "1713570002:taylor-order0:badc0de"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        manifest = {"files": [{"path": "results.json", "gzip": False}]}
        entry = log_name(
            name="2026-04-19-123456-1-herbie-taylor-order0.log",
            url="/logs/taylor-order0.log",
        )
        opener = FakeOpener(
            {
                self.absolute_url(client_config, cli.log_url(client_config, entry)): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
                report_url + "/nightly_info.json": json.dumps(manifest).encode("utf-8"),
            }
        )
        error = subprocess.CalledProcessError(22, ["curl", "--fail"])

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "load_client_config", return_value=client_config),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch.object(cli.subprocess, "run", side_effect=error),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["download", "taylor-order0", "2026-04-19", "12:34:56"])

        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "error: curl failed with exit status 22\n")

    def test_list_parser_accepts_optional_report_filters(self) -> None:
        args = cli.build_parser().parse_args([
            "list", "--from-date", "2026-04-20", "09:00", "--to-date", "12:30",
            "--branch", "feature/test", "--commit", "deadbeef",
        ])

        self.assertEqual(args.from_date, ["2026-04-20", "09:00"])
        self.assertEqual(args.to_date, ["12:30"])
        self.assertEqual(args.branch, "feature/test")
        self.assertEqual(args.commit, "deadbeef")
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["list", "feature", "2026-04-20"])

    def test_cmd_list_ands_date_branch_and_commit_filters(self) -> None:
        reports = [
            cli.ReportRecord(int(datetime.datetime(2026, 4, 20, 9, 15).timestamp()), "feature/test", "abcdef01", "", "https://reports/one"),
            cli.ReportRecord(int(datetime.datetime(2026, 4, 20, 8, 59).timestamp()), "feature/test", "abcdef02", "", "https://reports/before"),
            cli.ReportRecord(int(datetime.datetime(2026, 4, 20, 9, 0).timestamp()), "feature/test", "abcdef04", "", "https://reports/start"),
            cli.ReportRecord(int(datetime.datetime(2026, 4, 20, 9, 30).timestamp()), "feature/test", "abcdef05", "", "https://reports/end"),
            cli.ReportRecord(int(datetime.datetime(2026, 4, 20, 9, 20).timestamp()), "main", "abcdef01", "", "https://reports/branch"),
            cli.ReportRecord(int(datetime.datetime(2026, 4, 20, 9, 20).timestamp()), "feature/test", "12345678", "", "https://reports/commit"),
            cli.ReportRecord(int(datetime.datetime(2026, 4, 20, 9, 31).timestamp()), "feature/test", "abcdef03", "", "https://reports/after"),
        ]
        with (
            mock.patch.object(cli, "fetch_report_records", return_value=reports),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.cmd_list(
                self.client_config(), "herbie", ["2026-04-20", "09:00"], ["2026-04-20", "09:30"],
                "feature/test", "abcdef0",
            )

        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout.getvalue(),
            "2026-04-20 09:30 feature/test abcdef05 https://reports/end\n"
            "2026-04-20 09:15 feature/test abcdef01 https://reports/one\n"
            "2026-04-20 09:00 feature/test abcdef04 https://reports/start\n",
        )

    def test_cmd_list_accepts_partial_date_filters(self) -> None:
        entries = [
            log_name(
                name="2026-08-19-123456-1-herbie-taylor-order0.log",
                url="/logs/august.log",
            ),
            log_name(
                name="2026-09-20-123456-1-herbie-taylor-order0.log",
                url="/logs/september.log",
            ),
            log_name(
                name="2027-08-21-123456-1-herbie-taylor-order0.log",
                url="/logs/next-year.log",
            ),
        ]

        with mock.patch.object(
            cli,
            "iter_entries",
            side_effect=lambda *_args: iter(reversed(entries)),
        ):
            for date, expected in (
                ("2026", "2026-08-19 12:34:56 taylor-order0\n2026-09-20 12:34:56 taylor-order0\n"),
                ("2026-08", "2026-08-19 12:34:56 taylor-order0\n"),
            ):
                with mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                    args = cli.build_parser().parse_args(["list", "taylor-order0", date])
                    rc = cli.cmd_list(
                        self.client_config(),
                        "herbie",
                        cli.RunSelector(args.branch, args.date, args.time),
                    )

                self.assertEqual(rc, 0)
                self.assertEqual(stdout.getvalue(), expected)

    def test_cmd_list_branch_lists_all_matching_runs(self) -> None:
        entries = [
            log_name(
                name="2026-04-19-123456-1-herbie-taylor-order0.log",
                url="/logs/taylor-old.log",
            ),
            log_name(
                name="2026-04-20-090832-1-herbie-taylor-order0.log",
                url="/logs/taylor-new.log",
            ),
        ]

        with (
            mock.patch.object(cli, "iter_entries", return_value=iter(reversed(entries))),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.cmd_list(self.client_config(), "herbie", cli.RunSelector("taylor-order0", None, None))

        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout.getvalue(),
            "2026-04-19 12:34:56 taylor-order0\n"
            "2026-04-20 09:08:32 taylor-order0\n",
        )

    def test_main_log_without_branch_defaults_to_current_branch(self) -> None:
        entries = [
            log_name(
                name="2026-04-20-090832-1-herbie-taylor-order0.log",
                url="/logs/taylor-new.log",
            ),
            log_name(
                name="2026-04-19-123456-1-herbie-main.log",
                url="/logs/main.log",
            ),
        ]
        opener = FakeOpener({self.absolute_url(self.client_config(), cli.log_url(self.client_config(), entries[1])): b"main log\n"})

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch", return_value="main"),
            mock.patch.object(cli, "iter_entries", return_value=iter(entries)),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.main(["log"])

        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "main log\n")

    def test_cmd_status_prints_manifest_metadata(self) -> None:
        report_name = "1713570000:taylor-order0:deadbeef"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        manifest = {
            "repo": "herbie",
            "branch": "taylor-order0",
            "branch_filename": "taylor-order0",
            "commit": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            "commit_short": "deadbeef",
            "status": "success",
            "started_at": "2026-04-20T15:00:00Z",
            "finished_at": "2026-04-20T15:04:30Z",
            "duration_seconds": 270.0,
            "duration_human": "4.5m",
            "log": "taylor-order0.log",
            "log_url": "https://nightly.cs.washington.edu/logs/taylor-order0.log",
            "report_url": report_url,
            "image_url": None,
            "files": [
                {"path": "index.html", "gzip": False},
                {"path": "nightly_info.json", "gzip": False},
            ],
        }
        entry = log_name(
            name="2026-04-20-150000-1-herbie-taylor-order0.log",
            url="/logs/taylor-order0.log",
        )
        opener = FakeOpener(
            {
                self.absolute_url(client_config, cli.log_url(client_config, entry)): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
                report_url + "/nightly_info.json": json.dumps(manifest).encode("utf-8"),
            }
        )

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            args = cli.build_parser().parse_args(["status", "taylor-order0", "2026-04-20", "150000"])
            rc = cli.cmd_status(
                client_config,
                "herbie",
                cli.RunSelector(args.branch, args.date, args.time),
            )

        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout.getvalue(),
            "herbie / taylor-order0\n"
            "\n"
            "Status   success\n"
            "Commit   deadbeef\n"
            "Started  2026-04-20 15:00:00 UTC\n"
            "Finished 2026-04-20 15:04:30 UTC\n"
            "Duration 4.5m\n"
            "Files    2\n"
            f"Report   {report_url}\n"
            "Log      https://nightly.cs.washington.edu/logs/taylor-order0.log\n",
        )

    def test_main_status_without_branch_defaults_to_current_branch(self) -> None:
        report_name = "1713570003:feature:decafbad"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        manifest = {
            "repo": "herbie",
            "branch": "feature",
            "status": "success",
            "files": [],
        }
        entry = log_name(
            name="2026-04-21-150000-1-herbie-feature.log",
            url="/logs/feature.log",
        )
        opener = FakeOpener(
            {
                self.absolute_url(client_config, cli.log_url(client_config, entry)): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
                report_url + "/nightly_info.json": json.dumps(manifest).encode("utf-8"),
            }
        )

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "load_client_config", return_value=client_config),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch", return_value="feature"),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.main(["status"])

        self.assertEqual(rc, 0)
        self.assertIn("herbie / feature\n", stdout.getvalue())

    def test_cmd_status_allows_missing_report(self) -> None:
        entry = log_name(
            name="2026-04-20-150000-1-herbie-taylor-order0.log",
            url="/logs/taylor-order0.log",
        )
        opener = FakeOpener({self.absolute_url(self.client_config(), cli.log_url(self.client_config(), entry)): b"still running\n"})

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            args = cli.build_parser().parse_args(["status", "taylor-order0", "2026-04-20", "150000"])
            rc = cli.cmd_status(
                self.client_config(),
                "herbie",
                cli.RunSelector(args.branch, args.date, args.time),
            )

        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "No report. Run `uvx nightlies log` to view log details\n")

    def test_cmd_status_explains_old_missing_report(self) -> None:
        entry = log_name(
            name="2025-08-30-030107-1-herbie-main.log",
            url="/logs/main.log",
        )
        opener = FakeOpener({self.absolute_url(self.client_config(), cli.log_url(self.client_config(), entry)): b"old log\n"})

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            args = cli.build_parser().parse_args(["status", "main", "2025-08-30", "030107"])
            rc = cli.cmd_status(
                self.client_config(),
                "herbie",
                cli.RunSelector(args.branch, args.date, args.time),
            )

        self.assertEqual(rc, 0)
        self.assertEqual(
            stdout.getvalue(),
            "No report (run is too old). Run `uvx nightlies log` to view log details\n",
        )

    def test_cmd_open_opens_published_report(self) -> None:
        report_name = "1713625200:taylor-order0:deadbeef"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        entry = log_name(
            name="2026-04-20-150000-1-herbie-taylor-order0.log",
            url="/logs/taylor-order0.log",
        )
        opener = FakeOpener(
            {
                self.absolute_url(client_config, cli.log_url(client_config, entry)): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
            }
        )

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch.object(cli.webbrowser, "open_new", return_value=True) as open_new,
        ):
            rc = cli.cmd_open(
                client_config,
                "herbie",
                cli.RunSelector("taylor-order0", "2026-04-20", "15:00:00"),
            )

        self.assertEqual(rc, 0)
        open_new.assert_called_once_with(report_url)

    def test_main_open_without_branch_defaults_to_current_branch(self) -> None:
        report_name = "1713570003:feature:decafbad"
        client_config = self.client_config()
        report_url = self.report_url(client_config, "herbie/" + report_name)
        entry = log_name(
            name="2026-04-21-150000-1-herbie-feature.log",
            url="/logs/feature.log",
        )
        opener = FakeOpener(
            {
                self.absolute_url(client_config, cli.log_url(client_config, entry)): (
                    "Publishing report directory /tmp/report to "
                    f"/srv/reports/herbie/{report_name}\n"
                ).encode("utf-8"),
            }
        )

        with (
            self.client_open_patch(opener),
            mock.patch.object(cli, "load_client_config", return_value=client_config),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch", return_value="feature"),
            mock.patch.object(cli, "iter_entries", return_value=iter([entry])),
            mock.patch.object(cli.webbrowser, "open_new", return_value=True) as open_new,
        ):
            rc = cli.main(["open"])

        self.assertEqual(rc, 0)
        open_new.assert_called_once_with(report_url)


    def test_cmd_setup_saves_client_config(self) -> None:
        state = cli.IndexState(False, [cli.StartTarget("herbie", "main", False)])

        with (
            mock.patch("builtins.input", return_value="alice"),
            mock.patch.object(cli.getpass, "getpass", return_value="secret"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": state.sync_disabled,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.cmd_setup("https://nightlies.example")

        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), f"Saved CLI config to {cli.client_state_path()}\n")
        self.assertEqual(
            json.loads(cli.client_state_path().read_text()),
            {
                "nightly_url": "https://nightlies.example",
                "username": "alice",
                "password": "secret",
            },
        )
        self.assertEqual(cli.load_client_config(), cli.ClientConfig("https://nightlies.example", "alice", "secret"))

    def test_load_client_config_uses_environment_variables(self) -> None:
        cli.save_client_config(cli.ClientConfig("https://saved.example", "saved-user", "saved-pass"))

        with mock.patch.dict(
            os.environ,
            {
                "NIGHTLIES_URL": "https://env.example",
                "NIGHTLIES_USERNAME": "env-user",
                "NIGHTLIES_PASSWORD": "env-pass",
            },
        ):
            self.assertEqual(
                cli.load_client_config(),
                cli.ClientConfig("https://env.example", "env-user", "env-pass"),
            )

    def test_load_client_config_rejects_incomplete_environment_variables(self) -> None:
        with mock.patch.dict(os.environ, {"NIGHTLIES_URL": "https://env.example"}):
            with self.assertRaisesRegex(
                cli.InvalidClientConfig,
                "environment configuration requires NIGHTLIES_URL",
            ):
                cli.load_client_config()

    def test_cmd_setup_refuses_page_without_nightly_controls(self) -> None:
        state = cli.IndexState(False, [])

        with (
            mock.patch("builtins.input", return_value="alice"),
            mock.patch.object(cli.getpass, "getpass", return_value="secret"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": state.sync_disabled,
                "start_targets": [],
            }),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["setup", "https://nightlies.example"])

        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "error: could not find nightly controls at https://nightlies.example\n")
        self.assertFalse(cli.client_state_path().exists())

    def test_main_requires_setup_before_other_commands(self) -> None:
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            rc = cli.main(["list"])

        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "error: client is not configured. Run `cli setup <url>` to fix.\n")

    def test_main_history_forwards_revision_and_all_options(self) -> None:
        result = subprocess.CompletedProcess(["git", "log"], 0, stdout="* abcdef1 report\n", stderr="")
        report_commit = "abcdef12" + "0" * 32
        checked_commit = subprocess.CompletedProcess(
            ["git", "cat-file"], 0, stdout=f"{report_commit} commit\n", stderr="",
        )
        config_missing = subprocess.CompletedProcess(
            ["git", "config", "--get", "log.decorate"], 1, stdout="", stderr="",
        )
        with (
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "fetch_report_summaries", return_value=[
                cli.ReportSummary("abcdef12", 1, "https://nightly.cs.washington.edu/reports/herbie/latest/")
            ]),
            mock.patch.object(cli.subprocess, "run", side_effect=[config_missing, checked_commit, result]) as run,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.main(["history", "--graph", "--all", "main~2..main", "--first-parent"])

        self.assertEqual(rc, 0)
        self.assertIn("--all", run.call_args.args[0])
        self.assertIn("--graph", run.call_args.args[0])
        self.assertIn("main~2..main", run.call_args.args[0])
        self.assertIn(report_commit, run.call_args.args[0])
        self.assertEqual(stdout.getvalue(), "+ abcdef1 report\n")

    def test_main_list_without_branch_does_not_default_to_current_branch(self) -> None:
        entries = [
            log_name(
                name="2026-04-19-123456-1-herbie-main.log",
                url="/logs/main.log",
            ),
            log_name(
                name="2026-04-20-090832-1-herbie-feature.log",
                url="/logs/feature.log",
            ),
        ]

        with (
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch") as current_branch,
            mock.patch.object(cli, "iter_entries", return_value=iter(reversed(entries))),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.main(["list"])

        self.assertEqual(rc, 0)
        current_branch.assert_not_called()
        self.assertEqual(
            stdout.getvalue(),
            "2026-04-19 12:34:56 main\n"
            "2026-04-20 09:08:32 feature\n",
        )

    def test_parse_log_entries_reads_api_response(self) -> None:
        entries = cli.parse_log_entries({
            "logs": [{
                "name": "2026-04-20-090832-1-herbie-main.log",
                "url": "/logs/2026-04-20-090832-1-herbie-main.log",
            }],
        })

        self.assertEqual(entries, ["2026-04-20-090832-1-herbie-main.log"])

    def test_fetch_report_summaries_counts_reports_and_uses_latest_timestamp(self) -> None:
        client = self.client_config()
        payload = {"reports": [
            {"commit": "a" * 40, "directory": f"1713570003:feature:{'a' * 8}"},
            {"commit": "a" * 8, "directory": f"1713570001:main:{'a' * 8}"},
            {"commit": "a" * 40, "directory": f"1713570002:main:{'a' * 8}"},
            {"commit": "feedface", "directory": "1713570002:main:feedface"},
        ]}
        with mock.patch.object(cli.ClientConfig, "fetch_json", return_value=payload) as fetch:
            self.assertEqual(cli.fetch_report_summaries(client, "mach-6"), [
                cli.ReportSummary(
                    "a" * 8,
                    3,
                    "https://nightly.cs.washington.edu/reports/mach-6/"
                    "1713570003%3Afeature%3Aaaaaaaaa/",
                ),
                cli.ReportSummary(
                    "feedface",
                    1,
                    "https://nightly.cs.washington.edu/reports/mach-6/"
                    "1713570002%3Amain%3Afeedface/",
                ),
            ])
        fetch.assert_called_once_with("/api/reports?repo=mach-6")
        with self.assertRaisesRegex(cli.CliError, "invalid report response"):
            cli.parse_report_entries({"reports": [{"commit": "not-a-commit", "directory": "bad"}]}, client, "mach-6")

    def test_fetch_report_summaries_falls_back_to_directory_index_on_404(self) -> None:
        client = self.client_config()
        not_found = urllib.error.HTTPError("/api/reports", 404, "Not Found", hdrs=None, fp=None)
        listing = (
            '<a href="../">../</a>'
            '<a href="1713570001%3Amain%3Aabcdef12/">main</a>'
            '<a href="1713570002%3Afeature_2ftest%3A12345678/">feature</a>'
            '<a href="1713570003%3Amain%3Aabcdef12/">duplicate</a>'
            '<a href="nightly_info.json">file</a>'
        )
        with (
            mock.patch.object(cli.ClientConfig, "fetch_json", side_effect=not_found),
            mock.patch.object(cli.ClientConfig, "fetch", return_value=listing) as fetch,
        ):
            self.assertEqual(cli.fetch_report_summaries(client, "mach-6"), [
                cli.ReportSummary(
                    "12345678",
                    1,
                    "https://nightly.cs.washington.edu/reports/mach-6/"
                    "1713570002%3Afeature_2ftest%3A12345678/",
                ),
                cli.ReportSummary(
                    "abcdef12",
                    2,
                    "https://nightly.cs.washington.edu/reports/mach-6/"
                    "1713570003%3Amain%3Aabcdef12/",
                ),
            ])
        fetch.assert_called_once_with("/reports/mach-6/")

        legacy_listing = '<a href="1713570004%3Amain%3Afeedface/">latest</a>'
        with (
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={"commits": ["feedface"]}),
            mock.patch.object(cli.ClientConfig, "fetch", return_value=legacy_listing) as fetch,
        ):
            self.assertEqual(cli.fetch_report_summaries(client, "mach-6"), [
                cli.ReportSummary(
                    "feedface",
                    1,
                    "https://nightly.cs.washington.edu/reports/mach-6/"
                    "1713570004%3Amain%3Afeedface/",
                ),
            ])
        fetch.assert_called_once_with("/reports/mach-6/")

        server_error = urllib.error.HTTPError("/api/reports", 500, "Internal Server Error", hdrs=None, fp=None)
        with (
            mock.patch.object(cli.ClientConfig, "fetch_json", side_effect=server_error),
            mock.patch.object(cli.ClientConfig, "fetch") as fetch,
            self.assertRaises(urllib.error.HTTPError),
        ):
            cli.fetch_report_summaries(client, "mach-6")
        fetch.assert_not_called()

    def test_highlight_history_marks_and_links_report_commits(self) -> None:
        url = "https://nightly.cs.washington.edu/reports/mach-6/latest/"
        output = "* abcdef1 with report\n| * 1234567 without\n|/\n"
        styled = (
            "\x1b[1;32m+\x1b[0m \x1b]8;;" + url + "\x1b\\"
            "\x1b[1;4mabcdef1 \x1b[32m[2]\x1b[39m with report\x1b[0m\x1b]8;;\x1b\\\n"
            "| * 1234567 without\n|/\n"
        )

        reports = [cli.ReportSummary("abcdef12", 2, url)]
        self.assertEqual(cli.highlight_history(output, reports, True, graph=True), styled)
        self.assertEqual(
            cli.highlight_history(
                "* abcd short hash\n", [cli.ReportSummary("abcdef12", 1, url)], False, graph=True,
            ),
            "+ abcd short hash\n",
        )
        self.assertEqual(
            cli.highlight_history("* abcdef1 (HEAD -> main) report\n", reports, False, graph=True),
            "+ abcdef1 [2] (HEAD -> main) report\n",
        )
        colored = "\x1b[31m* \x1b[m\x1b[33mabcdef1\x1b[m with report\n"
        colored_styled = cli.highlight_history(colored, reports, True, graph=True)
        visible = re.sub(r"\x1b\]8;;.*?\x1b\\", "", colored_styled)
        visible = cli.ANSI_ESCAPE_RE.sub("", visible)
        self.assertEqual(visible, "+ abcdef1 [2] with report\n")
        self.assertIn("\x1b[m\x1b[1;4m", colored_styled)
        self.assertIn(
            "\x1b[1;32m+\x1b[0m \x1b[m\x1b[33m\x1b]8;;" + url
            + "\x1b\\\x1b[1;4mabcdef1",
            colored_styled,
        )

    def test_highlight_history_marks_and_links_plain_oneline_commits(self) -> None:
        url = "https://nightly.example/latest/"
        output = "abcdef1 (HEAD -> main) report\n1234567 no report\n"
        styled = cli.highlight_history(
            output, [cli.ReportSummary("abcdef12", 2, url)], True, graph=False,
        )

        visible = re.sub(r"\x1b\]8;;.*?\x1b\\", "", styled)
        visible = cli.ANSI_ESCAPE_RE.sub("", visible)
        self.assertEqual(visible, "+ abcdef1 [2] (HEAD -> main) report\n  1234567 no report\n")
        self.assertIn(
            "\x1b[1;32m+\x1b[0m \x1b]8;;" + url + "\x1b\\\x1b[1;4mabcdef1",
            styled,
        )
        self.assertEqual(
            cli.highlight_history("1234567 no report\n", [], False),
            "  1234567 no report\n",
        )
        self.assertEqual(
            cli.highlight_history(
                "abcdef1 (2) branch named 2\n", [cli.ReportSummary("abcdef12", 2, url)], False,
            ),
            "+ abcdef1 [2] (2) branch named 2\n",
        )

    def test_highlight_history_caps_displayed_report_count(self) -> None:
        reports = [
            cli.ReportSummary("aaaaaaa1", 2, "https://nightly.example/2/"),
            cli.ReportSummary("bbbbbbb1", 9, "https://nightly.example/9/"),
            cli.ReportSummary("ccccccc1", 10, "https://nightly.example/10/"),
        ]
        output = "* aaaaaaa two\n* bbbbbbb nine\n* ccccccc many\n"
        self.assertEqual(
            cli.highlight_history(output, reports, False, graph=True),
            "+ aaaaaaa [2] two\n+ bbbbbbb [9] nine\n+ ccccccc [9+] many\n",
        )

    def test_highlight_history_restores_ref_color_after_report_count(self) -> None:
        report = cli.ReportSummary("abcdef12", 2, "https://nightly.example/latest/")
        for graph in (False, True):
            with self.subTest(graph=graph):
                graph_prefix = "* " if graph else ""
                output = (
                    f"{graph_prefix}\x1b[33mabcdef1\x1b[m\x1b[33m (origin/ref)\x1b[m message\n"
                )
                styled = cli.highlight_history(output, [report], True, graph=graph)
                self.assertIn("\x1b[39m\x1b[33m (origin/ref)", styled)

    def test_validate_history_args_allows_walk_options_only(self) -> None:
        cli.validate_history_args([
            "--decorate", "--decorate=short", "--decorate=full", "--decorate=auto", "--no-decorate",
            "--graph", "--no-graph", "--all", "--first-parent", "--reverse", "HEAD~3..HEAD",
            "--", "src/main.py",
        ])
        for args in (
            ["--format=raw"], ["--output", "log.txt"], ["--decorate-refs=refs/heads/*"],
            ["-p"], ["-L:main:file.py"],
        ):
            with self.subTest(args=args), self.assertRaises(cli.CliError):
                cli.validate_history_args(list(args))

    def test_cmd_history_forwards_git_walk_args(self) -> None:
        client = self.client_config()
        output = "abcdef1 has report\n1234567 no report\n"
        result = subprocess.CompletedProcess(["git", "log"], 0, stdout=output, stderr="")
        report_commit = "abcdef12" + "0" * 32
        checked_commit = subprocess.CompletedProcess(
            ["git", "cat-file"], 0, stdout=f"{report_commit} commit\n", stderr="",
        )
        config_missing = subprocess.CompletedProcess(
            ["git", "config", "--get", "log.decorate"], 1, stdout="", stderr="",
        )
        with (
            mock.patch.object(cli, "fetch_report_summaries", return_value=[
                cli.ReportSummary("abcdef12", 1, "https://nightly.example/latest/")
            ]),
            mock.patch.object(cli.subprocess, "run", side_effect=[config_missing, checked_commit, result]) as run,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(
                cli.cmd_history(
                    client,
                    "herbie",
                    [
                        "--all", "HEAD~2..HEAD", "--first-parent", "--decorate=auto", "--decorate=full",
                        "--not", "refs/heads/excluded", "--", "src/main.py",
                    ],
                ),
                0,
            )
        self.assertEqual(run.call_args.args[0], [
            "git", "log", "--oneline", "--color=never", "--decorate=no", "--all",
            "HEAD~2..HEAD", "--first-parent", "--decorate=no", "--decorate=full", report_commit,
            "--not", "refs/heads/excluded", "--", "src/main.py",
        ])
        self.assertEqual(stdout.getvalue(), "+ abcdef1 has report\n  1234567 no report\n")

    def test_history_decoration_option_respects_tty_and_git_config(self) -> None:
        cases = (
            (None, True, "--decorate=short"),
            (None, False, "--decorate=no"),
            ("auto", True, "--decorate=short"),
            ("full", False, "--decorate=full"),
            ("no", True, "--decorate=no"),
            ("true", False, "--decorate=short"),
        )
        for configured, stdout_isatty, expected in cases:
            with self.subTest(configured=configured, stdout_isatty=stdout_isatty):
                result = subprocess.CompletedProcess(
                    ["git", "config", "--get", "log.decorate"],
                    1 if configured is None else 0,
                    stdout="" if configured is None else configured + "\n",
                    stderr="",
                )
                with mock.patch.object(cli.subprocess, "run", return_value=result):
                    self.assertEqual(cli.history_decoration_option(stdout_isatty), expected)

    def test_history_help_documents_git_options(self) -> None:
        with mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            with self.assertRaises(SystemExit) as raised:
                cli.build_parser().parse_args(["history", "--help"])

        self.assertEqual(raised.exception.code, 0)
        help_text = " ".join(stdout.getvalue().split())
        for documented in (
            "git log --oneline", "Revision arguments and ranges can be given directly",
            "Put pathspecs after `--`", "--first-parent", "--since",
            "--graph", "--no-graph", "--decorate=short|full|auto|no", "--all", "--format",
            "--output", "--decorate-refs", "-L", "--paginate", "Output markers:",
            "locally available commit with a nightly report", "report that exists on the server",
            "object is unavailable locally", "appear first", "blank line",
            "more than one report", "[9+]", "more than nine",
        ):
            with self.subTest(documented=documented):
                self.assertIn(documented, help_text)

    def test_history_pager_options_parse_after_subcommand(self) -> None:
        cases = (
            (["--paginate"], True),
            (["--no-pager"], False),
            (["--paginate", "--no-pager"], False),
            (["--no-pager", "--paginate"], True),
        )
        for flags, expected in cases:
            with self.subTest(flags=flags):
                args, git_args = cli.build_parser().parse_known_args(["history", *flags, "--all"])
                self.assertIs(args.paginate, expected)
                self.assertEqual(git_args, ["--all"])

    def test_history_pager_settings_and_environment_override(self) -> None:
        with mock.patch.dict(os.environ, {
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "pager.log",
            "GIT_CONFIG_VALUE_0": "false", "GIT_PAGER": "configured-pager",
        }):
            self.assertIsNone(cli.history_pager_command(None, True))
            self.assertEqual(cli.history_pager_command(True, True), "configured-pager")
            self.assertIsNone(cli.history_pager_command(False, True))
            self.assertIsNone(cli.history_pager_command(True, False))

    def test_cmd_history_sends_output_to_selected_pager(self) -> None:
        client = self.client_config()
        output = "abcdef1 has report\n"
        git_result = subprocess.CompletedProcess(["git", "log"], 0, stdout=output, stderr="")
        config_missing = subprocess.CompletedProcess(
            ["git", "config", "--get", "log.decorate"], 1, stdout="", stderr="",
        )
        pager_result = subprocess.CompletedProcess(["test-pager"], 0, stdout="", stderr="")
        with (
            mock.patch.object(cli, "fetch_report_summaries", return_value=[
                cli.ReportSummary("abcdef12", 1, "https://nightly.example/latest/")
            ]),
            mock.patch.object(cli, "history_pager_command", return_value="test-pager"),
            mock.patch.object(cli.subprocess, "run", side_effect=[config_missing, git_result, pager_result]) as run,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(cli.cmd_history(client, "herbie", [], paginate=True), 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(run.call_args_list[1].args[0][:3], ["git", "log", "--oneline"])
        self.assertNotIn("--graph", run.call_args_list[1].args[0])
        self.assertEqual(run.call_args_list[2].kwargs["input"], "+ abcdef1 has report\n")

    def test_cmd_history_formats_missing_reports_before_present_history(self) -> None:
        client = self.client_config()
        missing_commit = "12345678" + "9" * 32
        missing_url = "https://nightly.example/reports/herbie/missing/latest/"
        missing_report = cli.ReportSummary(missing_commit, 3, missing_url)
        logged = subprocess.CompletedProcess(
            ["git", "log"], 0, stdout="abcdef1 present history\n", stderr="",
        )

        class TTYBuffer(io.StringIO):
            def isatty(self) -> bool:
                return True

        stdout = TTYBuffer()
        with (
            mock.patch.object(cli, "fetch_report_summaries", return_value=[missing_report]),
            mock.patch.object(cli, "resolve_history_report_revisions", return_value=([], [missing_report])),
            mock.patch.object(cli, "history_decoration_option", return_value="--decorate=short"),
            mock.patch.object(cli.subprocess, "run", return_value=logged) as run,
            mock.patch.object(cli, "history_pager_command", return_value=None),
            mock.patch("sys.stdout", stdout),
            mock.patch.dict(os.environ),
        ):
            os.environ.pop("NO_COLOR", None)
            self.assertEqual(
                cli.cmd_history(client, "herbie", ["--all", "--decorate=auto"], paginate=False),
                0,
            )

        self.assertEqual(run.call_args.args[0], [
            "git", "log", "--oneline", "--color=always", "--decorate=short",
            "--all", "--decorate=short",
        ])
        self.assertIn(cli.OSC8_OPEN + missing_url + "\x1b\\", stdout.getvalue())
        self.assertIn("\x1b[1;38;5;208m?\x1b[0m", stdout.getvalue())
        visible = re.sub(r"\x1b\]8;;.*?\x1b\\", "", stdout.getvalue())
        visible = cli.ANSI_ESCAPE_RE.sub("", visible)
        self.assertEqual(
            visible,
            f"? {missing_commit} [3]\n\n  abcdef1 present history\n",
        )

    def test_log_url_is_derived_when_api_returns_names_only(self) -> None:
        self.assertEqual(
            cli.log_url(self.client_config(), "run space.log"),
            "https://nightly.cs.washington.edu/logs/run%20space.log",
        )

    def test_iter_entries_fetches_log_api(self) -> None:
        client_config = self.client_config()
        payload = json.dumps({"logs": [{"name": "run.log", "url": "/logs/run.log"}]}).encode()
        logs_url = self.absolute_url(
            client_config,
            cli.API_LOGS_PATH + "?repo=herbie&branch=main&date=2026-04-20&time=09%3A08%3A32&limit=10",
        )
        opener = FakeOpener({logs_url: payload})

        with self.client_open_patch(opener):
            self.assertEqual(list(cli.iter_entries(
                client_config,
                "herbie",
                cli.RunSelector("main", "2026-04-20", "09:08:32"),
            )), ["run.log"])

        self.assertEqual(opener.requests, [logs_url])

    def test_infer_repo_returns_short_github_repo_name(self) -> None:
        result = subprocess.CompletedProcess(
            ["git", "-C", ".", "remote", "-v"],
            0,
            stdout="origin\tgit@github.com:uwplse/herbie.git (fetch)\n",
        )

        with mock.patch.object(cli.subprocess, "run", return_value=result):
            self.assertEqual(cli.infer_repo("."), "herbie")

    def test_parse_control_state_reads_api_response(self) -> None:
        state = cli.parse_control_state({
            "sync_disabled": True,
            "start_targets": [
                {"repo": "herbie", "branch": "main", "disabled": False},
                {"repo": "ruler", "branch": "feature/test", "disabled": True},
            ],
        })

        self.assertTrue(state.sync_disabled)
        self.assertEqual(
            state.start_targets,
            [
                cli.StartTarget("herbie", "main", False),
                cli.StartTarget("ruler", "feature/test", True),
            ],
        )
        self.assertIsNone(state.running_jobs)

    def test_parse_control_state_reads_queue_and_running_job_state(self) -> None:
        state = cli.parse_control_state({
            "sync_disabled": False,
            "start_targets": [
                {"repo": "herbie", "branch": "feature/test", "disabled": True, "queued": True},
            ],
            "running_jobs": [
                {"repo": "ruler", "branch": "main", "log": "nightly.log"},
            ],
        })

        self.assertEqual(state.start_targets, [cli.StartTarget("herbie", "feature/test", True, True)])
        self.assertEqual(state.running_jobs, [cli.RunningJob("ruler", "main", "nightly.log")])

    def test_parse_running_jobs_reads_branch_status_rows(self) -> None:
        jobs = cli.parse_running_jobs("""
            <tr>
              <td><form action="/logs/coordinator.log"><button>Log</button></form>
              <td>Nightly running on PID <kbd>123</kbd>
            <tr>
              <td><form action="/logs/job%20one.log"><button>Log</button></form>
              <td>Running <kbd>feature/test</kbd> on <kbd>herbie</kbd>
                  as job <kbd>42</kbd>
            <tr>
              <td><form action="/logs/job-two.log"><button>Log</button></form>
              <td>Running <kbd>fix&lt;parser&gt;</kbd> on <kbd>ruler</kbd>
                  as job <kbd>43</kbd>
        """)

        self.assertEqual(
            jobs,
            [
                cli.RunningJob("herbie", "feature/test", "job one.log"),
                cli.RunningJob("ruler", "fix<parser>", "job-two.log"),
            ],
        )

    def test_wait_for_started_job_reports_queue_then_waits_until_running(self) -> None:
        waiting = {
            "sync_disabled": False,
            "start_targets": [{
                "repo": "herbie", "branch": "feature/test", "disabled": True, "queued": True,
            }],
            "running_jobs": [{"repo": "ruler", "branch": "main", "log": "main.log"}],
        }
        running = {
            "sync_disabled": False,
            "start_targets": [{
                "repo": "herbie", "branch": "feature/test", "disabled": True, "queued": True,
            }],
            "running_jobs": [
                {"repo": "ruler", "branch": "main", "log": "main.log"},
                {"repo": "herbie", "branch": "feature/test", "log": "run.log"},
            ],
        }
        with (
            mock.patch.object(cli.ClientConfig, "fetch_json", side_effect=[waiting, running]),
            mock.patch.object(cli.time, "sleep") as sleep,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            job = cli.wait_for_started_job(self.client_config(), "herbie", "feature/test", wait=True)

        self.assertEqual(job, cli.RunningJob("herbie", "feature/test", "run.log"))
        sleep.assert_called_once_with(cli.SYNC_POLL_INTERVAL)
        self.assertEqual(
            stdout.getvalue(),
            "Your nightly for 'herbie' branch 'feature/test' is queued behind 1 other running nightly job: "
            "'ruler' branch 'main'. Waiting for it to complete.\n",
        )

    def test_reject_queued_job_reports_previous_matching_run(self) -> None:
        running = """
            <tr><td><form action="/logs/run.log"></form>
            <td>Running <kbd>feature/test</kbd> on <kbd>herbie</kbd>
        """
        with mock.patch.object(cli.ClientConfig, "fetch", return_value=running):
            with self.assertRaisesRegex(cli.CliError, "previous run .* is still running"):
                cli.reject_queued_job(self.client_config(), "herbie", "feature/test")

    def test_reject_queued_job_reports_other_running_branch(self) -> None:
        running = """
            <tr><td><form action="/logs/main.log"></form>
            <td>Running <kbd>main</kbd> on <kbd>ruler</kbd>
        """
        with mock.patch.object(cli.ClientConfig, "fetch", return_value=running):
            with self.assertRaisesRegex(
                cli.CliError,
                "already queued; branch 'main' on repo 'ruler' is running and must complete first",
            ):
                cli.reject_queued_job(self.client_config(), "herbie", "feature/test")

    def test_reject_queued_job_reports_pending_branch(self) -> None:
        with mock.patch.object(cli.ClientConfig, "fetch", return_value=""):
            with self.assertRaisesRegex(cli.CliError, "already queued but has not started"):
                cli.reject_queued_job(self.client_config(), "herbie", "feature/test")

    def test_wait_for_job_completion_polls_past_finish_timeout(self) -> None:
        disabled = iter([True, False])
        with (
            mock.patch.object(
                cli.ClientConfig,
                "fetch_json",
                side_effect=lambda *_args: {
                    "sync_disabled": False,
                    "start_targets": [{"repo": "herbie", "branch": "feature/test", "disabled": next(disabled)}],
                },
            ),
            mock.patch.object(cli.time, "monotonic", side_effect=[0, 24 * 60 * 60 + 1]),
            mock.patch.object(cli.time, "sleep") as sleep,
        ):
            cli.wait_for_job_completion(self.client_config(), "herbie", "feature/test")

        sleep.assert_called_once_with(cli.SYNC_POLL_INTERVAL)

    def test_require_successful_job_checks_exact_log_manifest(self) -> None:
        job = cli.RunningJob("herbie", "feature/test", "exact.log")
        with (
            mock.patch.object(cli, "fetch_published_report", return_value="/reports/run") as report,
            mock.patch.object(cli, "fetch_manifest", return_value=SimpleNamespace(status="success")) as manifest,
        ):
            cli.require_successful_job(self.client_config(), job)

        report.assert_called_once_with(self.client_config(), "herbie", "exact.log")
        manifest.assert_called_once_with(self.client_config(), "/reports/run")

    def test_require_successful_job_rejects_missing_manifest(self) -> None:
        not_found = urllib.error.HTTPError("manifest", 404, "Not Found", hdrs=None, fp=None)
        with (
            mock.patch.object(cli, "fetch_published_report", return_value="/reports/run"),
            mock.patch.object(cli, "fetch_manifest", side_effect=not_found),
        ):
            with self.assertRaisesRegex(cli.CliError, "did not publish nightly_info.json"):
                cli.require_successful_job(self.client_config(), cli.RunningJob("herbie", "main", "run.log"))

    def test_require_successful_job_rejects_failure_status(self) -> None:
        with (
            mock.patch.object(cli, "fetch_published_report", return_value="/reports/run"),
            mock.patch.object(cli, "fetch_manifest", return_value=SimpleNamespace(status="failure")),
        ):
            with self.assertRaisesRegex(cli.CliError, "finished with status 'failure'"):
                cli.require_successful_job(self.client_config(), cli.RunningJob("herbie", "main", "run.log"))

    def test_cmd_sync_posts_to_dryrun_endpoint(self) -> None:
        requests: list[urllib.request.Request] = []

        class CapturingOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                requests.append(cast(urllib.request.Request, request))
                return FakeResponse(b"ok")

        with self.client_open_patch(CapturingOpener()):
            rc = cli.cmd_sync(self.client_config())

        self.assertEqual(rc, 0)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.full_url, urllib.parse.urljoin(self.client_config().index_url, cli.SYNC_PATH))
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b"")

    def test_cmd_sync_waits_for_started_sync_to_finish(self) -> None:
        states = iter([False, True, True, False])

        with (
            mock.patch.object(cli.ClientConfig, "post") as post,
            mock.patch.object(
                cli.ClientConfig,
                "fetch_json",
                side_effect=lambda *_args: {"sync_disabled": next(states), "start_targets": []},
            ),
            mock.patch.object(cli.time, "sleep") as sleep,
        ):
            rc = cli.cmd_sync(self.client_config(), wait=True)

        self.assertEqual(rc, 0)
        post.assert_called_once_with(cli.SYNC_PATH, {})
        self.assertEqual(sleep.call_count, 3)

    def test_cmd_sync_wait_rejects_running_sync(self) -> None:
        conflict = urllib.error.HTTPError(
            cli.SYNC_PATH,
            409,
            "Conflict",
            hdrs=None,
            fp=io.BytesIO(b"Nightly sync already running"),
        )

        with (
            mock.patch.object(cli.ClientConfig, "post", side_effect=conflict) as post,
            mock.patch.object(cli.ClientConfig, "fetch_json") as fetch_json,
            mock.patch.object(cli.time, "sleep") as sleep,
        ):
            with self.assertRaisesRegex(
                cli.CliError,
                r"^Nightly sync already running\. It should finish within a minute or two\.$",
            ):
                cli.cmd_sync(self.client_config(), wait=True)

        post.assert_called_once_with(cli.SYNC_PATH, {})
        fetch_json.assert_not_called()
        sleep.assert_not_called()

    def test_cmd_sync_reports_post_race_as_sync_running(self) -> None:
        conflict = urllib.error.HTTPError(
            cli.SYNC_PATH,
            409,
            "Conflict",
            hdrs=None,
            fp=io.BytesIO(b"Nightly sync already running"),
        )

        with mock.patch.object(cli.ClientConfig, "post", side_effect=conflict):
            with self.assertRaisesRegex(
                cli.CliError,
                r"^Nightly sync already running\. It should finish within a minute or two\.$",
            ):
                cli.cmd_sync(self.client_config())

    def test_wait_for_sync_waits_past_start_timeout(self) -> None:
        with (
            mock.patch.object(
                cli.ClientConfig,
                "fetch_json",
                side_effect=[
                    {"sync_disabled": False, "start_targets": []},
                    {"sync_disabled": False, "start_targets": []},
                    {"sync_disabled": True, "start_targets": []},
                    {"sync_disabled": False, "start_targets": []},
                ],
            ) as fetch_json,
            mock.patch.object(cli.time, "monotonic", side_effect=[0, 11]),
            mock.patch.object(cli.time, "sleep") as sleep,
        ):
            cli.wait_for_sync(self.client_config(), started=False)

        self.assertEqual(fetch_json.call_count, 4)
        self.assertEqual(sleep.call_count, 3)

    def test_wait_for_sync_waits_past_finish_timeout(self) -> None:
        with (
            mock.patch.object(
                cli.ClientConfig,
                "fetch_json",
                side_effect=[
                    {"sync_disabled": True, "start_targets": []},
                    {"sync_disabled": True, "start_targets": []},
                    {"sync_disabled": False, "start_targets": []},
                ],
            ) as fetch_json,
            mock.patch.object(cli.time, "monotonic", side_effect=[0, 30 * 60 + 1]),
            mock.patch.object(cli.time, "sleep") as sleep,
        ):
            cli.wait_for_sync(self.client_config(), started=True)

        self.assertEqual(fetch_json.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_cmd_start_posts_server_repo_token(self) -> None:
        requests: list[urllib.request.Request] = []

        class CapturingOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                requests.append(cast(urllib.request.Request, request))
                return FakeResponse(b"ok")

        with (
            self.client_open_patch(CapturingOpener()),
            mock.patch.object(cli.ClientConfig, "fetch_json", side_effect=[
                {
                    "sync_disabled": False,
                    "start_targets": [{
                        "repo": "herbie", "branch": "feature/test", "disabled": False, "queued": False,
                    }],
                    "running_jobs": [],
                },
                {
                    "sync_disabled": False,
                    "start_targets": [{
                        "repo": "herbie", "branch": "feature/test", "disabled": True, "queued": True,
                    }],
                    "running_jobs": [{"repo": "ruler", "branch": "main", "log": "other.log"}],
                },
            ]),
            mock.patch.object(cli.time, "sleep") as sleep,
            mock.patch.object(cli, "wait_for_job_completion") as completed,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.cmd_start(self.client_config(), "herbie", "feature/test")

        self.assertEqual(rc, 0)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.full_url, urllib.parse.urljoin(self.client_config().index_url, cli.START_PATH))
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b"repo=herbie&branch=feature%2Ftest")
        self.assertIn(
            "Your nightly for 'herbie' branch 'feature/test' is queued behind 1 other running nightly job: "
            "'ruler' branch 'main'.\n",
            stdout.getvalue(),
        )
        sleep.assert_not_called()
        completed.assert_not_called()

    def test_cmd_start_waits_for_sync_before_starting(self) -> None:
        conflict = urllib.error.HTTPError(
            cli.START_PATH, 409, "Conflict", hdrs=None,
            fp=io.BytesIO(b"Nightly sync already running"),
        )
        job = cli.RunningJob("herbie", "main", "run.log")
        with (
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": True,
                "start_targets": [{"repo": "herbie", "branch": "main", "disabled": True}],
            }),
            mock.patch.object(cli.ClientConfig, "post", side_effect=[conflict, None]) as post,
            mock.patch.object(cli, "wait_for_sync") as sync,
            mock.patch.object(cli, "wait_for_started_job", return_value=job) as started,
            mock.patch.object(cli, "wait_for_job_completion") as completed,
        ):
            rc = cli.cmd_start(self.client_config(), "herbie", "main")

        self.assertEqual(rc, 0)
        self.assertEqual(post.call_count, 2)
        sync.assert_called_once_with(self.client_config(), started=True)
        started.assert_called_once_with(self.client_config(), "herbie", "main", wait=False)
        completed.assert_not_called()

    def test_cmd_start_wait_runs_full_wait_sequence(self) -> None:
        job = cli.RunningJob("herbie", "feature/test", "exact.log")
        with (
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [{"repo": "herbie", "branch": "feature/test", "disabled": False}],
            }),
            mock.patch.object(cli.ClientConfig, "post") as post,
            mock.patch.object(cli, "wait_for_started_job", return_value=job) as started,
            mock.patch.object(cli, "wait_for_job_completion") as completed,
            mock.patch.object(cli, "require_successful_job") as successful,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            rc = cli.cmd_start(self.client_config(), "herbie", "feature/test", wait=True)

        self.assertEqual(rc, 0)
        post.assert_called_once_with(cli.START_PATH, {"repo": "herbie", "branch": "feature/test"})
        started.assert_called_once_with(self.client_config(), "herbie", "feature/test", wait=True)
        completed.assert_called_once_with(self.client_config(), "herbie", "feature/test")
        successful.assert_called_once_with(self.client_config(), job)
        self.assertIn(
            "Nightly started for 'herbie' branch 'feature/test'; waiting for it to complete...\n",
            stdout.getvalue(),
        )

    def test_start_parser_rejects_removed_wait_for_start_option(self) -> None:
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(SystemExit):
                cli.build_parser().parse_args(["start", "--wait-for-start"])

    def test_cmd_start_wait_retries_after_sync(self) -> None:
        conflict = urllib.error.HTTPError(
            cli.START_PATH, 409, "Conflict", hdrs=None,
            fp=io.BytesIO(b"Nightly sync already running"),
        )
        job = cli.RunningJob("herbie", "main", "run.log")
        with (
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [{"repo": "herbie", "branch": "main", "disabled": False}],
            }),
            mock.patch.object(cli.ClientConfig, "post", side_effect=[conflict, None]) as post,
            mock.patch.object(cli, "wait_for_sync") as sync,
            mock.patch.object(cli, "wait_for_started_job", return_value=job) as started,
            mock.patch.object(cli, "wait_for_job_completion"),
            mock.patch.object(cli, "require_successful_job"),
        ):
            rc = cli.cmd_start(self.client_config(), "herbie", "main", wait=True)

        self.assertEqual(rc, 0)
        self.assertEqual(post.call_count, 2)
        sync.assert_called_once_with(self.client_config(), started=True)
        started.assert_called_once_with(self.client_config(), "herbie", "main", wait=True)

    def test_cmd_start_wait_rejects_already_queued_branch(self) -> None:
        conflict = urllib.error.HTTPError(
            cli.START_PATH, 409, "Conflict", hdrs=None,
            fp=io.BytesIO(b"Job nightly:herbie:feature_2ftest already queued"),
        )
        queued = cli.CliError("A previous run is still running")
        with (
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [{"repo": "herbie", "branch": "feature/test", "disabled": False}],
            }),
            mock.patch.object(cli.ClientConfig, "post", side_effect=conflict),
            mock.patch.object(cli, "reject_queued_job", side_effect=queued) as reject,
        ):
            with self.assertRaisesRegex(cli.CliError, "previous run is still running"):
                cli.cmd_start(self.client_config(), "herbie", "feature/test", wait=True)

        reject.assert_called_once_with(self.client_config(), "herbie", "feature/test")

    def test_cmd_start_refuses_queued_branch(self) -> None:
        state = cli.IndexState(False, [cli.StartTarget("herbie", "feature/test", True)])
        conflict = urllib.error.HTTPError(
            cli.START_PATH, 409, "Conflict", hdrs=None,
            fp=io.BytesIO(b"Job nightly:herbie:feature_2ftest already queued"),
        )
        queued = cli.CliError("Branch feature/test on herbie already queued")

        with (
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
            mock.patch.object(cli.ClientConfig, "post", side_effect=conflict),
            mock.patch.object(cli, "reject_queued_job", side_effect=queued) as reject,
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["start", "feature/test"])

        self.assertEqual(rc, 1)
        self.assertEqual(
            stderr.getvalue(),
            "error: Branch feature/test on herbie already queued\n",
        )
        reject.assert_called_once_with(self.client_config(), "herbie", "feature/test")

    def test_cmd_start_explains_that_sync_may_add_a_missing_branch(self) -> None:
        state = cli.IndexState(False, [cli.StartTarget("herbie", "main", False)])

        with (
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["start", "feature/test"])

        self.assertEqual(rc, 1)
        self.assertEqual(
            stderr.getvalue(),
            "error: branch 'feature/test' is not available for repo 'herbie'; "
            "if you just pushed it to GitHub, run `nightlies sync` and try again\n",
        )

    def test_main_start_without_branch_defaults_to_current_branch(self) -> None:
        requests: list[urllib.request.Request] = []
        job = cli.RunningJob("herbie", "feature/test", "run.log")

        class CapturingOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                requests.append(cast(urllib.request.Request, request))
                return FakeResponse(b"ok")

        state = cli.IndexState(False, [cli.StartTarget("herbie", "feature/test", False)])

        with (
            self.client_open_patch(CapturingOpener()),
            mock.patch.object(cli, "load_client_config", return_value=self.client_config()),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli, "current_branch", return_value="feature/test"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
            mock.patch.object(cli, "wait_for_started_job", return_value=job) as started,
        ):
            rc = cli.main(["start"])

        self.assertEqual(rc, 0)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].data, b"repo=herbie&branch=feature%2Ftest")
        started.assert_called_once_with(self.client_config(), "herbie", "feature/test", wait=False)

    def test_cmd_start_surfaces_http_error_message(self) -> None:
        client_config = self.client_config()

        class ErrorOpener:
            def open(self, request: object) -> FakeResponse:
                assert not isinstance(request, str)
                raise urllib.error.HTTPError(
                    urllib.parse.urljoin(client_config.index_url, cli.START_PATH),
                    404,
                    "Not Found",
                    hdrs=None,
                    fp=io.BytesIO(b"Branch not available on nightly herbie"),
                )

        state = cli.IndexState(False, [cli.StartTarget("herbie", "main", False)])

        with (
            self.client_open_patch(ErrorOpener()),
            mock.patch.object(cli, "load_client_config", return_value=client_config),
            mock.patch.object(cli, "infer_repo", return_value="herbie"),
            mock.patch.object(cli.ClientConfig, "fetch_json", return_value={
                "sync_disabled": False,
                "start_targets": [target.__dict__ for target in state.start_targets],
            }),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            rc = cli.main(["start", "main"])

        self.assertEqual(rc, 1)
        self.assertEqual(stderr.getvalue(), "error: HTTP 404: Branch not available on nightly herbie\n")


class TestNightlyRunnerHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="nr-harness-"))
        self.repos_dir = self.tmpdir / "repos"
        self.logs_dir = self.tmpdir / "logs"
        self.reports_dir = self.tmpdir / "reports"
        self.work_dir = self.tmpdir / "work"
        self.remote_dir = self.tmpdir / "origin.git"
        self.subrepo_dir = self.tmpdir / "subrepo"
        self.config_file = self.tmpdir / "nightlies.conf"
        self.pid_file = self.tmpdir / "running.pid"
        self.old_git_allow_protocol = os.environ.get("GIT_ALLOW_PROTOCOL")
        os.environ["GIT_ALLOW_PROTOCOL"] = "file"

        self.repos_dir.mkdir()
        self.logs_dir.mkdir()
        self.reports_dir.mkdir()

        self.git(["init", "--initial-branch=main", str(self.work_dir)], repo=self.tmpdir)
        self.git(["config", "user.name", "NR Harness"], repo=self.work_dir)
        self.git(["config", "user.email", "nr-harness@example.com"], repo=self.work_dir)
        self.commit(self.work_dir, "README.md", "seed\n", "initial main commit")

        self.git(["init", "--bare", "--initial-branch=main", str(self.remote_dir)], repo=self.tmpdir)
        self.git(["remote", "add", "origin", str(self.remote_dir)], repo=self.work_dir)
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.git(["init", "--initial-branch=main", str(self.subrepo_dir)], repo=self.tmpdir)
        self.git(["config", "user.name", "NR Harness"], repo=self.subrepo_dir)
        self.git(["config", "user.email", "nr-harness@example.com"], repo=self.subrepo_dir)
        self.commit(self.subrepo_dir, "sub.txt", "i am a submodule\n", "initial submodule commit")

    def tearDown(self) -> None:
        if self.old_git_allow_protocol is None:
            os.environ.pop("GIT_ALLOW_PROTOCOL", None)
        else:
            os.environ["GIT_ALLOW_PROTOCOL"] = self.old_git_allow_protocol
        shutil.rmtree(self.tmpdir)

    def with_cwd(self, path: Path) -> tuple[str, Path]:
        old = os.getcwd()
        os.chdir(path)
        return old, path

    def test_nr_dryrun_vanilla(self) -> None:
        first = self.nightly(repo_updates={}, complete=True)
        self.assertEqual(first, ["main"])

        second = self.nightly()
        self.assertEqual(second, [])

        self.create_branch("feature/test", "feature.txt", "v1\n", "initial feature commit")

        third = self.nightly()
        self.assertEqual(third, ["feature/test"])

    def test_nr_dryrun_baseline(self) -> None:
        first = self.nightly(repo_updates={"baseline": "main"}, complete=True)
        self.assertEqual(first, ["main"])

        second = self.nightly()
        self.assertEqual(second, [])

        self.create_branch("feature/test", "feature.txt", "v1\n", "initial feature commit")

        third = self.nightly()
        self.assertEqual(third, ["main", "feature/test"])

    def test_brand_new_repo_creates_checkout_and_worktrees(self) -> None:
        ran = self.nightly(repo_updates={})
        self.assertEqual(ran, ["main"])

        repo_dir = self.repos_dir / "testrepo"
        self.assertTrue((repo_dir / ".checkout").is_dir())
        self.assertTrue((repo_dir / "main").is_dir())
        self.assertFalse((repo_dir / "feature_2ftest").exists())

    def test_adding_new_branch_gets_scheduled(self) -> None:
        first = self.nightly(repo_updates={}, complete=True)
        self.assertEqual(first, ["main"])

        self.create_branch("hotfix/new", "hotfix.txt", "v1\n", "add hotfix branch")

        ran = self.nightly()
        self.assertEqual(ran, ["hotfix/new"])

    def test_deleting_branch_removes_worktree_directory(self) -> None:
        self.create_branch("feature/test", "feature.txt", "v1\n", "initial feature commit")
        self.nightly(repo_updates={}, complete=True)

        repo_dir = self.repos_dir / "testrepo"
        deleted_branch_dir = repo_dir / "feature_2ftest"
        self.assertTrue(deleted_branch_dir.is_dir())

        self.git(["branch", "-D", "feature/test"], repo=self.remote_dir)
        ran = self.nightly()

        self.assertEqual(ran, [])
        self.assertFalse(deleted_branch_dir.exists())

    def test_commits_only_schedule_changed_branches(self) -> None:
        self.create_branch("feature/test", "feature.txt", "v1\n", "initial feature commit")
        self.nightly(repo_updates={}, complete=True)

        self.git(["checkout", "main"], repo=self.work_dir)
        self.commit(self.work_dir, "README.md", "seed\nmain v2\n", "update main")
        self.git(["push", "origin", "main"], repo=self.work_dir)

        ran_main = self.nightly()
        self.assertEqual(ran_main, ["main"])
        self.nightly(complete=True)

        self.git(["checkout", "feature/test"], repo=self.work_dir)
        self.commit(self.work_dir, "feature.txt", "v4\n", "update feature")
        self.git(["push", "origin", "feature/test"], repo=self.work_dir)
        self.git(["checkout", "main"], repo=self.work_dir)

        ran_feature = self.nightly()
        self.assertEqual(ran_feature, ["feature/test"])

    def test_runner_publishes_reports(self) -> None:
        self.makefile(
            "add report-producing nightly target",
            ["printf '<h1>ok</h1>\\n' > report/index.html"],
        )
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(
            repo_updates={"branches": "main", "report": "report"},
            complete=True,
        )
        result = self.run_runner("main", "publish-report.log")
        report_dir = self.published_report(result)
        published = report_dir / "index.html"
        self.assertTrue(published.exists())
        self.assertEqual(published.read_text(), "<h1>ok</h1>\n")
        info = json.loads((report_dir / "nightly_info.json").read_text())
        self.assertEqual(info["repo"], "testrepo")
        self.assertEqual(info["branch"], "main")
        self.assertEqual(info["branch_filename"], "main")
        self.assertEqual(info["status"], "success")
        self.assertRegex(info["commit"], r"^[0-9a-f]{40}$")
        self.assertEqual(info["commit_short"], info["commit"][:8])
        self.assertEqual(info["log"], "publish-report.log")
        self.assertEqual(
            info["report_url"],
            "https://nightlies.example/reports/testrepo/" + report_dir.name,
        )
        self.assertEqual(
            info["log_url"],
            "https://nightlies.example/logs/publish-report.log",
        )
        self.assertIsNone(info["image_url"])
        self.assertEqual(
            info["files"],
            [
                {"path": "index.html", "gzip": False},
                {"path": "nightly_info.json", "gzip": False},
            ],
        )
        # Published reports should be moved out of the worktree so later runs start clean.
        self.assertFalse((self.repos_dir / "testrepo" / "main" / "report").exists())

    def test_runner_records_gzipped_files_in_nightly_info(self) -> None:
        self.makefile(
            "add gzipped report-producing nightly target",
            [
                "printf '<h1>ok</h1>\\n' > report/index.html",
                "printf '{\"ok\":true}\\n' > report/results.json",
            ],
        )
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(
            repo_updates={"branches": "main", "report": "report", "gzip": "*.json"},
            complete=True,
        )
        result = self.run_runner("main", "publish-gzip-report.log")
        report_dir = self.published_report(result)
        info = json.loads((report_dir / "nightly_info.json").read_text())

        self.assertEqual(
            info["files"],
            [
                {"path": "index.html", "gzip": False},
                {"path": "nightly_info.json", "gzip": False},
                {"path": "results.json.gz", "gzip": True},
            ],
        )

    def test_runner_handles_invalid_report_destination(self) -> None:
        invalid_reports = self.tmpdir / "reports-file"
        invalid_reports.write_text("not a directory\n")

        self.makefile(
            "add nightly report for invalid destination case",
            ["printf 'broken publish path\\n' > report/index.txt"],
        )
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(
            repo_updates={"branches": "main", "report": "report"},
            default_updates={"reports": str(invalid_reports)},
            complete=True,
        )
        result = self.run_runner("main", "invalid-report.log")
        self.assertIn("Error saving report for `main`", result.stdout)
        self.assertTrue((self.repos_dir / "testrepo" / "main" / "report" / "index.txt").exists())

    def test_runner_publishes_nested_report_directory(self) -> None:
        self.makefile(
            "add nested report-producing nightly target",
            [
                "mkdir -p nested/out/report",
                "printf '<h1>nested</h1>\\n' > nested/out/report/index.html",
            ],
        )
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(
            repo_updates={"branches": "main", "report": "nested/out/report"},
            complete=True,
        )
        result = self.run_runner("main", "publish-nested-report.log")
        report_dir = self.published_report(result)
        published = report_dir / "index.html"
        self.assertTrue(published.exists())
        self.assertEqual(published.read_text(), "<h1>nested</h1>\n")

    def test_runner_tracks_remote_feature_branch_tip(self) -> None:
        self.create_branch(
            "feature/test",
            "Makefile",
            self.makefile_text(["printf '<h1>feature-v1</h1>\\n' > report/index.html"]),
            "feature v1",
        )

        self.nightly(
            repo_updates={"branches": "feature/test", "report": "report"},
            complete=True,
        )
        first = self.run_runner("feature/test", "feature-tip-v1.log")
        first_dir = self.published_report(first)
        self.assertEqual((first_dir / "index.html").read_text(), "<h1>feature-v1</h1>\n")

        self.git(["checkout", "feature/test"], repo=self.work_dir)
        self.commit(
            self.work_dir,
            "Makefile",
            self.makefile_text(["printf '<h1>feature-v2</h1>\\n' > report/index.html"]),
            "feature v2",
        )
        self.git(["push", "origin", "feature/test"], repo=self.work_dir)
        self.git(["checkout", "main"], repo=self.work_dir)

        # Refresh origin refs in the branch worktree before rerunning branch runner.
        self.nightly(repo_updates={"branches": "feature/test", "report": "report"})
        second = self.run_runner("feature/test", "feature-tip-v2.log")
        second_dir = self.published_report(second)
        self.assertEqual((second_dir / "index.html").read_text(), "<h1>feature-v2</h1>\n")

    def test_submodule_regression(self) -> None:
        # Initial NR checkout/worktree setup without submodules.
        self.nightly(repo_updates={"branches": "main"}, complete=True)

        self.git(["checkout", "main"], repo=self.work_dir)
        (self.work_dir / "Makefile").write_text(self.makefile_text(["echo nightly-ok"]))
        self.git(["add", "Makefile"], repo=self.work_dir)
        self.git(
            [
                "-c",
                "protocol.file.allow=always",
                "submodule",
                "add",
                str(self.subrepo_dir),
                "sub1",
            ],
            repo=self.work_dir,
        )
        self.git(["commit", "-m", "add local submodule"], repo=self.work_dir)
        self.git(["push", "origin", "main"], repo=self.work_dir)

        # This mirrors the repro's post-submodule-add fetch path.
        self.assertEqual(self.nightly(), ["main"])

        # This mirrors the repro's reset+submodule-update in a worktree path.
        self.run_runner("main", "submodule-regression.log")

    def test_nightly_clears_transient_runner_state(self) -> None:
        self.write_config(repo_updates={})
        runner = NightlyRunner(str(self.config_file))
        runner.load()
        old_cwd, _ = self.with_cwd(self.tmpdir)
        try:
            runner.run()
        finally:
            os.chdir(old_cwd)
        self.assertNotIn("repo", runner.data)
        self.assertIn("pid", runner.data)
        self.assertIn("log", runner.data)

    def test_nightly_writes_log_under_configured_logs_dir(self) -> None:
        self.nightly(repo_updates={})
        logs = sorted(self.logs_dir.glob("*.log"))
        self.assertGreaterEqual(len(logs), 1)
        self.assertTrue(all(p.parent == self.logs_dir for p in logs))

    def test_clean_removes_unknown_files_but_keeps_branch_metadata(self) -> None:
        self.create_branch("feature/test", "feature.txt", "v1\n", "initial feature commit")
        self.nightly(repo_updates={}, complete=True)
        repo_dir = self.repos_dir / "testrepo"
        junk_dir = repo_dir / "junk-dir"
        junk_file = repo_dir / "junk.txt"
        junk_dir.mkdir()
        junk_file.write_text("junk\n")

        self.nightly(repo_updates={})

        self.assertFalse(junk_dir.exists())
        # Dry-run keeps unknown files but should still remove unknown directories.
        self.assertTrue(junk_file.exists())
        self.assertTrue((repo_dir / "main.json").exists())
        self.assertTrue((repo_dir / "feature_2ftest.json").exists())

    def test_runner_timeout_returns_failure_and_writes_metadata(self) -> None:
        self.makefile(
            "add timeout nightly target",
            [
                "sleep 1",
                "printf '<h1>late</h1>\\n' > report/index.html",
            ],
        )
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(
            repo_updates={"branches": "main", "report": "report", "timeout": "0.1s"},
            complete=True,
        )
        result = self.run_runner("main", "timeout.log", expected_returncode=1)
        self.assertIn("timed out", result.stdout.lower())
        metadata = self.repos_dir / "testrepo" / "main.json"
        self.assertTrue(metadata.exists())
        contents = metadata.read_text()
        self.assertIn('"commit"', contents)
        self.assertIn('"time"', contents)
        report_dir = self.published_report(result)
        self.assertFalse((report_dir / "nightly_info.json").exists())

    def test_runner_writes_metadata_for_successful_run(self) -> None:
        self.makefile("add simple nightly target", ["echo ok"])
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.nightly(repo_updates={"branches": "main"}, complete=True)
        self.run_runner("main", "metadata-success.log")
        metadata = self.repos_dir / "testrepo" / "main.json"
        self.assertTrue(metadata.exists())
        contents = metadata.read_text()
        self.assertIn('"commit"', contents)
        self.assertIn('"time"', contents)

    def test_northflank_runner_clones_and_runs_requested_commit(self) -> None:
        self.makefile(
            "add successful nightly target",
            [
                "test -f sub1/sub.txt",
                "test \"$$(git rev-parse --abbrev-ref HEAD)\" = feature/test",
                "echo northflank-ok",
            ],
        )
        self.git(
            [
                "-c",
                "protocol.file.allow=always",
                "submodule",
                "add",
                str(self.subrepo_dir),
                "sub1",
            ],
            repo=self.work_dir,
        )
        self.git(["commit", "-m", "add submodule"], repo=self.work_dir)
        requested_commit = subprocess.run(
            ["git", "-C", str(self.work_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.git(["push", "origin", "main"], repo=self.work_dir)

        self.makefile("replace with failing nightly target", ["false"])
        self.git(["push", "origin", "main"], repo=self.work_dir)

        env = os.environ.copy()
        env["NIGHTLIES_REPO"] = self.remote_dir.as_uri()
        env["NIGHTLIES_BRANCH"] = "feature/test"
        env["NIGHTLIES_COMMIT"] = requested_commit
        result = subprocess.run(
            ["python3", "runner.py", "--mode", "northflank"],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            env=env,
        )

        self.assertEqual(result.returncode, 0, msg=result.stdout + "\n" + result.stderr)
        self.assertIn("northflank-ok", result.stdout)
        self.assertIn("git init --quiet --initial-branch=feature/test", result.stdout)
        self.assertIn(f"fetch --quiet --depth=1 origin {requested_commit}", result.stdout)
        self.assertIn(f"reset --hard {requested_commit}", result.stdout)
        self.assertIn("submodule update --init --recursive --force --depth=1", result.stdout)

    def test_northflank_scheduler_starts_configured_job(self) -> None:
        secrets_dir = self.tmpdir / "secrets"
        secrets_dir.mkdir()
        (secrets_dir / "northflank.conf").write_text("[northflank]\ntoken = secret\n")
        self.write_config(
            repo_updates={
                "branches": "main",
                "runner": "northflank",
                "timeout": "6hr",
                "ppa": "ppa:owner/name",
                "apt": "racket",
            },
            default_updates={
                "secrets": str(secrets_dir),
                "northflank": "project/job",
            },
        )
        nightly_runner = NightlyRunner(str(self.config_file))
        nightly_runner.load()
        nightly_runner.dryrun = False

        with (
            mock.patch.object(nightlies.apt, "add_repositories", return_value=[]),
            mock.patch.object(nightlies.apt, "check_updates", return_value=[]),
            mock.patch.object(
                northflank.Runner,
                "start_job",
                autospec=True,
                return_value="run-name",
            ) as start_job,
        ):
            old_cwd, _ = self.with_cwd(self.tmpdir)
            try:
                nightly_runner.run()
            finally:
                os.chdir(old_cwd)

        self.assertEqual(nightly_runner.secrets["northflank"]["token"], "secret")
        self.assertIs(start_job.call_args.args[0], nightly_runner.northflank)
        self.assertEqual(start_job.call_args.args[1:4], (
            str(self.remote_dir),
            "main",
            nightly_runner.repos[0].branches["main"].current_commit,
        ))
        self.assertEqual(start_job.call_args.kwargs, {
            "timeout": "6hr",
            "ppa": "ppa:owner/name",
            "apt": "racket",
        })

    def test_dryrun_rejects_when_sync_is_running(self) -> None:
        self.write_config(repo_updates={})
        self.pid_file.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "start": "2026-04-21T15:00:00",
                    "config": str(self.config_file),
                    "log": str(self.logs_dir / "running.log"),
                }
            )
        )

        bottle = types.ModuleType("bottle")

        class HTTPError(Exception):
            def __init__(self, status_code: int, body: str = "") -> None:
                super().__init__(body)
                self.status_code = status_code
                self.body = body

        def decorator(*_args: object, **_kwargs: object) -> object:
            return lambda fn: fn

        bottle.HTTPError = HTTPError
        bottle.route = decorator
        bottle.post = decorator
        bottle.view = decorator
        bottle.static_file = lambda *_args, **_kwargs: None
        bottle.redirect = lambda _url: None
        bottle.run = lambda *_args, **_kwargs: None

        status = types.ModuleType("status")
        status.system_state_html = lambda: ""

        with mock.patch.dict(sys.modules, {"bottle": bottle, "status": status}):
            sys.modules.pop("server", None)
            server = importlib.import_module("server")
            try:
                with (
                    mock.patch.object(server, "CONF_FILE", str(self.config_file)),
                    mock.patch.object(server, "run_nightlies") as run_nightlies,
                    mock.patch.object(bottle, "redirect") as redirect,
                ):
                    with self.assertRaises(HTTPError) as ctx:
                        server.dryrun()
            finally:
                sys.modules.pop("server", None)

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.body, "Nightly sync already running")
        run_nightlies.assert_not_called()
        redirect.assert_not_called()

    def test_load_normalizes_baseurl_with_trailing_slash(self) -> None:
        self.write_config(repo_updates={}, default_updates={"baseurl": "https://nightlies.example"})
        runner = NightlyRunner(str(self.config_file))
        runner.load()
        self.assertEqual(runner.base_url, "https://nightlies.example/")

    def write_config(
        self,
        repo_updates: dict[str, str],
        default_updates: dict[str, str] | None = None,
    ) -> None:
        conf = configparser.ConfigParser()
        defaults = {
            "repos": str(self.repos_dir),
            "logs": str(self.logs_dir),
            "reports": str(self.reports_dir),
            "baseurl": "https://nightlies.example/",
            "pid": str(self.pid_file),
            "dryrun": "1",
        }
        if default_updates:
            defaults.update(default_updates)
        conf["DEFAULT"] = defaults
        repo_config = {"url": str(self.remote_dir)}
        repo_config.update(repo_updates)
        conf["testrepo"] = repo_config
        with self.config_file.open("w") as f:
            conf.write(f)

    def nightly(
        self,
        repo_updates: dict[str, str] | None = None,
        default_updates: dict[str, str] | None = None,
        complete: bool = False,
    ) -> list[str]:
        if repo_updates is not None or default_updates is not None or not self.config_file.exists():
            self.write_config(repo_updates or {}, default_updates)

        runner = NightlyRunner(str(self.config_file))
        runner.load()
        old_cwd, _ = self.with_cwd(self.tmpdir)
        try:
            runner.run()
        finally:
            os.chdir(old_cwd)
        repo = runner.repos[0]
        ran = [branch.name for branch in repo.runnable]
        if complete:
            for branch in repo.runnable:
                branch.config["commit"] = branch.current_commit
                branch.save_metadata()
        return ran

    def run_runner(
        self,
        branch: str,
        log_name: str,
        expected_returncode: int = 0,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["python3", "runner.py", str(self.config_file), "testrepo", branch, log_name],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, expected_returncode, msg=result.stdout + "\n" + result.stderr)
        return result

    def published_report(self, result: subprocess.CompletedProcess[str]) -> Path:
        marker = "Publishing report directory "
        for line in result.stdout.splitlines():
            if marker in line and " to " in line:
                return Path(line.split(" to ", 1)[1].strip())
        self.fail("Could not find published report directory in runner output")

    def create_branch(self, branch: str, filename: str, contents: str, message: str) -> None:
        self.git(["checkout", "-b", branch], repo=self.work_dir)
        self.commit(self.work_dir, filename, contents, message)
        self.git(["push", "origin", branch], repo=self.work_dir)
        self.git(["checkout", "main"], repo=self.work_dir)

    def commit(self, repo: Path, filename: str, contents: str, message: str) -> None:
        file = repo / filename
        file.write_text(contents)
        self.git(["add", filename], repo=repo)
        self.git(["commit", "-m", message], repo=repo)

    def makefile_text(self, commands: list[str], target: str = "nightly") -> str:
        lines = [f"{target}:\n"]
        for command in commands:
            cmd = command.lstrip()
            if not cmd.startswith("@"):
                cmd = "@" + cmd
            lines.append(f"\t{cmd}\n")
        return "".join(lines)

    def makefile(
        self,
        message: str,
        commands: list[str],
        repo: Path | None = None,
        target: str = "nightly",
    ) -> None:
        self.commit(repo or self.work_dir, "Makefile", self.makefile_text(commands, target), message)

    def git(self, cmd: list[str], repo: Path) -> None:
        full_cmd = ["git", "-C", str(repo)] + cmd
        result = subprocess.run(full_cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"git command failed: {' '.join(full_cmd)}\n"
                f"stdout:\n{result.stdout}\n"
                f"stderr:\n{result.stderr}"
            )


class TestServerRunNow(unittest.TestCase):
    def import_server(self) -> Any:
        class FakeHTTPError(Exception):
            def __init__(self, status_code: int, body: str) -> None:
                super().__init__(body)
                self.status_code = status_code
                self.body = body

        class FakeBottleModule:
            def __init__(self) -> None:
                self.request = SimpleNamespace(forms={})
                self.HTTPError = FakeHTTPError

            def route(self, *_args: Any, **_kwargs: Any) -> Any:
                return lambda fn: fn

            def post(self, *_args: Any, **_kwargs: Any) -> Any:
                return lambda fn: fn

            def view(self, *_args: Any, **_kwargs: Any) -> Any:
                return lambda fn: fn

            def redirect(self, *_args: Any, **_kwargs: Any) -> None:
                raise AssertionError("redirect should not be reached in error-path tests")

            def static_file(self, *_args: Any, **_kwargs: Any) -> None:
                raise AssertionError("static_file should not be reached in runnow tests")

        sys.modules.pop("server", None)
        fake_bottle = FakeBottleModule()
        fake_status = SimpleNamespace(system_state_html=lambda: "")
        with mock.patch.dict(sys.modules, {"bottle": fake_bottle, "status": fake_status}):
            return importlib.import_module("server")

    def test_report_entries_read_full_and_legacy_commit_ids(self) -> None:
        server = self.import_server()
        reports_dir = Path(tempfile.mkdtemp(prefix="server-reports-"))
        self.addCleanup(shutil.rmtree, reports_dir)
        success = reports_dir / "herbie" / f"1713570001:main:{'a' * 8}"
        success.mkdir(parents=True)
        (success / "nightly_info.json").write_text(json.dumps({"commit": "a" * 40}))
        legacy = reports_dir / "herbie" / f"1713570002:feature:{'b' * 8}"
        legacy.mkdir()

        self.assertEqual(server.report_entries(reports_dir, "herbie"), [
            {"commit": "a" * 40, "directory": f"1713570001:main:{'a' * 8}"},
            {"commit": "b" * 8, "directory": f"1713570002:feature:{'b' * 8}"},
        ])

    def test_api_reports_returns_commit_ids_and_directories_for_requested_repo(self) -> None:
        server = self.import_server()
        reports_dir = Path(tempfile.mkdtemp(prefix="server-api-reports-"))
        self.addCleanup(shutil.rmtree, reports_dir)
        report_directory = "1713570001:main:feedface"
        (reports_dir / "herbie" / report_directory).mkdir(parents=True)
        runner = SimpleNamespace(report_dir=reports_dir, load=mock.Mock())
        request = SimpleNamespace(query={"repo": "herbie"})

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.bottle, "request", request),
        ):
            self.assertEqual(server.api_reports(), {
                "commits": ["feedface"],
                "reports": [{"commit": "feedface", "directory": report_directory}],
            })
        runner.load.assert_called_once_with()

    def make_runner(self, repo: str, branches: dict[str, Any]) -> tuple[Any, Any]:
        repo_state = SimpleNamespace(
            name=repo,
            branches=branches,
            read=mock.Mock(),
        )
        runner = SimpleNamespace(
            data=None,
            repos=[repo_state],
            load=mock.Mock(),
            load_pid=mock.Mock(),
            config=configparser.ConfigParser(),
        )
        runner.config["testrepo"] = {}
        return runner, repo_state

    def test_runnow_rejects_branch_not_available_on_nightly(self) -> None:
        server = self.import_server()
        runner, repo_state = self.make_runner("testrepo", {})

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.bottle, "request", SimpleNamespace(forms={"repo": "testrepo", "branch": "feature/test"})),
            mock.patch.object(server, "run_nightlies") as run_nightlies,
        ):
            with self.assertRaises(server.bottle.HTTPError) as ctx:
                server.runnow()

        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.body, "Branch feature/test is not available on nightly testrepo")
        repo_state.read.assert_called_once_with()
        run_nightlies.assert_not_called()

    def test_runnow_reports_queued_branch_with_job_name(self) -> None:
        server = self.import_server()
        branch = SimpleNamespace(
            badges=["queued"],
            filename="feature_2ftest",
        )
        runner, repo_state = self.make_runner("testrepo", {"feature/test": branch})

        with (
            mock.patch.object(server.nightlies, "NightlyRunner", return_value=runner),
            mock.patch.object(server.bottle, "request", SimpleNamespace(forms={"repo": "testrepo", "branch": "feature/test"})),
            mock.patch.object(server, "run_nightlies") as run_nightlies,
        ):
            with self.assertRaises(server.bottle.HTTPError) as ctx:
                server.runnow()

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.body, "Job nightly:testrepo:feature_2ftest already queued")
        repo_state.read.assert_called_once_with()
        run_nightlies.assert_not_called()

    def test_control_state_matches_web_ui_controls(self) -> None:
        server = self.import_server()
        state = {
            "runner": SimpleNamespace(repos=[SimpleNamespace(
                name="testrepo",
                branches={
                    "main": SimpleNamespace(name="main", badges=[]),
                    "feature/test": SimpleNamespace(name="feature/test", badges=["queued"]),
                    "queued": SimpleNamespace(name="queued", badges=["queued"]),
                },
            )]),
            "current": None,
            "branches": [
                server.NightlyJob("41", "testrepo", "feature_2ftest", "running.log"),
                server.NightlyJob("42", "ruler", "main", "nightly.log"),
            ],
        }

        self.assertEqual(server.control_state(state), {
            "sync_disabled": False,
            "start_targets": [
                {"repo": "testrepo", "branch": "main", "disabled": False, "queued": False},
                {"repo": "testrepo", "branch": "feature/test", "disabled": True, "queued": False},
                {"repo": "testrepo", "branch": "queued", "disabled": True, "queued": True},
            ],
            "running_jobs": [
                {"repo": "testrepo", "branch": "feature/test", "log": "running.log"},
                {"repo": "ruler", "branch": "main", "log": "nightly.log"},
            ],
        })

    def test_log_entries_lists_newest_logs_with_escaped_urls(self) -> None:
        server = self.import_server()
        log_dir = Path(tempfile.mkdtemp(prefix="server-logs-"))
        self.addCleanup(shutil.rmtree, log_dir)
        old_log = log_dir / "2026-01-01-000000-1-herbie-old.log"
        new_log = log_dir / "2026-01-02-000000-1-herbie-new log.log"
        old_log.touch()
        new_log.touch()
        os.utime(old_log, (1, 1))
        os.utime(new_log, (2, 2))

        self.assertEqual(server.log_entries(SimpleNamespace(log_dir=log_dir, base_url=None), "herbie"), [
            {"name": "2026-01-02-000000-1-herbie-new log.log"},
            {"name": "2026-01-01-000000-1-herbie-old.log"},
        ])

    def test_log_entries_filters_before_selecting_ten(self) -> None:
        server = self.import_server()
        log_dir = Path(tempfile.mkdtemp(prefix="server-logs-"))
        self.addCleanup(shutil.rmtree, log_dir)
        for i in range(20):
            (log_dir / f"2026-01-01-0000{i:02d}-1-herbie-main.log").touch()
        (log_dir / "2026-01-02-000000-1-ruler-main.log").touch()

        entries = server.log_entries(
            SimpleNamespace(log_dir=log_dir, base_url=None),
            repo="herbie",
            branch="main",
            date="2026-01-01",
        )
        self.assertEqual(len(entries), 10)
        self.assertTrue(all("herbie-main" in entry["name"] for entry in entries))


class TestBranchRunner(unittest.TestCase):
    def test_repo_to_url(self) -> None:
        self.assertEqual(
            config.repo_to_url("owner/repo"),
            "git@github.com:owner/repo.git",
        )
        self.assertEqual(
            config.repo_to_url("owner/repo", protocol="https"),
            "https://github.com/owner/repo.git",
        )
        self.assertEqual(
            config.repo_to_url("https://example.com/repo.git", protocol="https"),
            "https://example.com/repo.git",
        )

    def test_northflank_apt_dependencies(self) -> None:
        update = apt.AptPackageUpdate("racket", "8.10", "8.11")
        with (
            mock.patch.object(runner.apt, "add_repositories", return_value=[]) as add_repositories,
            mock.patch.object(runner.apt, "check_updates", return_value=[update]) as check_updates,
            mock.patch.object(runner.apt, "install") as install,
        ):
            runner.install_apt_dependencies(["ppa:plt/racket"], ["racket"])

        apt_runner = add_repositories.call_args.args[0]
        add_repositories.assert_called_once_with(apt_runner, ["ppa:plt/racket"])
        check_updates.assert_called_once_with(apt_runner, ["racket"])
        install.assert_called_once_with(apt_runner, ["racket"])

    def test_northflank_apt_runner_does_not_use_sudo_as_root(self) -> None:
        apt_runner = runner.NorthflankAptRunner()
        with (
            mock.patch.object(runner.os, "geteuid", return_value=0),
            mock.patch.object(runner, "run") as run,
        ):
            apt_runner.exec(2, ["sudo", "apt", "install", "--yes", "racket"])

        run.assert_called_once_with(
            [
                "apt",
                "-o",
                "Dir::State::extended_states=/dev/shm/apt-state/extended_states",
                "install",
                "--yes",
                "racket",
            ],
            check=True,
        )

    def test_northflank_reads_timeout_and_apt_environment(self) -> None:
        environment = {
            "NIGHTLIES_REPO": "owner/repo",
            "NIGHTLIES_BRANCH": "main",
            "NIGHTLIES_COMMIT": "deadbeef",
            "NIGHTLIES_TIMEOUT": "6hr",
            "NIGHTLIES_PPA": "ppa:plt/racket",
            "NIGHTLIES_APT": "racket",
        }
        with (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch.object(sys, "argv", ["runner.py", "--mode", "northflank"]),
            mock.patch.object(runner, "install_apt_dependencies") as install_dependencies,
            mock.patch.object(runner, "run"),
            mock.patch.object(runner, "run_branch", return_value=0) as run_branch,
        ):
            result = runner.main()

        self.assertEqual(result, 0)
        install_dependencies.assert_called_once_with(["ppa:plt/racket"], ["racket"])
        bc, log_name = run_branch.call_args.args
        self.assertEqual(bc.timeout, "6hr")
        self.assertIsNone(log_name)

    def test_setup_failure_posts_to_slack(self) -> None:
        slack_output = mock.Mock()
        bc = SimpleNamespace(
            secrets=configparser.ConfigParser(),
            slack_spec="workspace/channel",
            repo_name="testrepo",
            branch_name="main",
            revision="origin/main",
            shallow=False,
            branch_dir=Path("/tmp/testrepo/main"),
            base_url="https://nightly.example/",
            warn_branch=None,
            warn_log=None,
            logs_dir=Path("/tmp"),
        )

        with (
            mock.patch.object(runner.slack, "make_output", return_value=slack_output),
            mock.patch.object(
                runner,
                "run",
                side_effect=[
                    subprocess.CompletedProcess(["git"], 0),
                    subprocess.CalledProcessError(128, ["git", "submodule", "update"]),
                ],
            ) as run_mock,
        ):
            rc = runner.run_branch(cast(Any, bc), "setup-failure.log")

        self.assertEqual(rc, 1)
        self.assertEqual(
            run_mock.call_args_list,
            [
                mock.call(
                    ["git", "-C", Path("/tmp/testrepo/main"), "reset", "--hard", "origin/main"],
                    check=True,
                ),
                mock.call(
                    [
                        "git", "-C", Path("/tmp/testrepo/main"), "submodule", "update",
                        "--init", "--recursive", "--force",
                    ],
                    check=True,
                ),
            ],
        )
        slack_output.post.assert_called_once()
        branch, info = slack_output.post.call_args.args
        self.assertEqual(branch, "main")
        self.assertEqual(info["result"], "*failure*")
        self.assertEqual(info["logurl"], "https://nightly.example/logs/setup-failure.log")
        self.assertNotIn("time", info)


if __name__ == "__main__":
    unittest.main()

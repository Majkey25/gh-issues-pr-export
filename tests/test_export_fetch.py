from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import patch
from urllib.parse import urlsplit

from export_issues_prs import _batch_discussions, fetch_repo, main, process_repo


class ExportFetchTest(unittest.TestCase):
    def test_paginated_discussions_match_individual_exports(self) -> None:
        # Interleave two pages of issues and a PR with equal timestamps. Only IDs define the tie order.
        issues: list[dict[str, Any]] = [
            {"number": n, "comments": 10 + int(n == 1), "updated_at": "2026-01-03T00:00:00Z"}
            for n in range(1, 11)
        ]
        issues[4]["pull_request"] = {}
        responses: dict[str, list[dict[str, Any]]] = {
            "issues": [*issues, {"number": 11, "comments": 0}],
            "pulls": [{"number": 5, "review_comments": 1, "body": "Fixes #2"}],
            "pulls/5/comments": [{"body": "inline review"}],
        }
        comments = []
        for i in range(101):
            number = i % 10 + 1
            kind = "pull" if number == 5 else "issues"
            row = {
                "id": 7000 + i, "issue_url": f"https://api.github.com/repos/Fixture/Repo/issues/{number}",
                "url": f"https://api.github.com/repos/Fixture/Repo/issues/comments/{7000 + i}",
                "html_url": f"https://github.com/Fixture/Repo/{kind}/{number}#issuecomment-{7000 + i}",
                "body": f"discussion {number}, reply {i} (PR #5)", "created_at": "2026-01-02T03:04:05Z",
            }
            comments.append(row)
            responses.setdefault(f"issues/{number}/comments", []).append(row)
        responses["issues/comments"] = comments

        def fake_gh(args: list[str], *, stdout: BinaryIO, check: bool) -> None:
            self.assertIn("--paginate", args)
            self.assertIn("per_page=100", args)
            endpoint = args[4].removeprefix("repos/fixture/repo/")
            if endpoint == "issues/comments":
                self.assertNotIn("state=all", args)
            stdout.write(json.dumps(responses[endpoint]).encode())

        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run", side_effect=fake_gh) as gh:
            root = Path(directory)
            stale = root / "batch/raw/fixture_repo/issue_comments/ISSUE-11.json"
            stale.parent.mkdir(parents=True)
            stale.write_bytes(b'[{"body":"stale"}]')
            fetch_repo("fixture/repo", root / "batch/raw")
            self.assertEqual(4, gh.call_count)  # Two lists, one discussion batch and one inline review list.
            self.assertEqual(b"[]", stale.read_bytes())
            gh.reset_mock()
            with patch("export_issues_prs._batch_discussions", return_value=None):
                fetch_repo("fixture/repo", root / "single/raw")
            self.assertEqual(13, gh.call_count)
            for mode in ("batch", "single"):
                process_repo("fixture/repo", root / mode / "raw", root / mode / "out", None)

            def snapshot(mode: str) -> dict[Path, object]:
                base = root / mode
                return {
                    p.relative_to(base): json.loads(p.read_bytes()) if p.suffix == ".json" else p.read_bytes()
                    for p in base.rglob("*") if p.is_file()
                }

            self.assertEqual(snapshot("single"), snapshot("batch"))

    def test_batch_skips_sparse_large_and_uncertain_snapshots(self) -> None:
        issues: list[dict[str, Any]] = [{"number": n, "comments": 1} for n in range(1, 9)]
        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run") as gh:
            for extra in ({}, {"comments": False}, {"comments": -1}, {"comments": 500_000}, {"comments": 500}):
                with self.subTest(extra=extra):
                    rows = [*issues, {"number": 9, **extra}]
                    self.assertIsNone(_batch_discussions("fixture/repo", rows, [], Path(directory)))
            sparse = [*issues[:1], *({"number": n, "comments": 0} for n in range(2, 501))]
            self.assertIsNone(_batch_discussions("fixture/repo", sparse, [], Path(directory)))
            huge = [{"number": n, "comments": 1} for n in range(1, 100_001)]
            self.assertIsNone(_batch_discussions("fixture/repo", huge, [], Path(directory)))
            prs = [{"number": 9, "comments": 0}]
            rows = [*issues, {"number": 9, "comments": 1, "pull_request": {}}]
            self.assertIsNone(_batch_discussions("fixture/repo", rows, prs, Path(directory)))
            gh.assert_not_called()

            def oversized(args: list[str], *, stdout: BinaryIO, check: bool) -> None:
                stdout.write(b"too big to parse")

            gh.side_effect = oversized
            with patch("export_issues_prs.MAX_DISCUSSION_BATCH_BYTES", 10):
                self.assertIsNone(_batch_discussions("fixture/repo", issues, [], Path(directory)))
            gh.assert_called_once()

    def test_batch_rechecks_changed_counts_including_new_and_deleted_comments(self) -> None:
        responses = {
            "issues": [{"number": n, "comments": int(n != 9)} for n in range(1, 10)],
            "pulls": [],
            "issues/comments": [
                {"id": n, "issue_url": f"https://api.github.com/repos/fixture/repo/issues/{n}", "body": str(n)}
                for n in range(2, 10)
            ],
            "issues/1/comments": [],
            "issues/9/comments": [{"body": "new discussion"}],
        }

        def fake_gh(args: list[str], *, stdout: BinaryIO, check: bool) -> None:
            stdout.write(json.dumps(responses.pop(args[4].removeprefix("repos/fixture/repo/"))).encode())

        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run", side_effect=fake_gh):
            fetch_repo("fixture/repo", Path(directory))
            self.assertFalse(responses)
            saved = Path(directory) / "fixture_repo/issue_comments"
            self.assertEqual([], json.loads((saved / "ISSUE-1.json").read_bytes()))
            self.assertEqual([{"body": "new discussion"}], json.loads((saved / "ISSUE-9.json").read_bytes()))

    def test_batch_rechecks_a_new_comment_that_masks_a_page_boundary_gap(self) -> None:
        issues = [
            {"number": n, "comments": 1, "updated_at": "2026-01-02T00:00:00Z"} for n in range(1, 102)
        ]
        rows = [
            {"id": n, "issue_url": f"https://api.github.com/repos/fixture/repo/issues/{n}",
             "created_at": "2026-01-01T00:00:00Z", "body": "original"}
            for n in range(1, 101)
        ]
        # A deletion on page one shifted a row off page two, then a later reply restored its count.
        rows.append({"id": 102, "issue_url": "https://api.github.com/repos/fixture/repo/issues/101",
                     "created_at": "2026-01-03T00:00:00Z", "body": "later"})
        rows[0]["created_at"] = issues[0]["updated_at"]
        del rows[1]["created_at"]
        # This tie predates the first listed update. It cannot be a new reply.
        issues[2]["updated_at"] = rows[2]["created_at"]
        issues[3]["updated_at"] = "unknown"

        def fake_gh(args: list[str], *, stdout: BinaryIO, check: bool) -> None:
            stdout.write(json.dumps(rows).encode())

        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run", side_effect=fake_gh):
            grouped = _batch_discussions("fixture/repo", issues, [], Path(directory))
            assert grouped is not None
            self.assertEqual(set(range(3, 101)) - {4}, set(grouped))

    def test_batch_ignores_discussions_opened_after_the_issue_list(self) -> None:
        issues = [{"number": n, "comments": 1} for n in range(1, 9)]
        rows = [
            {
                "id": n, "body": str(n),
                "issue_url": f"https://api.github.com/repos/fixture/repo/issues/{n}",
                "url": f"https://api.github.com/repos/fixture/repo/issues/comments/{n}",
                "html_url": f"https://github.com/fixture/repo/issues/{n}#issuecomment-{n}",
            }
            for n in range(1, 10)
        ]

        def fake_gh(args: list[str], *, stdout: BinaryIO, check: bool) -> None:
            stdout.write(json.dumps(rows).encode())

        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run", side_effect=fake_gh):
            grouped = _batch_discussions("fixture/repo", issues, [], Path(directory))
            self.assertEqual({row["id"]: [row] for row in rows[:-1]}, grouped)

    def test_failed_or_misrouted_batch_preserves_snapshot(self) -> None:
        rows = [
            {"id": n, "issue_url": f"https://api.github.com/repos/fixture/repo/issues/{n}", "body": str(n)}
            for n in range(1, 9)
        ]

        def fake_gh(args: list[str], *, stdout: BinaryIO, check: bool) -> None:
            endpoint = args[4].removeprefix("repos/fixture/repo/")
            if endpoint == "issues/comments":
                if change is None:
                    stdout.write(b'[{"body":"partial')
                    raise subprocess.CalledProcessError(1, args)
                stdout.write(json.dumps([*rows[:-1], {**rows[-1], **change}]).encode())
            else:
                data = {"issues": [{"number": n, "comments": 1} for n in range(1, 9)], "pulls": []}
                stdout.write(json.dumps(data[endpoint]).encode())

        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run", side_effect=fake_gh):
            root = Path(directory)
            previous = root / "fixture_repo/issue_comments/ISSUE-8.json"
            previous.parent.mkdir(parents=True)
            previous.write_bytes(b'[{"body":"saved"}]')
            for change in (
                None, {"body": 42}, {"id": True}, {"id": 7}, {"issue_url": None},
                {"issue_url": "https://api.github.com/repos/other/repo/issues/8"},
                {"issue_url": "https://api.github.com/repos/fixture/repo/issues/8?other"},
                {"issue_url": "https://api.github.com/repos/fixture/repo/issues/08"},
                {"html_url": "https://github.com/fixture/repo/issues/1#issuecomment-8"},
                {"url": "https://api.github.com/repos/fixture/repo/issues/comments/7"},
            ):
                with self.subTest(change=change):
                    with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                        fetch_repo("fixture/repo", root)
                    self.assertEqual([previous], [p for p in root.rglob("*") if p.is_file()])
                    self.assertEqual(b'[{"body":"saved"}]', previous.read_bytes())

    def test_only_confirmed_empty_discussions_skip_gh_and_replace_stale_comments(self) -> None:
        responses = {
            "issues": [
                {"number": 1, "comments": 0},
                {"number": 2, "comments": 0, "pull_request": {}},
                {"number": 3, "comments": 1, "pull_request": {}},
                {"number": 4, "comments": False},
                {"number": 5},
            ],
            "pulls": [{"number": 2}, {"number": 3, "comments": 0, "review_comments": 0}],
            "issues/3/comments": [{"body": "discussion"}],
            "issues/4/comments": [{"body": "unreliable count"}],
            "issues/5/comments": [{"body": "unknown count"}],
            "pulls/2/comments": [{"body": "inline review"}],
        }

        def fake_gh(args: list[str], *, stdout: BinaryIO, check: bool) -> None:
            endpoint = args[4].removeprefix("repos/fixture/repo/")
            stdout.write(json.dumps(responses.pop(endpoint)).encode())

        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run", side_effect=fake_gh):
            root = Path(directory)
            raw = root / "raw/fixture_repo"
            stale = [
                raw / "issue_comments/ISSUE-1.json",
                raw / "pr_issue_comments/PR-2.json",
                raw / "pr_review_comments/PR-3.json",
            ]
            for path in stale:
                path.parent.mkdir(parents=True)
                path.write_bytes(b'[{"body":"stale"}]')
            fetch_repo("fixture/repo", root / "raw")
            self.assertFalse(responses)
            for path in stale:
                self.assertEqual([], json.loads(path.read_bytes()))
            process_repo("fixture/repo", root / "raw", root / "out", None)
            out = root / "out/fixture_repo"
            self.assertIn("_No comments_", (out / "issues/ISSUE-1.md").read_text(encoding="utf-8"))
            self.assertIn("inline review", (out / "prs/PR-2.md").read_text(encoding="utf-8"))
            self.assertIn("discussion", (out / "prs/PR-3.md").read_text(encoding="utf-8"))

    def test_conflicting_pr_counts_leave_previous_discussion_intact(self) -> None:
        def fake_gh(args: list[str], *, stdout: BinaryIO, check: bool) -> None:
            stdout.write(b'[{"number":1,"pull_request":{},"comments":0},{"number":1,"pull_request":{},"comments":1}]')

        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run", side_effect=fake_gh):
            root = Path(directory)
            saved = root / "fixture_repo/pr_issue_comments/PR-1.json"
            saved.parent.mkdir(parents=True)
            saved.write_bytes(b'[{"body":"discussion"}]')
            with self.assertRaisesRegex(ValueError, "Duplicate issue or PR number"):
                fetch_repo("fixture/repo", root)
            self.assertEqual(saved.read_bytes(), b'[{"body":"discussion"}]')

    def test_interrupted_publication_blocks_offline_regeneration_until_retry(self) -> None:
        def empty_list(args: list[str], *, stdout: BinaryIO, check: bool) -> None:
            stdout.write(b"[]")

        replace = os.replace

        def interrupt(source: Path, target: Path) -> None:
            if target.name == "prs.json":
                raise KeyboardInterrupt
            replace(source, target)

        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run", side_effect=empty_list):
            root = Path(directory)
            raw = root / "raw/fixture_repo"
            raw.mkdir(parents=True)
            (raw / "prs.json").write_text('[{"number":1}]', encoding="utf-8")
            with patch("os.replace", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                fetch_repo("fixture/repo", root / "raw")
            with self.assertRaisesRegex(ValueError, "interrupted"):
                process_repo("fixture/repo", root / "raw", root / "out", None)
            self.assertFalse((root / "out").exists())
            fetch_repo("fixture/repo", root / "raw")
            process_repo("fixture/repo", root / "raw", root / "out", None)
            self.assertEqual([], json.loads((raw / "prs.json").read_bytes()))

    def test_gh_pagination_failure_preserves_snapshot_and_retry_exports_all_pages(self) -> None:
        gh = shutil.which("gh")
        if not gh:
            self.skipTest("GitHub CLI is not installed")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                url = urlsplit(self.path)
                path = url.path.removeprefix("/repos/fixture/repo/")
                if path == "issues/comments" and url.query == "page=2":
                    status, payload = discussion_page
                    self.send_response(status)
                elif path == "pulls/2/comments" and url.query == "page=2":
                    status, payload = last_page
                    self.send_response(status)
                else:
                    payload = {
                        "issues": json.dumps([
                            {"number": n, "comments": 1, **({"pull_request": {}} if n == 2 else {})}
                            for n in range(1, 9)
                        ]).encode(),
                        "pulls": b'[{"number":2}]',
                        "issues/comments": json.dumps(discussions[:1]).encode(),
                        "pulls/2/comments": b'[{"body":"first review"}]',
                    }[path]
                    self.send_response(200)
                    if path in ("issues/comments", "pulls/2/comments"):
                        self.send_header("Link", f'<{base}{url.path}?page=2>; rel="next"')
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: str) -> None:
                pass

        with tempfile.TemporaryDirectory() as directory:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            base = f"http://127.0.0.1:{server.server_port}"
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            root = Path(directory)
            raw = root / "raw/fixture_repo"
            raw.mkdir(parents=True)
            issues = raw / "issues.json"
            issues.write_bytes(b'[{"number":1}]')
            argv = ["export", "--fetch", "--repo", "fixture/repo", "--raw-root", str(root / "raw"),
                    "--out-root", str(root / "out")]
            run = subprocess.run
            env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
            env.update(GH_CONFIG_DIR=directory, GH_TOKEN="dummy", GH_NO_UPDATE_NOTIFIER="1", GH_TELEMETRY="false",
                       HTTP_PROXY="http://127.0.0.1:0", HTTPS_PROXY="http://127.0.0.1:0")

            def local_gh(args: list[str], *, stdout: BinaryIO, check: bool) -> None:
                local = [f"{base}/{arg}" if arg.startswith("repos/") else arg for arg in args[1:]]
                run([gh, *local], cwd=root, env=env, stdout=stdout, stderr=subprocess.PIPE, check=check, timeout=10)

            with (
                patch("sys.argv", argv), patch("export_issues_prs.get_auth_token", return_value=None),
                patch("subprocess.run", side_effect=local_gh), redirect_stdout(StringIO()), redirect_stderr(StringIO()),
            ):
                discussions = [
                    {"id": n, "issue_url": f"https://api.github.com/repos/fixture/repo/issues/{n}",
                     "body": f"discussion {n}"} for n in range(1, 9)
                ]
                success = (200, json.dumps(discussions[1:]).encode())
                failure = (403, b'{"message":"API rate limit exceeded"}')
                for discussion_page, last_page in (
                    (failure, failure), (success, failure), (success, (200, b'[{"body":"cut')),
                ):
                    with self.subTest(discussion=discussion_page[0], page=last_page):
                        self.assertEqual(1, main())
                        self.assertEqual(b'[{"number":1}]', issues.read_bytes())
                        self.assertEqual([issues], list(raw.iterdir()))
                        self.assertFalse((root / "out").exists())
                last_page = (200, b'[{"body":"second review"}]')
                self.assertEqual(0, main())
            markdown = (root / "out/fixture_repo/prs/PR-2.md").read_text(encoding="utf-8")
            self.assertIn("discussion 2", markdown)
            self.assertLess(markdown.index("first review"), markdown.index("second review"))
            self.assertEqual(2, len(json.loads((raw / "pr_review_comments/PR-2.json").read_bytes())))


if __name__ == "__main__":
    unittest.main()

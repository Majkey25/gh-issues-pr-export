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
from typing import BinaryIO
from unittest.mock import patch
from urllib.parse import urlsplit

from export_issues_prs import fetch_repo, main, process_repo


class ExportFetchTest(unittest.TestCase):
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
                if path == "pulls/2/comments" and url.query == "page=2":
                    status, payload = last_page
                    self.send_response(status)
                else:
                    payload = {
                        "issues": b'[{"number":2,"pull_request":{}}]',
                        "pulls": b'[{"number":2}]',
                        "issues/2/comments": b'[{"body":"discussion"}]',
                        "pulls/2/comments": b'[{"body":"first review"}]',
                    }[path]
                    self.send_response(200)
                    if path == "pulls/2/comments":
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
                for last_page in ((403, b'{"message":"API rate limit exceeded"}'), (200, b'[{"body":"cut')):
                    with self.subTest(page=last_page):
                        self.assertEqual(1, main())
                        self.assertEqual(b'[{"number":1}]', issues.read_bytes())
                        self.assertEqual([issues], list(raw.iterdir()))
                        self.assertFalse((root / "out").exists())
                last_page = (200, b'[{"body":"second review"}]')
                self.assertEqual(0, main())
            markdown = (root / "out/fixture_repo/prs/PR-2.md").read_text(encoding="utf-8")
            self.assertIn("discussion", markdown)
            self.assertLess(markdown.index("first review"), markdown.index("second review"))
            self.assertEqual(2, len(json.loads((raw / "pr_review_comments/PR-2.json").read_bytes())))


if __name__ == "__main__":
    unittest.main()

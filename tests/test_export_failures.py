from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from export_issues_prs import main, process_repo


class ExportFailureTest(unittest.TestCase):
    def test_bad_comments_do_not_erase_a_saved_discussion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw/fixture_repo"
            comments = raw / "issue_comments/ISSUE-1.json"
            comments.parent.mkdir(parents=True)
            (raw / "issues.json").write_text('[{"number":1,"comments":1}]', encoding="utf-8")
            (raw / "prs.json").write_text("[]", encoding="utf-8")
            comments.write_text('{"comments":[{"body":"saved discussion"}]}', encoding="utf-8")
            process_repo("fixture/repo", root / "raw", root / "out", None)
            markdown = root / "out/fixture_repo/issues/ISSUE-1.md"
            saved = markdown.read_bytes()
            self.assertIn(b"saved discussion", saved)
            for content in (
                '[{"body":', '{"message":"API rate limit exceeded"}', "[null]",
                '[{"message":"API error"}]', '[{"body":42}]', None,
            ):
                with self.subTest(content=content):
                    if content is None:
                        comments.unlink()
                    else:
                        comments.write_text(content, encoding="utf-8")
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        process_repo("fixture/repo", root / "raw", root / "out", None)
                    self.assertEqual(saved, markdown.read_bytes())

    def test_failed_markdown_encoding_keeps_the_previous_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw/fixture_repo"
            raw.mkdir(parents=True)
            (raw / "issues.json").write_text("[]", encoding="utf-8")
            prs = raw / "prs.json"
            prs.write_text('[{"number":2,"body":"saved"}]', encoding="utf-8")
            process_repo("fixture/repo", root / "raw", root / "out", None)
            markdown = root / "out/fixture_repo/prs/PR-2.md"
            saved = markdown.read_bytes()
            prs.write_text(json.dumps([{"number": 2, "body": "\ud800"}]), encoding="utf-8")
            with self.assertRaises(UnicodeEncodeError):
                process_repo("fixture/repo", root / "raw", root / "out", None)
            self.assertEqual(saved, markdown.read_bytes())
            self.assertEqual([markdown], list(markdown.parent.iterdir()))

    def test_invalid_raw_inputs_fail_and_valid_empty_export_succeeds(self) -> None:
        for issues, prs, expected in (
            (None, None, 1), ("{}", "[]", 1), ("[]", "{}", 1),
            ('[{"number":1},{"number":1}]', "[]", 1),
            ('[{"number":2,"pull_request":{},"comments":1}]', '[{"number":2}]', 1),
            ("{invalid", "[]", 1), ("[]", "[]", 0),
        ):
            with self.subTest(issues=issues, prs=prs), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                raw = root / "fixture_repo"
                raw.mkdir()
                if issues is not None:
                    (raw / "issues.json").write_text(issues, encoding="utf-8")
                if prs is not None:
                    (raw / "prs.json").write_text(prs, encoding="utf-8")
                argv = ["export", "--repo", "fixture/repo", "--raw-root", directory,
                        "--out-root", str(root / "out")]
                with patch("sys.argv", argv), patch("export_issues_prs.get_auth_token", return_value=None):
                    with redirect_stderr(StringIO()):
                        self.assertEqual(expected, main())


if __name__ == "__main__":
    unittest.main()

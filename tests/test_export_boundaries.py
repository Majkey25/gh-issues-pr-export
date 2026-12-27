from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from download_attachments import load_missing, save_remaining
from export_issues_prs import MAX_MANIFEST_LINE_CHARS, export_path, process_repo


class ExportBoundaryTest(unittest.TestCase):
    def test_related_issues_include_fix_and_exclude_misspellings_and_other_repos(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw/fixture_repo"
            raw.mkdir(parents=True)
            (raw / "issues.json").write_text(json.dumps([{"number": n} for n in range(1, 6)]), encoding="utf-8")
            body = "Fix #1. Fixes #2. Fixed Fixture/repo#3. Fix other/repo#4. Fixe #5."
            (raw / "prs.json").write_text(json.dumps([{"number": 6, "body": body}]), encoding="utf-8")
            comments = raw / "issue_comments"
            comments.mkdir()
            (comments / "ISSUE-1.json").write_text('[{"body":"Checked locally."}]', encoding="utf-8")

            process_repo("fixture/repo", root / "raw", root / "out", None)
            output = root / "out/fixture_repo"
            markdown = (output / "prs/PR-6.md").read_text(encoding="utf-8")
            section = markdown.split("## Related Issues\n", 1)[1].split("## Comments", 1)[0].strip()
            self.assertEqual(section, "\n".join(
                f"- [Issue #{n}](https://github.com/fixture/repo/issues/{n})" for n in (1, 2, 3)
            ))
            self.assertIn("Checked locally.", (output / "issues/ISSUE-1.md").read_text(encoding="utf-8"))

    def test_repeat_export_preserves_unchanged_files_and_updates_same_size_edits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw, out = root / "raw/fixture_repo", root / "out"
            raw.mkdir(parents=True)
            issues, prs = raw / "issues.json", raw / "prs.json"
            issues.write_text('[{"number":1,"body":"Žlutá"}]', encoding="utf-8")
            prs.write_text('[{"number":2,"body":"before"}]', encoding="utf-8")
            process_repo("fixture/repo", root / "raw", out, None)
            issue, pr = out / "fixture_repo/issues/ISSUE-1.md", out / "fixture_repo/prs/PR-2.md"
            for path in (issue, pr):
                os.utime(path, (946684800, 946684800))
            times = [path.stat().st_mtime_ns for path in (issue, pr)]
            process_repo("fixture/repo", root / "raw", out, None)
            self.assertEqual(times, [path.stat().st_mtime_ns for path in (issue, pr)])
            original = pr.read_bytes()
            prs.write_text('[{"number":2,"body":"after!"}]', encoding="utf-8")
            process_repo("fixture/repo", root / "raw", out, None)
            self.assertEqual(original.replace(b"before", b"after!"), pr.read_bytes())
            self.assertEqual(times[0], issue.stat().st_mtime_ns)

    def test_oversized_generated_retry_keeps_the_last_readable_export(self) -> None:
        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(errors), patch(
            "export_issues_prs.public_connection", side_effect=OSError("private detail"),
        ):
            root = Path(directory)
            raw, out = root / "raw/fixture_repo", root / "out"
            raw.mkdir(parents=True)
            issues = raw / "issues.json"
            (raw / "prs.json").write_text("[]", encoding="utf-8")
            body = "![note](https://example.com/image.png?fixture)"
            issues.write_text(json.dumps([{"number": 1, "body": body}]), encoding="utf-8")
            process_repo("fixture/repo", root / "raw", out, None)
            pending, = load_missing(out)
            md = out / "fixture_repo/issues/ISSUE-1.md"
            saved = md.read_bytes()
            with patch("export_issues_prs.MAX_MANIFEST_LINE_CHARS", len(pending.line)):
                process_repo("fixture/repo", root / "raw", out, None)
                self.assertEqual([pending], load_missing(out))
                changed = body.replace("fixture", "fixture2")
                issues.write_text(json.dumps([{"number": 1, "body": "change " + changed}]), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "ISSUE-1") as error:
                    process_repo("fixture/repo", root / "raw", out, None)
                self.assertNotIn("fixture2", str(error.exception))
                self.assertNotIn("fixture2", errors.getvalue())
                self.assertNotIn("private detail", errors.getvalue())
                self.assertEqual(saved, md.read_bytes())
                self.assertEqual([pending], load_missing(out))

    def test_missing_late_review_preserves_previous_export_and_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch("export_issues_prs.MAX_DOWNLOADS", 0):
            root = Path(directory)
            raw, out = root / "raw/fixture_repo", root / "out"
            review = raw / "pr_review_comments/PR-2.json"
            review.parent.mkdir(parents=True)
            issues = raw / "issues.json"
            issues.write_text('[{"number":1,"body":"![old](https://example.com/old.png)"}]', encoding="utf-8")
            (raw / "prs.json").write_text('[{"number":2,"review_comments":1}]', encoding="utf-8")
            review.write_text('[{"body":"original review"}]', encoding="utf-8")
            process_repo("fixture/repo", root / "raw", out, None)
            original, = load_missing(out)
            markdown = out / "fixture_repo/issues/ISSUE-1.md"
            saved = markdown.read_bytes()
            self.assertIn(b"001_old.png", saved)

            issues.write_text('[{"number":1,"body":"![new](https://example.com/new.png)"}]', encoding="utf-8")
            review.unlink()
            with self.assertRaises(FileNotFoundError):
                process_repo("fixture/repo", root / "raw", out, None)
            self.assertEqual([original], load_missing(out))
            self.assertEqual(saved, markdown.read_bytes())

            recovered = out / original.data["repo_slug"] / original.data["local_path"]
            recovered.parent.mkdir(parents=True, exist_ok=True)
            recovered.write_bytes(b"recovered")
            self.assertEqual(0, save_remaining(out, {original.manifest: {original.line}}))
            review.write_text('[{"body":"updated review"}]', encoding="utf-8")
            process_repo("fixture/repo", root / "raw", out, None)
            updated, = load_missing(out)
            self.assertEqual("assets/issues/1/001_new.png", updated.data["local_path"])
            self.assertIn(b"001_new.png", markdown.read_bytes())
            self.assertFalse(recovered.exists())
            self.assertIn(b"updated review", (out / "fixture_repo/prs/PR-2.md").read_bytes())

    def test_interrupt_after_a_rename_restores_the_complete_previous_export(self) -> None:
        for operation in ("replace", "create", "remove", "manifest"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory, patch(
                "export_issues_prs.MAX_DOWNLOADS", 0,
            ):
                root = Path(directory)
                raw, out = root / "raw/fixture_repo", root / "out"
                raw.mkdir(parents=True)
                issues, prs = raw / "issues.json", raw / "prs.json"
                issues.write_text('[{"number":1,"body":"![img](https://example.com/image.png)"}]', encoding="utf-8")
                prs.write_text("[]", encoding="utf-8")
                process_repo("fixture/repo", root / "raw", out, None)
                original, = load_missing(out)
                stale = out / "fixture_repo/assets/issues/1/002_stale.png"
                stale.parent.mkdir(parents=True)
                stale.write_bytes(b"previous")
                report = out / "fixture_repo/issues/ISSUE-1.md"
                saved = report.read_bytes()
                added = out / "fixture_repo/prs/PR-2.md"
                issues.write_text('[{"number":1,"body":"new body"}]', encoding="utf-8")
                prs.write_text('[{"number":2}]', encoding="utf-8")
                replace = Path.replace
                interrupted = False

                def interrupt(source: Path, target: Path) -> Path:
                    nonlocal interrupted
                    result = replace(source, target)
                    moved = source == stale if operation == "remove" else target == {
                        "replace": report, "create": added, "manifest": original.manifest,
                    }[operation]
                    if moved and not interrupted:
                        interrupted = True
                        raise InterruptedError("after rename")
                    return result

                with patch.object(Path, "replace", interrupt), self.assertRaises(InterruptedError):
                    process_repo("fixture/repo", root / "raw", out, None)
                self.assertEqual(saved, report.read_bytes())
                self.assertFalse(added.exists())
                self.assertEqual(b"previous", stale.read_bytes())
                self.assertEqual([original], load_missing(out))

    def test_partial_export_refreshes_only_included_items_and_their_retries(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch("export_issues_prs.MAX_DOWNLOADS", 0):
            root = Path(directory)
            raw, out = root / "raw/fixture_repo", root / "out"
            raw.mkdir(parents=True)
            issues, prs = raw / "issues.json", raw / "prs.json"
            issues.write_text('[{"number":1,"body":"![old](https://example.com/old.png)"}]', encoding="utf-8")
            prs.write_text('[{"number":2,"body":"![pr](https://example.com/pr.png)"}]', encoding="utf-8")
            process_repo("fixture/repo", root / "raw", out, None)
            issue, pr = load_missing(out)

            markdown = out / "fixture_repo/prs/PR-2.md"
            markdown.write_bytes(markdown.read_bytes() + b"Local notes")
            asset = out / "fixture_repo/assets/prs/2/002_saved.png"
            asset.parent.mkdir(parents=True)
            asset.write_bytes(b"saved image")
            saved = markdown.read_bytes()
            issues.write_text('[{"number":1,"body":"![new](https://example.com/new.png)"},'
                              '{"number":2,"pull_request":{}}]', encoding="utf-8")
            prs.write_text("[]", encoding="utf-8")
            process_repo("fixture/repo", root / "raw", out, None)
            self.assertEqual(saved, markdown.read_bytes())
            self.assertEqual(b"saved image", asset.read_bytes())
            updated = [row.data for row in load_missing(out)]
            self.assertNotIn(issue.data, updated)
            self.assertIn(pr.data, updated)
            self.assertCountEqual(["https://example.com/new.png", pr.data["url"]], [row["url"] for row in updated])

            issues.write_text("[]", encoding="utf-8")
            process_repo("fixture/repo", root / "raw", out, None)
            self.assertEqual(updated, [row.data for row in load_missing(out)])

            issues.write_text('[{"number":1}]', encoding="utf-8")
            prs.write_text('[{"number":2}]', encoding="utf-8")
            process_repo("fixture/repo", root / "raw", out, None)
            self.assertEqual([], load_missing(out))

    def test_partial_export_keeps_valid_retries_after_stale_records(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw/fixture_repo"
            raw.mkdir(parents=True)
            (raw / "issues.json").write_text('[{"number":1}]', encoding="utf-8")
            (raw / "prs.json").write_text("[]", encoding="utf-8")
            manifest = root / "missing_attachments_fixture_repo.jsonl"
            pending = {"url": "https://example.com/image", "repo_slug": "fixture_repo",
                       "local_path": "assets/issues/10/001_image.png"}
            manifest.write_text("\n".join([
                "x" * (MAX_MANIFEST_LINE_CHARS + 1) + json.dumps(pending),
                "stale", json.dumps(pending | {"repo_slug": "another_repo"}),
                json.dumps(pending | {"local_path": "assets/issues/1/001_image.png"}),
                json.dumps(pending).ljust(MAX_MANIFEST_LINE_CHARS),
            ]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "too long"):
                load_missing(root)
            process_repo("fixture/repo", root / "raw", root, None)
            self.assertEqual([pending], [row.data for row in load_missing(root)])

    def test_invalid_issue_and_pr_numbers_fail_before_output(self) -> None:
        for number in ("../../escape", "1", True, 0, -1, 2**53, None):
            for kind in ("issues", "prs"):
                with self.subTest(number=number, kind=kind), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    raw = root / "raw" / "fixture_repo"
                    raw.mkdir(parents=True)
                    for filename in ("issues", "prs"):
                        data = [{"number": number}] if kind == filename else []
                        (raw / f"{filename}.json").write_text(json.dumps(data), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        process_repo("fixture/repo", root / "raw", root / "out", None)
                    self.assertFalse((root / "out").exists())

    def test_manifest_rejects_path_escapes_and_accepts_generated_rows(self) -> None:
        valid = {"url": "https://github.com/user-attachments/assets/id", "repo_slug": "fixture_repo",
                 "local_path": "assets/issues/1/001_image.png"}
        for key, value in (
            ("repo_slug", "../outside"), ("repo_slug", "C:\\outside"),
            ("local_path", "/outside"), ("local_path", "../outside"),
            ("local_path", "assets/issues/1/001_image.png:stream"),
            ("local_path", "assets\\issues\\1\\001_image.png"),
            ("local_path", "assets/issues/1/../../../outside"),
        ):
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                manifest = root / "missing_attachments_fixture.jsonl"
                manifest.write_text(json.dumps(valid | {key: value}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_missing(root)
                manifest.write_text(json.dumps(valid), encoding="utf-8")
                self.assertEqual([valid], [attachment.data for attachment in load_missing(root)])

    def test_large_recovery_batch_preserves_failures_and_advances_across_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = []
            for repo, count in (("fixture_first", 600), ("fixture_second", 501)):
                manifest = root / f"missing_attachments_{repo}.jsonl"
                rows = [json.dumps({"url": f"https://example.com/{repo}/{number}", "repo_slug": repo,
                                    "local_path": f"assets/issues/{number}/001_image.png"}) + "\n"
                        for number in range(1, count + 1)]
                manifest.write_text("".join(rows), encoding="utf-8")
                expected.extend(rows)
            batch = load_missing(root)
            self.assertEqual(1000, len(batch))
            completed: dict[Path, set[str]] = {}
            for attachment in batch[1:]:
                completed.setdefault(attachment.manifest, set()).add(attachment.line)
            self.assertEqual(102, save_remaining(root, completed))
            retry = load_missing(root)
            self.assertEqual([expected[0], *expected[1000:]], [attachment.line for attachment in retry])
            completed = {}
            for attachment in retry:
                completed.setdefault(attachment.manifest, set()).add(attachment.line)
            self.assertEqual(0, save_remaining(root, completed))
            self.assertEqual([], load_missing(root))

    def test_manifest_replace_failure_keeps_pending_rows_and_cleans_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "missing_attachments_fixture.jsonl"
            original = '{"url":"https://example.com/image","repo_slug":"fixture_repo",' \
                       '"local_path":"assets/issues/1/001_image.png"}\n'
            manifest.write_text(original, encoding="utf-8")
            attachment = load_missing(root)[0]
            with patch("os.replace", side_effect=OSError("replace refused")):
                with self.assertRaises(OSError):
                    save_remaining(root, {manifest: {attachment.line}})
            self.assertEqual(original, manifest.read_text(encoding="utf-8"))
            self.assertEqual([manifest], list(root.iterdir()))

    def test_partial_export_cannot_remove_another_items_assets_through_a_directory_link(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw, out = root / "raw/fixture_repo", root / "out"
            raw.mkdir(parents=True)
            (raw / "issues.json").write_text('[{"number":1}]', encoding="utf-8")
            (raw / "prs.json").write_text("[]", encoding="utf-8")
            omitted = out / "fixture_repo/assets/issues/2"
            omitted.mkdir(parents=True)
            asset = omitted / "001_image.png"
            asset.write_bytes(b"private")
            try:
                omitted.with_name("1").symlink_to(omitted, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"Host cannot create symlinks: {exc}")
            with self.assertRaises(ValueError):
                process_repo("fixture/repo", root / "raw", out, None)
            self.assertEqual(b"private", asset.read_bytes())
            self.assertFalse((out / "fixture_repo/issues/ISSUE-1.md").exists())

    def test_symlinked_destination_cannot_escape_output_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output, outside = root / "out", root / "outside"
            output.mkdir()
            outside.mkdir()
            try:
                (output / "fixture_repo").symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"Host cannot create symlinks: {exc}")
            with self.assertRaises(ValueError):
                export_path(output, "fixture_repo/assets/issues/1/001_image.png")
            self.assertEqual([], list(outside.iterdir()))
            foreign = outside / "manifest.jsonl"
            foreign.write_text("private", encoding="utf-8")
            (output / "missing_attachments_fixture.jsonl").symlink_to(foreign)
            with self.assertRaises(ValueError):
                load_missing(output)
            with self.assertRaises(ValueError):
                save_remaining(output, {})
            self.assertEqual("private", foreign.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

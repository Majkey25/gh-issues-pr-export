from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cleanup_img_ext import main
from export_issues_prs import process_repo

PNG = b"\x89PNG\r\n\x1a\nrecovered"


class CleanupImageTest(unittest.TestCase):
    def cleanup(self, root: Path) -> None:
        with patch("sys.argv", ["cleanup", "--export-root", str(root)]):
            self.assertEqual(0, main())

    def test_recovered_image_updates_exported_markdown_relative_to_its_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch("export_issues_prs.MAX_DOWNLOADS", 0):
            root = Path(directory)
            raw, out = root / "raw/fixture_repo", root / "out"
            raw.mkdir(parents=True)
            url = "https://example.com/image"
            example = f"![{url}]({url})"
            notes = (
                f"\\{example} `{example}`\n"
                f"```md\n{example}\n```\n"
                f'<!-- {example} --> <img data-src="{url}">\n'
                f'<img src="{url}" src="{url}/other"> ![figure]({url}(1).png)\n'
                f"~~~md\n{example}\n~~~~\n"
            )
            target = "https://github.com/user-attachments/assets/screen?name=O'Brien"
            body = notes + f'![screen]({target} "Preview") <img alt="{target}" src="{target}">'
            (raw / "issues.json").write_text(json.dumps([{"number": 7, "body": body}]), encoding="utf-8")
            (raw / "prs.json").write_text("[]", encoding="utf-8")
            process_repo("fixture/repo", root / "raw", out, None)
            records = (out / "missing_attachments_fixture_repo.jsonl").read_bytes().splitlines()
            self.assertEqual(1, len(records))
            row = json.loads(records[0])
            self.assertEqual(target, row["url"])
            asset = out / row["repo_slug"] / row["local_path"]
            asset.parent.mkdir(parents=True, exist_ok=True)
            asset.write_bytes(PNG)
            md = out / row["repo_slug"] / row["md_path"]
            original = md.read_bytes()
            self.assertIn(notes, md.read_text(encoding="utf-8"))
            self.assertIn(b'![screen](../assets/issues/7/001_screen.img "Preview")', original)
            self.assertIn(f'<img alt="{target}" src="../assets/issues/7/001_screen.img">'.encode(), original)

            self.cleanup(out)
            self.assertFalse(asset.exists())
            self.assertEqual(PNG, asset.with_suffix(".png").read_bytes())
            self.assertEqual(original.replace(b"001_screen.img", b"001_screen.png"), md.read_bytes())
            saved = md.read_bytes()
            self.cleanup(out)
            self.assertEqual(saved, md.read_bytes())

    def test_only_exact_local_destinations_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            assets = root / "assets"
            assets.mkdir()
            (assets / "001_screen.img").write_bytes(PNG)
            md = root / "notes.md"
            notes = (
                "Local notes: assets/001_screen.img\n"
                "![remote](https://example.com/assets/001_screen.img)\r\n"
                "![backup](assets/001_screen.img.bak)\n"
                '<img src="assets/001_other.img">\n'
                '<img data-src="assets/001_screen.img" src="https://example.com/remote">\n'
                "\\![literal](assets/001_screen.img)\n"
                "`![example](assets/001_screen.img)`\n"
                "```md\n![example](assets/001_screen.img)\n```\n"
            )
            links = '[file](assets/001_screen.img) <img alt="assets/001_screen.img" src="./assets/001_screen.img">'
            md.write_bytes((notes + links).encode())
            self.cleanup(root)
            expected = '[file](assets/001_screen.png) <img alt="assets/001_screen.img" src="./assets/001_screen.png">'
            self.assertEqual((notes + expected).encode(), md.read_bytes())

    def test_collision_and_ambiguous_stale_links_preserve_both_files_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "saved.img").write_bytes(PNG)
            (root / "saved.png").write_bytes(b"keep")
            (root / "ambiguous.jpg").write_bytes(b"first")
            (root / "ambiguous.png").write_bytes(b"second")
            (root / "recovered.gif").write_bytes(b"GIF89a")
            md = root / "export.md"
            unchanged = '![a](saved.img) <img src="saved.img"> <img src="ambiguous.img"> '
            md.write_bytes((unchanged + "![old](recovered.img)").encode())
            self.cleanup(root)
            self.assertEqual(PNG, (root / "saved.img").read_bytes())
            self.assertEqual(b"keep", (root / "saved.png").read_bytes())
            self.assertEqual((unchanged + "![old](recovered.gif)").encode(), md.read_bytes())

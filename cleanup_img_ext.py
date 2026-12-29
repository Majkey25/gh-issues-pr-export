#!/usr/bin/env python3
"""One-time cleanup: rename .img files to real extensions and update Markdown refs."""
from __future__ import annotations

import argparse
import os
import re
from pathlib import Path

from export_issues_prs import MARKDOWN_LITERALS, atomic_text, detect_ext_from_file

# Cleanup also handles ordinary Markdown links, but must leave literal examples and data-src alone.
REFERENCES = re.compile(
    MARKDOWN_LITERALS
    + r"""|(?<![\\!])!?\[[^\[\]]*\]\(\s*(?P<link>[^)\s]+\.img)(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)"""
    r"""|(?<!\\)<img(?=\s)(?:[^<>"']|"[^"]*"|'[^']*')*?\ssrc\s*=\s*"""
    r"""(?P<quote>["']?)(?P<src>[^<>"'\s]+\.img)(?P=quote)(?=\s|/?>)""",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)


def update_markdown(md: Path, extensions: dict[Path, str | None]) -> bool:
    def replace(match: re.Match[str]) -> str:
        original = match[0]
        group = match.lastgroup
        if group not in ("link", "src"):
            return original
        url = match[group]
        if url.startswith("/") or re.search(r"[:\\?#]", url):
            return original
        ext = extensions.get(Path(os.path.normpath(md.parent / url)))
        if not ext:
            return original
        end = match.end(group) - match.start()
        return original[:end - 4] + ext + original[end:]

    text = md.read_bytes().decode("utf-8", errors="surrogateescape")
    if ".img" not in text.lower():
        return False
    updated = REFERENCES.sub(replace, text)
    if updated == text:
        return False
    with atomic_text(md) as output:
        output.buffer.write(updated.encode("utf-8", errors="surrogateescape"))
    return True


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--export-root", default="export", help="Export root (default: export)")
    p.add_argument("--debug", action="store_true", help="Debug output")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    root = Path(args.export_root).resolve()
    if not root.exists():
        print(f"Export root not found: {root}")
        return 1

    extensions: dict[Path, str | None] = {}
    images: list[Path] = []
    markdown: list[Path] = []
    for path in root.rglob("*"):
        suffix = path.suffix.lower()
        if suffix not in (".img", ".md", ".png", ".jpg", ".jpeg", ".gif", ".webp"):
            continue
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
            continue
        if suffix == ".md":
            markdown.append(path)
        elif suffix == ".img":
            images.append(path)
        else:
            # Repair an earlier run only if there is one exact sibling and the original is gone.
            old = path.with_suffix(".img")
            if not os.path.lexists(old):
                extensions[old] = path.suffix if old not in extensions else None

    renamed = 0
    for img in images:
        ext = detect_ext_from_file(img)
        if not ext:
            continue
        new_path = img.with_suffix(ext)
        if os.path.lexists(new_path):
            continue
        try:
            img.rename(new_path)
        except OSError:
            continue
        extensions[img] = ext
        renamed += 1

    updated_files = 0
    for md in markdown:
        if update_markdown(md, extensions):
            updated_files += 1
            if args.debug:
                print(f"[DEBUG] Updated {md}")

    if renamed:
        print(f"Renamed {renamed} files and updated Markdown references in {updated_files} files.")
    else:
        print(f"No .img files renamed. Updated Markdown references in {updated_files} files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

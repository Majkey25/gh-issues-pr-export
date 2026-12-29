#!/usr/bin/env python3
"""Generate Markdown exports for GitHub issues and PRs from raw gh api JSON.

Expected raw layout (per repo slug "OWNER_REPO"):
  export/raw/OWNER_REPO/issues.json
  export/raw/OWNER_REPO/prs.json
  export/raw/OWNER_REPO/issue_comments/ISSUE-<number>.json
  export/raw/OWNER_REPO/pr_issue_comments/PR-<number>.json
  export/raw/OWNER_REPO/pr_review_comments/PR-<number>.json

Outputs (per repo slug under --out-root):
  <out-root>/OWNER_REPO/issues/ISSUE-<number>.md
  <out-root>/OWNER_REPO/prs/PR-<number>.md
  <out-root>/OWNER_REPO/assets/issues/<number>/...
  <out-root>/OWNER_REPO/assets/prs/<number>/...
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Generator, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from datetime import datetime
from http.client import HTTPConnection
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urljoin, urlsplit

MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_DOWNLOADS = 1000
MAX_MANIFEST_LINE_CHARS = 64 * 1024
DOWNLOAD_TIMEOUT = 30
EXPORT_TIMEOUT = 15 * 60
RAW_INCOMPLETE = ".gh-export-incomplete"
MAX_DISCUSSION_BATCH_BYTES = 16 * 1024 * 1024

# Export and recovery must skip the same examples. Closing fences can be longer than the opening fence.
MARKDOWN_LITERALS = (
    r"^ {0,3}(?P<backticks>`{3,})[^`\n]*(?:\n|\Z).*?(?:^ {0,3}(?P=backticks)`*[ \t]*\r?$|\Z)"
    r"|^ {0,3}(?P<tildes>~{3,}).*?(?:^ {0,3}(?P=tildes)~*[ \t]*\r?$|\Z)"
    r"|(?<!`)(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)|<!--.*?-->"
)
# Consume quoted attributes whole and require exactly one src, excluding data-src.
OTHER_ATTRIBUTES = r"""(?:[^<>"'\s]|\s(?!src\s*=)|"[^"]*"|'[^']*')*"""
IMG_PATTERN = re.compile(
    MARKDOWN_LITERALS
    + r"""|(?<!\\)!\[[^\[\]]*\]\(\s*(?P<md_url>[^()\\\s<>]+)(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)"""
    rf"""|(?<!\\)<img(?=\s){OTHER_ATTRIBUTES}\ssrc\s*=\s*"""
    r"""(?:"(?P<double_src>[^"<>\s]+)"|'(?P<single_src>[^'<>\s]+)'|(?P<bare_src>[^<>"'\s]+))"""
    rf"(?=\s|/?>){OTHER_ATTRIBUTES}>",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)

PR_CONTEXT_PATTERN = re.compile(
    r"(?i)(?:\bpr\b|\bpull\s+request\b|\bpull\b|\bmerge\b)\s*#(?P<num>\d+)"
)
PR_URL_PATTERN_TEMPLATE = r"https?://github\.com/{owner}/{repo}/pull/(?P<num>\d+)"

ISSUE_FIX_PATTERN = re.compile(
    r"(?i)\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\s+(?:(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+))?#(?P<num>\d+)"
)


def eprint(*args: Any) -> None:
    print(*args, file=sys.stderr)


def slugify_repo(repo: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(
        part in {".", ".."} for part in repo.split("/")
    ):
        raise ValueError("Invalid repository name")
    return repo.replace("/", "_")


def export_path(root: Path, relative: str) -> Path:
    parts = relative.split("/")
    if any(
        not part or part in {".", ".."} or part.endswith((".", " "))
        or re.search(r'[\\:<>"|?*\x00-\x1f]', part)
        or re.fullmatch(r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part)
        for part in parts
    ):
        raise ValueError("Invalid export path")
    target = root.joinpath(*parts)
    # A link to a sibling folder can redirect a refresh into an omitted item's assets.
    if target.resolve() != root.resolve().joinpath(*parts):
        raise ValueError("Export path redirects to another location")
    return target


def item_number(value: Any) -> int:
    if type(value) is not int or not 0 < value <= 2**53 - 1:
        raise ValueError("Issue/PR number must be a positive integer")
    return value


def load_rows(path: Path, *, comments: bool = False) -> list[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in {path}. Fetch the repository again.") from exc
    if comments and isinstance(data, dict):
        for key in ("comments", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise ValueError(f"Expected a list of objects in {path}. Fetch the repository again.")
    for row in data:
        if (comments and "body" not in row) or (row.get("body") is not None and not isinstance(row["body"], str)):
            raise ValueError(f"Invalid body in {path}. Fetch the repository again.")
    if not comments and len({item_number(row.get("number")) for row in data}) != len(data):
        raise ValueError(f"Duplicate issue or PR number in {path}. Fetch the repository again.")
    return data


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


@contextmanager
def atomic_text(path: Path) -> Generator[TextIO, None, None]:
    ensure_dir(path.parent)
    descriptor, name = tempfile.mkstemp(dir=path.parent, suffix=".part")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            yield stream
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def manifest_lines(path: Path, *, skip_oversized: bool = False) -> Iterator[str]:
    with path.open(encoding="utf-8") as stream:
        while line := stream.readline(MAX_MANIFEST_LINE_CHARS + 1):
            if len(line) <= MAX_MANIFEST_LINE_CHARS:
                yield line
            elif not skip_oversized:
                raise ValueError("Attachment manifest line is too long")
            else:
                while line and not line.endswith("\n"):
                    line = stream.readline(MAX_MANIFEST_LINE_CHARS + 1)


def parse_attachment(line: str) -> dict[str, str]:
    row = json.loads(line)
    if not isinstance(row, dict) or any(
        not isinstance(row.get(key), str) for key in ("url", "repo_slug", "local_path")
    ) or any(not isinstance(value, str) for value in row.values()):
        raise ValueError("Invalid attachment manifest row")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+_[A-Za-z0-9_.-]+", row["repo_slug"]):
        raise ValueError("Invalid attachment repository slug")
    if not re.fullmatch(r"assets/(?:issues|prs)/[1-9][0-9]*/[0-9]{3,}_[A-Za-z0-9._-]+", row["local_path"]):
        raise ValueError("Invalid attachment asset path")
    return row


def omitted_attachments(path: Path, slug: str, issue_numbers: set[int], pr_numbers: set[int]) -> Iterator[str]:
    if not path.exists():
        return
    for line in manifest_lines(path, skip_oversized=True):
        try:
            row = parse_attachment(line)
            # Recovery uses the destination path, even for rows without kind or number metadata.
            _, kind, number, _ = row["local_path"].split("/")
            refreshed = int(number) in (issue_numbers if kind == "issues" else pr_numbers)
        except ValueError:
            # A fresh export replaces stale, unreadable records.
            continue
        if row["repo_slug"] == slug and not refreshed:
            yield line


def sanitize_name(name: str) -> str:
    # ASCII-only safe filenames
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    cleaned = cleaned.strip("_")
    return cleaned or "image"


def filename_from_url(url: str, index: int) -> str:
    parsed = urlsplit(url)
    base = os.path.basename(parsed.path)
    if not base:
        base = "image"
    name, ext = os.path.splitext(base)
    name = sanitize_name(name)[:40]
    ext = sanitize_name(ext.lower()) if ext else ""
    if not ext or ext == "." or len(ext) > 10:
        ext = ".img"
    return f"{index:03d}_{name}{ext}"


def detect_ext_from_file(path: Path) -> str | None:
    try:
        with path.open("rb") as stream:
            data = stream.read(12)
    except Exception:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return ".gif"
    if len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def get_auth_token() -> str | None:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token.strip()
    # Try gh auth token if available
    try:
        result = subprocess.run(
            ["gh", "auth", "token"],
            check=True,
            capture_output=True,
            text=True,
        )
        token = result.stdout.strip()
        return token or None
    except Exception:
        return None


def _candidate_urls(url: str) -> list[str]:
    # Some GitHub attachment URLs require a download hint to avoid 400
    parsed = urlsplit(url)
    if parsed.netloc.lower() == "github.com" and parsed.path.startswith("/user-attachments/assets/"):
        if "download=1" not in parsed.query:
            return [url, url + ("&" if parsed.query else "?") + "download=1"]
    return [url]


def _is_user_attachment(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.netloc.lower() == "github.com" and parsed.path.startswith("/user-attachments/assets/")


class DownloadBudget:
    def __init__(self) -> None:
        self.count = 0
        self.bytes = 0
        self.deadline = time.monotonic() + EXPORT_TIMEOUT


def public_connection(url: str) -> HTTPConnection:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Only public HTTP(S) image URLs are allowed")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    for _, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("Non-public image destination refused")
    if not addresses:
        raise OSError("Image destination has no addresses")
    # Connect to the checked address, so a second DNS lookup cannot change the destination.
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    last_error: OSError | None = None
    for family, kind, protocol, _, address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Image connection time limit exceeded")
        sock = socket.socket(family, kind, protocol)
        try:
            sock.settimeout(remaining)
            sock.connect(address)
            connection = HTTPConnection(parsed.hostname, port, timeout=DOWNLOAD_TIMEOUT)
            if parsed.scheme == "https":
                context = ssl.create_default_context()
                context.set_alpn_protocols(["http/1.1"])
                sock = context.wrap_socket(sock, server_hostname=parsed.hostname)
            connection.sock = sock
            return connection
        except OSError as exc:
            last_error = exc
            sock.close()
    raise OSError("Could not connect to image destination") from last_error


def download_image(
    url: str, path: Path, token: str | None, budget: DownloadBudget | None = None, *, cookie: str = "",
) -> bool:
    budget = budget if budget is not None else DownloadBudget()
    if budget.count >= MAX_DOWNLOADS or budget.bytes >= MAX_DOWNLOAD_BYTES or time.monotonic() >= budget.deadline:
        return False
    budget.count += 1
    ensure_dir(path.parent)
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, suffix=".part")
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        last_exc: Exception | None = None
        for candidate in _candidate_urls(url):
            try:
                for redirects in range(6):
                    if time.monotonic() >= budget.deadline:
                        raise TimeoutError("Export download time limit exceeded")
                    parsed = urlsplit(candidate)
                    headers = {"User-Agent": "gh-issue-export/1.0", "Accept": "application/octet-stream"}
                    if redirects == 0 and parsed.scheme == "https":
                        if token and parsed.hostname in {"github.com", "api.github.com"}:
                            headers["Authorization"] = f"token {token}"
                        if cookie and parsed.hostname == "github.com":
                            headers["Cookie"] = cookie
                    connection = public_connection(candidate)
                    sock = connection.sock

                    def interrupt(sock: socket.socket | None = sock) -> None:
                        try:
                            if sock is not None:
                                sock.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

                    request_deadline = min(time.monotonic() + DOWNLOAD_TIMEOUT, budget.deadline)
                    timer = threading.Timer(max(0, request_deadline - time.monotonic()), interrupt)
                    timer.daemon = True
                    timer.start()
                    try:
                        endpoint = parsed.path or "/"
                        if parsed.query:
                            endpoint += f"?{parsed.query}"
                        connection.request("GET", endpoint, headers=headers)
                        with connection.getresponse() as resp:
                            if resp.status in {301, 302, 303, 307, 308}:
                                location = resp.getheader("Location")
                                if not location or redirects == 5:
                                    raise ValueError("Invalid or excessive image redirects")
                                candidate = urljoin(candidate, location)
                                continue
                            if resp.status != 200:
                                raise OSError(f"Image HTTP status {resp.status}")
                            length = resp.getheader("Content-Length")
                            remaining = min(MAX_IMAGE_BYTES, MAX_DOWNLOAD_BYTES - budget.bytes)
                            if length is not None and not 0 < int(length) <= remaining:
                                raise ValueError("Image response exceeds byte limit or is empty")
                            size = 0
                            with temporary.open("wb") as output:
                                while chunk := resp.read1(min(64 * 1024, remaining - size + 1)):
                                    size += len(chunk)
                                    budget.bytes += len(chunk)
                                    if size > remaining or time.monotonic() >= request_deadline:
                                        raise ValueError("Image download budget exceeded")
                                    output.write(chunk)
                            if time.monotonic() >= request_deadline:
                                raise TimeoutError("Image response time limit exceeded")
                            if size == 0 or (length is not None and size != int(length)):
                                raise OSError("Empty or incomplete image response")
                        temporary.replace(path)
                        return True
                    finally:
                        timer.cancel()
                        connection.close()
            except Exception as exc:
                last_exc = exc
                continue
        if not _is_user_attachment(url):
            eprint(f"WARN: Image download failed ({type(last_exc).__name__}). Check the attachment retry list.")
        return False
    finally:
        temporary.unlink(missing_ok=True)


class ImageStats:
    def __init__(self) -> None:
        self.attempted = 0
        self.downloaded = 0
        self.failed = 0
        self.missing: list[dict[str, str]] = []
        self.budget = DownloadBudget()


class ImageTracker:
    def __init__(
        self,
        assets_dir: Path,
        md_dir: Path,
        token: str | None,
        stats: ImageStats,
        missing_cb,
    ) -> None:
        self.assets_dir = assets_dir
        self.md_dir = md_dir
        self.token = token
        self.stats = stats
        self.missing_cb = missing_cb
        self.counter = 0
        self.url_to_rel: dict[str, str] = {}

    def get_local(self, url: str) -> str:
        if url in self.url_to_rel:
            return self.url_to_rel[url]
        self.counter += 1
        self.stats.attempted += 1
        filename = filename_from_url(url, self.counter)
        abs_path = export_path(self.assets_dir, filename)
        ok = download_image(url, abs_path, self.token, self.stats.budget)
        if not ok:
            self.stats.failed += 1
            rel = os.path.relpath(abs_path, self.md_dir)
            rel = rel.replace(os.sep, "/")
            self.url_to_rel[url] = rel
            if self.missing_cb:
                self.missing_cb(url, rel)
            return rel
        # If extension is .img, try to detect real type and rename
        if abs_path.suffix.lower() == ".img":
            real_ext = detect_ext_from_file(abs_path)
            if real_ext:
                new_path = export_path(self.assets_dir, abs_path.with_suffix(real_ext).name)
                try:
                    abs_path.replace(new_path)
                    abs_path = new_path
                except Exception:
                    # If rename fails, keep .img
                    pass
        self.stats.downloaded += 1
        rel = os.path.relpath(abs_path, self.md_dir)
        rel = rel.replace(os.sep, "/")
        self.url_to_rel[url] = rel
        return rel


def replace_images(text: str, tracker: ImageTracker) -> str:
    if not text:
        return ""
    if "![" not in text and "<" not in text:
        return text

    def repl(match: re.Match[str]) -> str:
        group = match.lastgroup
        if group not in ("md_url", "double_src", "single_src", "bare_src"):
            return match[0]
        url = match[group]
        if not url.startswith(("http://", "https://")):
            return match[0]
        start, end = match.span(group)
        return text[match.start():start] + tracker.get_local(url) + text[end:match.end()]

    return IMG_PATTERN.sub(repl, text)


def parse_iso(dt: str) -> tuple[str, float]:
    if not dt:
        return ("", float("inf"))
    # REST uses ISO 8601 with Z; string sort works, but we want numeric
    try:
        if dt.endswith("Z"):
            d = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        else:
            d = datetime.fromisoformat(dt)
        return (dt, d.timestamp())
    except Exception:
        return (dt, float("inf"))


def sort_comments(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    indexed = []
    for idx, c in enumerate(comments):
        _, ts = parse_iso(c.get("created_at") or c.get("createdAt") or "")
        indexed.append((ts, idx, c))
    indexed.sort(key=lambda x: (x[0], x[1]))
    return [c for _, _, c in indexed]


def get_author_login(comment: Mapping[str, Any]) -> str:
    user = comment.get("user")
    if isinstance(user, Mapping):
        login = user.get("login")
        if isinstance(login, str) and login:
            return login

    author = comment.get("author")
    if isinstance(author, Mapping):
        login = author.get("login")
        if isinstance(login, str) and login:
            return login
    if isinstance(author, str) and author:
        return author
    return "unknown"


def extract_issue_fields(issue: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": item_number(issue.get("number")),
        "title": issue.get("title") or "",
        "url": issue.get("html_url") or issue.get("url") or "",
        "state": (issue.get("state") or "").upper(),
        "created_at": issue.get("created_at") or issue.get("createdAt") or "",
        "updated_at": issue.get("updated_at") or issue.get("updatedAt") or "",
        "body": issue.get("body") or "",
    }


def extract_pr_fields(pr: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": item_number(pr.get("number")),
        "title": pr.get("title") or "",
        "url": pr.get("html_url") or pr.get("url") or "",
        "state": (pr.get("state") or "").upper(),
        "created_at": pr.get("created_at") or pr.get("createdAt") or "",
        "updated_at": pr.get("updated_at") or pr.get("updatedAt") or "",
        "body": pr.get("body") or "",
    }


def load_comments(path: Path, *, required: bool = False) -> list[dict[str, Any]]:
    try:
        return load_rows(path, comments=True)
    except FileNotFoundError:
        if required:
            raise
        return []


def find_related_prs(texts: Iterable[str], pr_numbers: set, owner: str, repo: str) -> list[int]:
    related = set()
    url_pat = re.compile(PR_URL_PATTERN_TEMPLATE.format(owner=re.escape(owner), repo=re.escape(repo)), re.IGNORECASE)
    for text in texts:
        if not text:
            continue
        for m in url_pat.finditer(text):
            num = int(m.group("num"))
            if num in pr_numbers:
                related.add(num)
        for m in PR_CONTEXT_PATTERN.finditer(text):
            num = int(m.group("num"))
            if num in pr_numbers:
                related.add(num)
    return sorted(related)


def find_related_issues(pr_body: str, issue_numbers: set, owner: str, repo: str) -> list[int]:
    related = set()
    if not pr_body:
        return []
    for m in ISSUE_FIX_PATTERN.finditer(pr_body):
        num = int(m.group("num"))
        m_owner = m.group("owner")
        m_repo = m.group("repo")
        if m_owner and m_repo:
            if m_owner.lower() != owner.lower() or m_repo.lower() != repo.lower():
                continue
        if num in issue_numbers:
            related.add(num)
    return sorted(related)


def format_related_links(numbers: list[int], base_url: str, label: str) -> str:
    if not numbers:
        return "_None_"
    lines = []
    for num in numbers:
        url = f"{base_url}/{num}"
        lines.append(f"- [{label} #{num}]({url})")
    return "\n".join(lines)


def _stage_markdown(staged: Path, previous_dir: Path, content: str) -> None:
    # Compare the exact bytes that the text writer would publish, including Windows newlines.
    previous = export_path(previous_dir, staged.name)
    try:
        info = previous.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular export file at {previous}")
        if info.st_nlink == 1:
            data = content.replace("\n", os.linesep).encode("utf-8")
            if info.st_size == len(data):
                try:
                    with previous.open("rb") as stream:
                        if stream.read(len(data) + 1) == data:
                            return
                except PermissionError:
                    # The directory may still permit replacement of an unreadable file.
                    pass
    with atomic_text(staged) as output:
        output.write(content)


def write_issue_md(
    issue: dict[str, Any],
    comments: list[dict[str, Any]],
    out_dir: Path,
    previous_dir: Path,
    assets_root: Path,
    related_prs: list[int],
    repo_url: str,
    token: str | None,
    stats: ImageStats,
    missing_cb,
) -> None:
    num = item_number(issue["number"])
    tracker = ImageTracker(assets_root / str(num), out_dir, token, stats, missing_cb)

    desc = replace_images(issue["body"], tracker)
    if not desc.strip():
        desc = "_No description_"

    comments_sorted = sort_comments(comments)

    comment_blocks = []
    for c in comments_sorted:
        author = get_author_login(c)
        created = c.get("created_at") or c.get("createdAt") or ""
        body = c.get("body") or ""
        body = replace_images(body, tracker)
        if not body.strip():
            body = "_No content_"
        comment_blocks.append(f"### {author} | {created}\n\n{body}")

    related_section = format_related_links(related_prs, f"{repo_url}/pull", "PR")

    content = [
        f"# Issue #{num}: {issue['title']}",
        "",
        "- URL: " + issue["url"],
        "- State: " + issue["state"],
        "- Created: " + issue["created_at"],
        "- Updated: " + issue["updated_at"],
        "",
        "## Description",
        "",
        desc,
        "",
        "## Related PRs",
        "",
        related_section,
        "",
        "## Comments",
        "",
        "\n\n".join(comment_blocks) if comment_blocks else "_No comments_",
        "",
    ]

    _stage_markdown(out_dir / f"ISSUE-{num}.md", previous_dir, "\n".join(content))


def write_pr_md(
    pr: dict[str, Any],
    issue_comments: list[dict[str, Any]],
    review_comments: list[dict[str, Any]],
    out_dir: Path,
    previous_dir: Path,
    assets_root: Path,
    related_issues: list[int],
    repo_url: str,
    token: str | None,
    stats: ImageStats,
    missing_cb,
) -> None:
    num = item_number(pr["number"])
    tracker = ImageTracker(assets_root / str(num), out_dir, token, stats, missing_cb)

    desc = replace_images(pr["body"], tracker)
    if not desc.strip():
        desc = "_No description_"

    combined_comments = []
    combined_comments.extend(issue_comments or [])
    combined_comments.extend(review_comments or [])
    combined_sorted = sort_comments(combined_comments)

    comment_blocks = []
    for c in combined_sorted:
        author = get_author_login(c)
        created = c.get("created_at") or c.get("createdAt") or ""
        body = c.get("body") or ""
        body = replace_images(body, tracker)
        if not body.strip():
            body = "_No content_"
        comment_blocks.append(f"### {author} | {created}\n\n{body}")

    related_section = format_related_links(related_issues, f"{repo_url}/issues", "Issue")

    content = [
        f"# PR #{num}: {pr['title']}",
        "",
        "- URL: " + pr["url"],
        "- State: " + pr["state"],
        "- Created: " + pr["created_at"],
        "- Updated: " + pr["updated_at"],
        "",
        "## Description",
        "",
        desc,
        "",
        "## Related Issues",
        "",
        related_section,
        "",
        "## Comments",
        "",
        "\n\n".join(comment_blocks) if comment_blocks else "_No comments_",
        "",
    ]

    _stage_markdown(out_dir / f"PR-{num}.md", previous_dir, "\n".join(content))


def _batch_discussions(
    repo: str, issues: list[dict[str, Any]], prs: list[dict[str, Any]], directory: Path,
) -> dict[int, list[dict[str, Any]]] | None:
    # Bound the index and payload. Require at least eight requests and a twofold page saving.
    if not 8 <= len(issues) <= 10_000 or len(prs) > len(issues):
        return None
    counts: dict[int, int] = {}
    for issue in issues:
        count = issue.get("comments")
        if type(count) is not int or count < 0:
            return None
        counts[issue["number"]] = count
    active = sum(bool(n) for n in counts.values())
    if active < 8 or sum(counts.values()) > min(5_000, 100 * (active // 2)):
        return None
    pulls = {row["number"] for row in issues if "pull_request" in row}
    if pulls != {pr["number"] for pr in prs} or any(
        "comments" in pr and (type(pr["comments"]) is not int or pr["comments"] != counts[pr["number"]])
        for pr in prs
    ):
        return None

    api = f"https://api.github.com/repos/{repo.lower()}/issues"
    if any("url" in row and str(row["url"]).lower() != f"{api}/{row['number']}" for row in issues):
        return None  # Keep per-item requests for other hosts and repository redirects.

    path = directory / "discussions.json"
    args = ["gh", "api", "-X", "GET", f"repos/{repo}/issues/comments", "-f", "per_page=100", "--paginate"]
    with path.open("wb") as stream:
        subprocess.run(args, stdout=stream, check=True)
    if path.stat().st_size > MAX_DISCUSSION_BATCH_BYTES:
        return None

    # Both endpoints return ascending IDs. Reject overlapping pages and ambiguous joins.
    target = re.compile(re.escape(api) + r"/([1-9][0-9]*)", re.ASCII | re.IGNORECASE)
    grouped: dict[int, list[dict[str, Any]]] = {n: [] for n in counts}
    previous = 0
    comments = load_rows(path, comments=True)
    for row in comments:
        url = row.get("issue_url")
        match = target.fullmatch(url) if isinstance(url, str) else None
        comment_id = row.get("id")
        if match is None or type(comment_id) is not int or comment_id <= previous:
            raise ValueError("Invalid issue URL or comment ID in repository discussions")
        previous = comment_id
        number = int(match[1])
        # A new issue or PR can receive comments after we list the items to export.
        if number not in counts:
            continue
        kind = "pull" if number in pulls else "issues"
        html = f"https://github.com/{repo.lower()}/{kind}/{number}#issuecomment-{comment_id}"
        if ("url" in row and str(row["url"]).lower() != f"{api}/comments/{comment_id}") or (
            "html_url" in row and str(row["html_url"]).lower() != html
        ):
            raise ValueError("Conflicting comment URLs in repository discussions")
        grouped[number].append(row)

    # A deletion can shift a row across pages. A later reply could then hide the
    # missing row from a count check. A reply older than an update we had already
    # seen when listing this issue cannot be new. Later pages cannot prove that.
    if len(comments) > 100:
        latest_update = ""
        timestamp = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
        for issue in issues:
            number = issue["number"]
            updated = issue.get("updated_at")
            if not isinstance(updated, str) or not timestamp.fullmatch(updated):
                if grouped[number]:
                    del grouped[number]
                continue
            latest_update = max(latest_update, updated)
            for comment in grouped[number]:
                created = comment.get("created_at")
                if not isinstance(created, str) or not timestamp.fullmatch(created) or created >= latest_update:
                    del grouped[number]
                    break

    # Fetch changed discussions individually, including those that were initially empty.
    return {n: rows for n, rows in grouped.items() if len(rows) == counts[n]}


def fetch_repo(repo: str, raw_root: Path) -> None:
    slug = slugify_repo(repo)
    raw_dir = export_path(raw_root, slug)
    ensure_dir(raw_root)
    with tempfile.TemporaryDirectory(dir=raw_root) as directory:
        staged: list[tuple[Path, Path]] = []

        def fetch(
            endpoint: str, relative: str, *, comments: bool = False, snapshot: list[dict[str, Any]] | None = None,
        ) -> list[dict[str, Any]]:
            target = export_path(raw_dir, relative)
            args = ["gh", "api", "-X", "GET", f"repos/{repo}/{endpoint}", "-f", "per_page=100", "--paginate"]
            if not comments:
                args.extend(["-f", "state=all"])
            with tempfile.NamedTemporaryFile(dir=directory, suffix=f"-{target.name}", delete=False) as stream:
                if snapshot is not None:
                    # Publish empty snapshots too, replacing any previously downloaded comments.
                    stream.write(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode())
                else:
                    subprocess.run(args, stdout=stream, check=True)
            path = Path(stream.name)
            rows = snapshot if snapshot is not None else load_rows(path, comments=comments)
            staged.append((path, target))
            return rows

        print(f"==> Fetching issues for {repo}", flush=True)
        issues = fetch("issues", "issues.json")
        print(f"==> Fetching PRs for {repo}", flush=True)
        prs = fetch("pulls", "prs.json")

        # The issues list includes PR discussions. Never infer zero from an absent or invalid count.
        def is_zero(count: object) -> bool:
            return type(count) is int and count == 0

        print(f"==> Fetching issue comments for {repo}", flush=True)
        discussions = _batch_discussions(repo, issues, prs, Path(directory))
        if discussions is None:
            empty = (row["number"] for row in issues if is_zero(row.get("comments")))
            discussions = dict.fromkeys(empty, [])
            for pr in prs:
                if "comments" in pr and not is_zero(pr["comments"]):
                    discussions.pop(pr["number"], None)
        for issue in issues:
            if "pull_request" not in issue:
                number = issue["number"]
                fetch(
                    f"issues/{number}/comments", f"issue_comments/ISSUE-{number}.json",
                    comments=True, snapshot=discussions.get(number),
                )
        print(f"==> Fetching PR comments for {repo}", flush=True)
        for pr in prs:
            number = pr["number"]
            fetch(
                f"issues/{number}/comments", f"pr_issue_comments/PR-{number}.json",
                comments=True, snapshot=discussions.get(number),
            )
            fetch(
                f"pulls/{number}/comments", f"pr_review_comments/PR-{number}.json",
                comments=True, snapshot=[] if is_zero(pr.get("review_comments")) else None,
            )

        # A stopped multi-file replacement must not look like a complete offline snapshot.
        for folder in ("issue_comments", "pr_issue_comments", "pr_review_comments"):
            ensure_dir(export_path(raw_dir, folder))
        marker = export_path(raw_dir, RAW_INCOMPLETE)
        marker.touch()
        for path, target in staged:
            os.replace(path, target)
        marker.unlink()


def process_repo(repo: str, raw_root: Path, out_root: Path, token: str | None) -> None:
    slug = slugify_repo(repo)
    raw_dir = raw_root / slug
    if (raw_dir / RAW_INCOMPLETE).exists():
        raise ValueError(f"Raw export for {repo} was interrupted. Fetch the repository again.")

    issues_path = raw_dir / "issues.json"
    prs_path = raw_dir / "prs.json"
    if not issues_path.exists() or not prs_path.exists():
        raise FileNotFoundError(f"Missing raw files for {repo}. Expected {issues_path} and {prs_path}.")

    issues_raw = load_rows(issues_path)
    prs_raw = load_rows(prs_path)
    repo_dir = export_path(out_root, slug)
    missing_path = export_path(out_root, f"missing_attachments_{slug}.jsonl")
    ensure_dir(out_root)
    with tempfile.TemporaryDirectory(dir=out_root) as directory:
        staged = Path(directory)
        issue_numbers, pr_numbers = _stage_repo(
            repo, raw_dir, staged, repo_dir, token, issues_raw, prs_raw, missing_path,
        )
        _publish_repo(staged, repo_dir, issue_numbers, pr_numbers, missing_path)
    if missing_path.stat().st_size:
        print(f"[{repo}] Missing attachments list: {missing_path}", flush=True)


def _stage_repo(
    repo: str, raw_dir: Path, staged: Path, repo_dir: Path, token: str | None,
    issues_raw: list[dict[str, Any]], prs_raw: list[dict[str, Any]], missing_path: Path,
) -> tuple[set[int], set[int]]:
    owner, name = repo.split("/", 1)
    slug = slugify_repo(repo)
    # GitHub's issues list also carries discussion counts for pull requests.
    discussions = {row["number"] for rows in (issues_raw, prs_raw) for row in rows if row.get("comments")}
    reviews = {pr["number"] for pr in prs_raw if pr.get("review_comments")}

    issues = [extract_issue_fields(i) for i in issues_raw if "pull_request" not in i]
    prs = [extract_pr_fields(p) for p in prs_raw]

    issue_numbers = {i["number"] for i in issues if i.get("number") is not None}
    pr_numbers = {p["number"] for p in prs if p.get("number") is not None}

    repo_url = f"https://github.com/{owner}/{name}"

    issues_dir = staged / "issues"
    prs_dir = staged / "prs"
    issues_dir.mkdir()
    prs_dir.mkdir()
    previous_issues = export_path(repo_dir, "issues")
    previous_prs = export_path(repo_dir, "prs")
    assets_issues = staged / "assets/issues"
    assets_prs = staged / "assets/prs"

    issue_comments_dir = raw_dir / "issue_comments"
    pr_issue_comments_dir = raw_dir / "pr_issue_comments"
    pr_review_comments_dir = raw_dir / "pr_review_comments"

    stats = ImageStats()
    missing: list[dict[str, str]] = []
    total_items = len(issues) + len(prs)
    processed = 0
    last_percent = -1

    def maybe_log_progress() -> None:
        nonlocal last_percent, processed
        if total_items == 0:
            return
        percent = int((processed / total_items) * 100)
        # Log at 5% increments
        if percent // 5 != last_percent // 5:
            print(f"[{repo}] Progress: {percent}% ({processed}/{total_items})", flush=True)
            last_percent = percent

    def make_missing_cb(kind: str, number: int):
        def _cb(url: str, rel_path: str) -> None:
            missing.append(
                {
                    "repo": repo,
                    "repo_slug": slug,
                    "kind": kind,
                    "number": str(number),
                    "url": url,
                    "local_path": rel_path.replace("../", ""),
                    "md_path": f"{kind}s/{kind.upper()}-{number}.md",
                }
            )
        return _cb

    for issue in issues:
        num = issue["number"]
        comments_path = issue_comments_dir / f"ISSUE-{num}.json"
        comments = load_comments(comments_path, required=num in discussions)
        related_prs = find_related_prs(
            [issue.get("body") or ""] + [c.get("body") or "" for c in comments],
            pr_numbers,
            owner,
            name,
        )
        write_issue_md(
            issue,
            comments,
            issues_dir,
            previous_issues,
            assets_issues,
            related_prs,
            repo_url,
            token,
            stats,
            make_missing_cb("issue", num),
        )
        processed += 1
        maybe_log_progress()

    for pr in prs:
        num = pr["number"]
        issue_comments_path = pr_issue_comments_dir / f"PR-{num}.json"
        review_comments_path = pr_review_comments_dir / f"PR-{num}.json"
        issue_comments = load_comments(issue_comments_path, required=num in discussions)
        review_comments = load_comments(review_comments_path, required=num in reviews)
        related_issues = find_related_issues(pr.get("body") or "", issue_numbers, owner, name)
        write_pr_md(
            pr,
            issue_comments,
            review_comments,
            prs_dir,
            previous_prs,
            assets_prs,
            related_issues,
            repo_url,
            token,
            stats,
            make_missing_cb("pr", num),
        )
        processed += 1
        maybe_log_progress()

    print(
        f"[{repo}] Images: downloaded {stats.downloaded}/{stats.attempted} "
        f"({stats.failed} failed)",
        flush=True,
    )
    with atomic_text(staged / missing_path.name) as f:
        for row in missing:
            line = json.dumps(row, ensure_ascii=False) + "\n"
            if len(line) > MAX_MANIFEST_LINE_CHARS:
                raise ValueError(
                    f"Attachment retry for {row['md_path']} exceeds {MAX_MANIFEST_LINE_CHARS} characters. "
                    "Shorten the image URL and export again."
                )
            f.write(line)
        # Preserve a final record without a newline, even at the recovery line limit.
        f.writelines(omitted_attachments(missing_path, slug, issue_numbers, pr_numbers))
    return issue_numbers, pr_numbers


def _publish_repo(
    staged: Path, repo_dir: Path, issues: set[int], prs: set[int], missing_path: Path,
) -> None:
    # Keep replaced files until the matching retry list is installed. Never swap a
    # whole export directory: it may also contain omitted items or local notes.
    backups = Path(tempfile.mkdtemp(dir=missing_path.parent))
    rollback = ExitStack()

    def prepare_dir(path: Path) -> None:
        if not path.exists():
            prepare_dir(path.parent)
            path.mkdir()
            rollback.callback(path.rmdir)

    def undo_move(origin: Path, target: Path, saved: Path | None) -> None:
        # A signal can arrive as replace returns. The origin disappears only after the rename.
        if origin.exists():
            return
        if saved is None:
            target.unlink()
        else:
            saved.replace(target)

    def install(source: Path | None, target: Path) -> None:
        try:
            mode = target.lstat().st_mode
        except FileNotFoundError:
            if source is not None:
                prepare_dir(target.parent)
                rollback.callback(undo_move, source, target, None)
                source.replace(target)
            return
        if not stat.S_ISREG(mode):
            raise ValueError(f"Expected a regular export file at {target}")
        saved = backups / target.relative_to(missing_path.parent)
        ensure_dir(saved.parent)
        if source is None:
            rollback.callback(undo_move, target, target, saved)
            target.replace(saved)
        else:
            try:
                saved.hardlink_to(target)
            except OSError:
                shutil.copy2(target, saved)
            rollback.callback(undo_move, source, target, saved)
            source.replace(target)

    try:
        for kind, numbers in (("issues", issues), ("prs", prs)):
            markdown = export_path(repo_dir, kind)
            for source in list((staged / kind).iterdir()):
                install(source, export_path(markdown, source.name))

            assets = export_path(repo_dir, f"assets/{kind}")
            staged_assets = staged / "assets" / kind
            if not assets.exists() and not staged_assets.exists():
                continue
            for number in numbers:
                target_dir = export_path(assets, str(number))
                new_dir = staged_assets / str(number)
                if target_dir.exists():
                    for old in list(target_dir.iterdir()):
                        if re.fullmatch(r"\d{3,}_[A-Za-z0-9._-]+", old.name) and not (new_dir / old.name).exists():
                            install(None, export_path(target_dir, old.name))
                if new_dir.exists():
                    for image in list(new_dir.iterdir()):
                        install(image, export_path(target_dir, image.name))
        install(staged / missing_path.name, missing_path)
    except BaseException:
        try:
            rollback.close()
        except OSError as exc:
            raise OSError(f"Could not restore the previous export. Backups remain in {backups}") from exc
        shutil.rmtree(backups)
        raise
    shutil.rmtree(backups)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Export GitHub Issues/PRs to Markdown")
    p.add_argument("--fetch", action="store_true", help="Fetch raw JSON with gh before generating Markdown")
    p.add_argument(
        "--repo",
        action="append",
        required=True,
        help="Repo in the form OWNER/REPO (repeatable)",
    )
    p.add_argument(
        "--raw-root",
        default="export/raw",
        help="Root folder containing raw JSON (default: export/raw)",
    )
    p.add_argument(
        "--out-root",
        default="export",
        help="Root folder for Markdown output (default: export)",
    )
    return p.parse_args()


def main() -> int:
    args = parse_args()
    token = get_auth_token()
    raw_root = Path(args.raw_root)
    out_root = Path(args.out_root)

    try:
        if args.fetch:
            for repo in args.repo:
                fetch_repo(repo, raw_root)
        for repo in args.repo:
            process_repo(repo, raw_root, out_root, token)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        eprint(f"ERROR: {exc}")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

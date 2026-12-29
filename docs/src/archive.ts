import { Archive } from "../archive/target/pkg/export_zip.js";
import { CONFIG, repoSlug, type Comment, type ExportData, type Item } from "./export.ts";

function authorLogin(comment: Comment) {
  const author = comment.author;
  return comment.user?.login || (typeof author === "string" ? author : author?.login) || "unknown";
}

function commentsMarkdown(comments: Comment[], included: boolean) {
  if (!included) return "_Comments were not included in this browser export_";
  if (!comments.length) return "_No comments_";
  const timestamp = (comment: Comment) => Date.parse(comment.created_at || comment.createdAt || "") || Number.MAX_SAFE_INTEGER;
  return [...comments]
    .sort((left, right) => timestamp(left) - timestamp(right))
    .map(comment => {
      const body = comment.body?.trim() || "_No content_";
      return `### ${authorLogin(comment)} | ${comment.created_at || comment.createdAt || ""}\n\n${body}`;
    })
    .join("\n\n");
}

function markdown(kind: "Issue" | "PR", item: Item, comments: Comment[], included: boolean) {
  return [
    `# ${kind} #${item.number}: ${item.title || ""}`,
    "",
    `- URL: ${item.html_url || item.url || ""}`,
    `- State: ${(item.state || "").toUpperCase()}`,
    `- Created: ${item.created_at || ""}`,
    `- Updated: ${item.updated_at || ""}`,
    "",
    "## Description",
    "",
    item.body?.trim() || "_No description_",
    "",
    "## Comments",
    "",
    commentsMarkdown(comments, included),
    "",
  ].join("\n");
}

export function exportFiles(data: ExportData, includeRaw: boolean, now: Date) {
  const files = new Map<string, Uint8Array<ArrayBuffer>>();
  const encoder = new TextEncoder();
  let bytes = 0;
  function addFile(path: string, content: string) {
    const encoded = encoder.encode(content);
    bytes += encoded.byteLength;
    if (bytes > CONFIG.maxExportBytes) {
      throw new Error("Browser ZIP byte limit exceeded. Use the Python CLI for this repository.");
    }
    files.set(path, encoded);
  }
  const slug = repoSlug(data.repo);
  const repoRoot = `export/${slug}`;
  const rawRoot = `export/raw/${slug}`;
  const summary = {
    repo: `${data.repo.owner}/${data.repo.repo}`,
    exported_at: now.toISOString(),
    issues: data.issues.length,
    pull_requests: data.prs.length,
    comments_included: data.includeComments,
    attachments: "Browser export keeps attachment URLs in Markdown. Use the Python CLI to mirror private assets.",
  };

  const { issueComments, prIssueComments, prReviewComments } = data.commentMaps;
  for (const issue of data.issues) {
    addFile(
      `${repoRoot}/issues/ISSUE-${issue.number}.md`,
      markdown("Issue", issue, issueComments[issue.number] || [], data.includeComments),
    );
  }
  for (const pr of data.prs) {
    const comments = [...(prIssueComments[pr.number] || []), ...(prReviewComments[pr.number] || [])];
    addFile(`${repoRoot}/prs/PR-${pr.number}.md`, markdown("PR", pr, comments, data.includeComments));
  }
  addFile(`${repoRoot}/summary.json`, JSON.stringify(summary, null, 2));
  addFile(`${repoRoot}/README.md`, `# ${summary.repo} export\n\nExported at ${summary.exported_at}.\n`);

  if (includeRaw) {
    addFile(`${rawRoot}/repo.json`, JSON.stringify(data.metadata, null, 2));
    addFile(`${rawRoot}/issues.json`, JSON.stringify(data.allIssues, null, 2));
    addFile(`${rawRoot}/prs.json`, JSON.stringify(data.prs, null, 2));
    for (const { number } of data.issues) {
      addFile(`${rawRoot}/issue_comments/ISSUE-${number}.json`, JSON.stringify(issueComments[number] || [], null, 2));
    }
    for (const { number } of data.prs) {
      addFile(`${rawRoot}/pr_issue_comments/PR-${number}.json`, JSON.stringify(prIssueComments[number] || [], null, 2));
      addFile(`${rawRoot}/pr_review_comments/PR-${number}.json`, JSON.stringify(prReviewComments[number] || [], null, 2));
    }
  }

  return files;
}

export function buildZip(data: ExportData, includeRaw: boolean, now = new Date()) {
  const files = exportFiles(data, includeRaw, now);
  const zip = new Archive(
    now.getUTCFullYear(), now.getUTCMonth() + 1, now.getUTCDate(),
    now.getUTCHours(), now.getUTCMinutes(), now.getUTCSeconds(),
  );
  for (const [path, content] of files) {
    zip.add(path, content);
    files.delete(path);
  }
  return zip.finish();
}

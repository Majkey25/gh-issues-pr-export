export const CONFIG = {
  apiBaseUrl: "https://api.github.com",
  apiVersion: "2022-11-28",
  concurrentRequests: 4,
  maxPages: 50,
  logLimit: 80,
  maxResponseBytes: 16 * 1024 * 1024,
  maxExportBytes: 64 * 1024 * 1024,
  maxExportRows: 50000,
};

export interface Repository { owner: string; repo: string }
export interface Item {
  number: number;
  pull_request?: unknown;
  comments?: number;
  review_comments?: number;
  title?: string;
  body?: string | null;
  html_url?: string;
  url?: string;
  state?: string;
  created_at?: string;
  updated_at?: string;
}
export interface Comment {
  user?: { login?: string } | null;
  author?: { login?: string } | string;
  body?: string | null;
  created_at?: string;
  createdAt?: string;
}

type Comments = Record<number, Comment[]>;
interface CommentMaps {
  issueComments: Comments;
  prIssueComments: Comments;
  prReviewComments: Comments;
}
export interface ExportData {
  repo: Repository;
  metadata: unknown;
  allIssues: Item[];
  issues: Item[];
  prs: Item[];
  commentMaps: CommentMaps;
  includeComments: boolean;
}
interface Request {
  repository: string;
  token: string;
  includeComments: boolean;
}
export interface ExportState {
  busy: boolean;
  status: string;
  error: boolean;
  progress: number;
  summary?: { issues: number; prs: number; comments: number };
  log: string[];
}

export function initialState(): ExportState {
  return { busy: false, status: "Ready to export.", error: false, progress: 0, log: [] };
}

export function repoSlug(repo: Repository) {
  return `${repo.owner}_${repo.repo}`.replace(/[^A-Za-z0-9._-]+/g, "_");
}

function parseRepository(value: string): Repository {
  const input = value.trim();
  if (!input) throw new Error("Enter a GitHub repository URL or OWNER/REPO.");

  const direct = input.replace(/\.git$/, "").match(/^([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)$/);
  if (direct) return { owner: direct[1], repo: direct[2] };

  const invalid = "Use a repository URL like https://github.com/OWNER/REPO or OWNER/REPO.";
  let url: URL;
  try {
    url = new URL(input);
  } catch {
    throw new Error(invalid);
  }
  if (!/^https?:$/.test(url.protocol) || url.hostname.toLowerCase() !== "github.com") {
    throw new Error("Only github.com repository URLs are supported.");
  }

  const parts = url.pathname.split("/").filter(Boolean);
  if (parts.length !== 2 || !parts.every(part => /^[A-Za-z0-9_.-]+$/.test(part))) {
    throw new Error(invalid);
  }
  const repo = parts[1].replace(/\.git$/, "");
  if (!repo) throw new Error(invalid);
  return { owner: parts[0], repo };
}

async function fetchExportData(
  request: Request,
  signal: AbortSignal,
  report: (change: Partial<ExportState>) => void,
  log: (message: string) => void,
): Promise<ExportData> {
  const repo = parseRepository(request.repository);
  const { includeComments } = request;
  const token = request.token.trim();
  const headers: Record<string, string> = {
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": CONFIG.apiVersion,
  };
  if (token) headers.Authorization = `Bearer ${token}`;
  const base = `${CONFIG.apiBaseUrl}/repos/${repo.owner}/${repo.repo}`;
  const budget = { bytes: 0, rows: 0 };

  async function requestJson(path: string): Promise<unknown> {
    const response = await fetch(base + path, { headers, signal });
    const reader = response.body?.getReader();
    const decoder = new TextDecoder();
    let text = "", bytes = 0;
    if (reader) {
      try {
        while (true) {
          signal.throwIfAborted();
          const { done, value } = await reader.read();
          if (done) break;
          bytes += value.byteLength;
          budget.bytes += value.byteLength;
          if (bytes > CONFIG.maxResponseBytes || budget.bytes > CONFIG.maxExportBytes) {
            throw new Error("Browser export byte limit exceeded. Use the Python CLI for this repository.");
          }
          text += decoder.decode(value, { stream: true });
        }
        text += decoder.decode();
      } finally {
        await reader.cancel();
        reader.releaseLock();
      }
    }
    const data = text ? JSON.parse(text) : null;
    if (!response.ok) {
      throw new Error(`GitHub API ${response.status}: ${data?.message || response.statusText}`);
    }
    budget.rows += Array.isArray(data) ? data.length : 0;
    if (budget.rows > CONFIG.maxExportRows) {
      throw new Error("Browser export row limit exceeded. Use the Python CLI for this repository.");
    }
    return data;
  }

  async function list<T>(path: string, label: string): Promise<T[]> {
    const rows: T[] = [];
    const separator = path.includes("?") ? "&" : "?";
    for (let page = 1; page <= CONFIG.maxPages; page++) {
      signal.throwIfAborted();
      log(`${label}: page ${page}`);
      const data = await requestJson(`${path}${separator}per_page=100&page=${page}`);
      if (!Array.isArray(data)) throw new Error(`${label} did not return a list.`);
      rows.push(...data);
      if (data.length < 100) return rows;
    }
    throw new Error(`${label} exceeded ${CONFIG.maxPages * 100} rows. Use the Python CLI for very large repositories.`);
  }

  log(`Repository: ${repo.owner}/${repo.repo}`);
  report({ status: "Fetching repository metadata." });
  const metadata = await requestJson("");
  report({ status: "Fetching issues and pull requests." });
  const [allIssues, prs] = await Promise.all([
    list<Item>("/issues?state=all", "Issues"),
    list<Item>("/pulls?state=all", "Pull requests"),
  ]);
  // PRs belong in both lists, but a repeated row within one list can carry stale counts.
  const repeated = new Set<number>();
  for (const items of [allIssues, prs]) {
    const seen = new Set<number>();
    for (const { number } of items) {
      if (!Number.isSafeInteger(number) || number < 1) {
        throw new Error("GitHub returned an invalid issue or pull request number.");
      }
      if (!includeComments) continue;
      if (seen.has(number)) repeated.add(number);
      seen.add(number);
    }
  }
  const issues = allIssues.filter(issue => !issue.pull_request);
  const commentMaps: CommentMaps = { issueComments: {}, prIssueComments: {}, prReviewComments: {} };
  if (includeComments) {
    const expectedDiscussions = new Map<number, number>();
    const expectedReviews = new Map<number, number>();
    if (repeated.size) {
      function recordCount(counts: Map<number, number>, number: number, count?: number) {
        if (typeof count === "number" && Number.isSafeInteger(count) && count > (counts.get(number) ?? 0)) {
          counts.set(number, count);
        }
      }
      for (const items of [allIssues, prs]) {
        for (const { number, comments, review_comments } of items) {
          if (!repeated.has(number)) continue;
          recordCount(expectedDiscussions, number, comments);
          recordCount(expectedReviews, number, review_comments);
        }
      }
    }
    // Keep the original archive rows, but allow only one worker to write each comment list.
    const distinct = (items: Item[]) => repeated.size
      ? [...new Map(items.map(item => [item.number, item])).values()]
      : items;
    const commentPRs = distinct(prs);
    // GitHub lists PR discussions with issues. Inline reviews have a separate count.
    const emptyDiscussions = new Set(allIssues.filter(item => item.comments === 0).map(item => item.number));
    const tasks = [
      ...distinct(issues).map(({ number, comments }) => ({
        number, map: commentMaps.issueComments, kind: "issues", label: `Issue #${number} comments`, empty: comments === 0,
      })),
      ...commentPRs.map(({ number, comments }) => ({
        number, map: commentMaps.prIssueComments, kind: "issues", label: `PR #${number} comments`,
        empty: emptyDiscussions.has(number) && (comments === undefined || comments === 0),
      })),
      ...commentPRs.map(({ number, review_comments }) => ({
        number, map: commentMaps.prReviewComments, kind: "pulls", label: `PR #${number} review comments`,
        empty: review_comments === 0,
      })),
    ];
    let next = 0, done = 0, failed = false;
    async function run() {
      while (!failed && next < tasks.length) {
        const { map, number, kind, label, empty } = tasks[next++];
        try {
          const path = `/${kind}/${number}/comments`;
          const duplicate = repeated.has(number);
          const rows = empty && !duplicate ? [] : await list<Comment>(path, label);
          if (failed || signal.aborted) return;
          // Recheck a short list once. A later snapshot can also reflect deletions.
          const expected = kind === "issues" ? expectedDiscussions : expectedReviews;
          map[number] = duplicate && rows.length < (expected.get(number) ?? 0)
            ? await list<Comment>(path, label)
            : rows;
        } catch (error) {
          failed = true;
          throw error;
        }
        if (failed || signal.aborted) return;
        done++;
        report({
          status: `Fetched comments ${done}/${tasks.length}.`,
          progress: Math.round(done / tasks.length * 100),
        });
      }
    }
    await Promise.all(Array.from({ length: Math.min(CONFIG.concurrentRequests, tasks.length) }, run));
  }
  return { repo, metadata, allIssues, issues, prs, commentMaps, includeComments };
}

export async function runExport(
  request: Request,
  update: (state: ExportState) => void,
  save?: (data: ExportData) => Promise<void>,
) {
  const controller = new AbortController();
  let state = initialState();
  function report(change: Partial<ExportState>) {
    if (controller.signal.aborted) return;
    state = { ...state, ...change };
    update(state);
  }
  function log(message: string) {
    report({ log: [message, ...state.log].slice(0, CONFIG.logLimit) });
  }

  report({ busy: true });
  try {
    const data = await fetchExportData(request, controller.signal, report, log);
    const comments = Object.values(data.commentMaps).reduce(
      (count, map: Comments) => count + Object.values(map).reduce((n, rows) => n + rows.length, 0), 0,
    );
    report({ summary: { issues: data.issues.length, prs: data.prs.length, comments } });
    if (save) {
      report({ status: "Building ZIP." });
      await save(data);
      report({ status: "ZIP download started." });
      log("ZIP ready.");
    } else {
      report({ status: "Preview ready." });
      log("Counts loaded. Use Download export ZIP to save files.");
    }
  } catch (error) {
    const status = error instanceof Error ? error.message : "Export failed.";
    report({ status, error: true });
    log(status);
  } finally {
    controller.abort();
    update({ ...state, busy: false });
  }
}

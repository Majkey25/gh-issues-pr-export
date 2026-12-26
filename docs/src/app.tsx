import { createSignal, For } from "solid-js";
import { render } from "@solidjs/web";
import { initialState, repoSlug, runExport, type ExportData } from "./export.ts";

async function workerZip(data: ExportData, includeRaw: boolean) {
  let worker: Worker;
  try {
    worker = new Worker(new URL("./archive.worker.ts", import.meta.url), { type: "module" });
  } catch {
    return null;
  }
  try {
    return await new Promise<Blob | null>((resolve, reject) => {
      worker.onerror = worker.onmessageerror = () => resolve(null);
      worker.onmessage = event => {
        if (event.data.unavailable) resolve(null);
        else if (event.data.error) reject(new Error(event.data.error));
        else resolve(new Blob([event.data.archive], { type: "application/zip" }));
      };
      worker.postMessage({ data, includeRaw });
    });
  } finally {
    worker.terminate();
  }
}

async function downloadZip(data: ExportData, includeRaw: boolean) {
  // Keep the already fetched data if a browser policy blocks workers or WebAssembly.
  const blob = await workerZip(data, includeRaw)
    ?? await (await import("./fallback.ts")).fallbackZip(data, includeRaw);
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${repoSlug(data.repo)}-github-export.zip`;
  document.body.append(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

function Exporter() {
  let repository!: HTMLInputElement;
  let token!: HTMLInputElement;
  let comments!: HTMLInputElement;
  let raw!: HTMLInputElement;
  const [state, setState] = createSignal(initialState());

  function run(download: boolean) {
    if (state().busy) return;
    const request = { repository: repository.value, token: token.value, includeComments: comments.checked };
    const includeRaw = raw.checked;
    void runExport(request, setState, download ? data => downloadZip(data, includeRaw) : undefined);
  }

  return (
    <form id="export-form" class="export-panel" onSubmit={event => { event.preventDefault(); run(true); }}>
      <label class="field">
        <span>Repository</span>
        <input ref={repository} id="repo-input" name="repo" autocomplete="off" inputmode="url"
          placeholder="https://github.com/OWNER/REPO or OWNER/REPO" disabled={state().busy} />
        <small>Accepts GitHub URL or OWNER/REPO.</small>
      </label>

      <label class="field">
        <span>GitHub token</span>
        <input ref={token} id="token-input" type="password" autocomplete="off" placeholder="Optional" disabled={state().busy} />
        <small>Required for private repos; optional for public repos. Sent directly to GitHub and kept only in this tab. Use a read-only token scoped to the repositories you need. <a href="privacy.html">Privacy and deletion</a>.</small>
      </label>

      <div class="check-row">
        <label class="check">
          <input ref={comments} id="comments-input" type="checkbox" checked disabled={state().busy} />
          <span>Include comments</span>
        </label>
        <label class="check">
          <input ref={raw} id="raw-input" type="checkbox" checked disabled={state().busy} />
          <span>Include raw JSON</span>
        </label>
      </div>

      <div class="export-actions">
        <button id="download-button" class="button" type="submit" disabled={state().busy}>Download export ZIP</button>
        <button id="preview-button" class="button secondary" type="button" disabled={state().busy} onClick={() => run(false)}>Preview counts</button>
      </div>

      <div class="status-block">
        <span class="status-label">Status</span>
        <div class="status-line">
          <span class={["status-dot", { "is-error": state().error }]} aria-hidden="true"></span>
          <p id="export-status" role="status" aria-live="polite">{state().status}</p>
        </div>
        <progress id="export-progress" max="100" value={state().progress} hidden={!state().busy}></progress>
      </div>

      <div id="export-summary" class="export-summary" aria-label="Export counts">
        <div><span>Issues</span><strong id="summary-issues">{state().summary?.issues ?? "—"}</strong></div>
        <div><span>PRs</span><strong id="summary-prs">{state().summary?.prs ?? "—"}</strong></div>
        <div><span>Comments</span><strong id="summary-comments">{state().summary?.comments ?? "—"}</strong></div>
      </div>
      <ul id="export-log" class="export-log" aria-label="Export log">
        <For each={state().log}>{message => <li>{message}</li>}</For>
      </ul>
    </form>
  );
}

render(() => <Exporter />, document.getElementById("export-root")!);

const mobile = window.matchMedia("(max-width: 760px)");
function syncResponsiveDetails() {
  document.querySelectorAll<HTMLDetailsElement>("[data-responsive-details]").forEach(details => {
    details.open = !mobile.matches;
  });
}
syncResponsiveDetails();
mobile.addEventListener("change", syncResponsiveDetails);

const tabs = document.querySelectorAll<HTMLButtonElement>("[data-tab]");
const panels = document.querySelectorAll<HTMLElement>("[data-panel]");
tabs.forEach(tab => {
  tab.addEventListener("click", () => {
    tabs.forEach(item => {
      item.classList.toggle("is-active", item === tab);
      item.setAttribute("aria-pressed", String(item === tab));
    });
    panels.forEach(panel => { panel.hidden = panel.dataset.panel !== tab.dataset.tab; });
  });
});

document.querySelectorAll<HTMLButtonElement>("[data-copy]").forEach(button => {
  button.addEventListener("click", async () => {
    const target = document.getElementById(button.dataset.copy!);
    if (!target) return;
    try {
      await navigator.clipboard.writeText(target.textContent.trim());
      button.textContent = "Copied";
    } catch {
      button.textContent = "Select text";
    }
    window.setTimeout(() => { button.textContent = "Copy"; }, 1400);
  });
});

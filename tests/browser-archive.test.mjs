import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { initSync } from '../docs/archive/target/pkg/export_zip.js';
import { buildZip, exportFiles } from '../docs/src/archive.ts';
import { CONFIG } from '../docs/src/export.ts';
import { fallbackZip } from '../docs/src/fallback.ts';

initSync({ module: await readFile(new URL('../docs/archive/target/pkg/export_zip_bg.wasm', import.meta.url)) });

test('the local fallback preserves archive paths and content without another API request', async () => {
  for (const raw of [true, false]) {
    const blob = await fallbackZip(fixture, raw, now);
    assert.deepEqual(unpack(new Uint8Array(await blob.arrayBuffer())), unpack(buildZip(fixture, raw, now)));
  }
});
const now = new Date('2026-03-12T10:12:14Z');
const issue = { number: 1, title: 'Příliš žluťoučký 🦊', state: 'open', body: '  Test  ' };
const pr = { number: 2, title: 'Update', state: 'closed' };
const fixture = {
  repo: { owner: 'demo', repo: 'sample' },
  metadata: { name: 'sample' },
  allIssues: [issue, { ...pr, pull_request: {} }],
  issues: [issue],
  prs: [pr],
  commentMaps: {
    issueComments: { 1: [{ user: { login: 'author' }, created_at: '2026-01-02', body: '  Comment  ' }] },
    prIssueComments: { 2: [{ user: { login: 'second' }, created_at: '2026-01-03', body: 'Approved' }] },
    prReviewComments: { 2: [{ user: { login: 'first' }, created_at: '2026-01-01', body: 'Please test' }] },
  },
  includeComments: true,
};

// Read the archive with an independent ZIP implementation, including CRC checks.
function unpack(bytes) {
  const script = `
import io, json, sys, zipfile
with zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read())) as archive:
    assert archive.testzip() is None
    assert len(archive.namelist()) == len(set(archive.namelist()))
    for item in archive.infolist():
        assert item.date_time == (2026, 3, 12, 10, 12, 14)
        if not item.is_dir():
            assert item.compress_type == zipfile.ZIP_DEFLATED
    print(json.dumps({entry: archive.read(entry).decode('utf-8') for entry in archive.namelist()}))
`;
  return JSON.parse(execFileSync(process.platform === 'win32' ? 'python' : 'python3', ['-c', script], { input: bytes }));
}

test('ZIP budget counts UTF-8 bytes and rejects excess content before compression', t => {
  const limit = CONFIG.maxExportBytes;
  t.after(() => { CONFIG.maxExportBytes = limit; });
  const entries = exportFiles(fixture, true, now);
  CONFIG.maxExportBytes = Array.from(entries.values()).reduce((size, data) => size + data.length, 0);
  assert.ok(buildZip(fixture, true, now).byteLength > 0);
  CONFIG.maxExportBytes--;
  assert.throws(() => buildZip(fixture, true, now), /ZIP byte limit exceeded/);
});

test('Rust ZIP preserves paths, Markdown, raw responses and chronological review comments', () => {
  const entries = unpack(buildZip(fixture, true, now));
  const root = 'export/demo_sample/';
  const raw = 'export/raw/demo_sample/';
  assert.deepEqual(Object.keys(entries).sort(), [
    'export/', root, root + 'issues/', root + 'issues/ISSUE-1.md', root + 'prs/', root + 'prs/PR-2.md',
    root + 'summary.json', root + 'README.md', 'export/raw/', raw, raw + 'repo.json', raw + 'issues.json',
    raw + 'prs.json', raw + 'issue_comments/', raw + 'issue_comments/ISSUE-1.json', raw + 'pr_issue_comments/',
    raw + 'pr_issue_comments/PR-2.json', raw + 'pr_review_comments/', raw + 'pr_review_comments/PR-2.json',
  ].sort());
  assert.equal(entries[root + 'issues/ISSUE-1.md'], [
    '# Issue #1: Příliš žluťoučký 🦊', '', '- URL: ', '- State: OPEN', '- Created: ', '- Updated: ',
    '', '## Description', '', 'Test', '', '## Comments', '', '### author | 2026-01-02', '', 'Comment', '',
  ].join('\n'));
  assert.match(entries[root + 'prs/PR-2.md'], /_No description_[\s\S]+Please test\n\n### second .*\n\nApproved/);
  assert.equal(entries[root + 'README.md'], '# demo/sample export\n\nExported at 2026-03-12T10:12:14.000Z.\n');
  assert.equal(JSON.parse(entries[root + 'summary.json']).comments_included, true);
  assert.deepEqual(JSON.parse(entries[raw + 'issues.json']), fixture.allIssues);
  assert.deepEqual(JSON.parse(entries[raw + 'pr_review_comments/PR-2.json']), fixture.commentMaps.prReviewComments[2]);
});

test('unchecked export options omit raw data and distinguish excluded comments from empty ones', () => {
  const data = { ...fixture, includeComments: false, commentMaps: { issueComments: {}, prIssueComments: {}, prReviewComments: {} } };
  const entries = unpack(buildZip(data, false, now));
  assert.equal(Object.keys(entries).some(path => path.includes('/raw/')), false);
  assert.match(entries['export/demo_sample/issues/ISSUE-1.md'], /_Comments were not included in this browser export_/);
  const raw = unpack(buildZip(data, true, now));
  assert.equal(raw['export/raw/demo_sample/issue_comments/ISSUE-1.json'], '[]');
  assert.equal(raw['export/raw/demo_sample/pr_issue_comments/PR-2.json'], '[]');
  assert.equal(raw['export/raw/demo_sample/pr_review_comments/PR-2.json'], '[]');
});

test('empty repository still produces summary and README', () => {
  const entries = unpack(buildZip({ ...fixture, issues: [], prs: [], allIssues: [] }, false, now));
  assert.deepEqual(Object.keys(entries).sort(), [
    'export/', 'export/demo_sample/', 'export/demo_sample/README.md', 'export/demo_sample/summary.json',
  ]);
});

import assert from 'node:assert/strict';
import test from 'node:test';
import { CONFIG, runExport } from '../docs/src/export.ts';

const response = (body, status = 200) => new Response(JSON.stringify(body), { status });
const turn = () => new Promise(resolve => setImmediate(resolve));

function app(t, transport) {
  const limits = { ...CONFIG };
  t.after(() => Object.assign(CONFIG, limits));
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const parsed = new URL(url);
    assert.equal(parsed.origin, 'https://api.github.com');
    return transport(parsed.pathname, options.signal, options.headers);
  });
  const request = { repository: 'fixture/example', token: '', includeComments: false };
  let state;
  return {
    request,
    get state() { return state; },
    run: save => runExport(request, change => { state = change; }, save),
  };
}

test('aggregate response and row budgets cancel exports and reset on retry', async t => {
  const instance = app(t, path => response(path.endsWith('/issues') || path.endsWith('/pulls')
    ? [{ number: 1, title: 'budget fixture' }] : { name: 'example' }));
  for (const limit of ['maxExportBytes = 40', 'maxExportRows = 1']) {
    const [key, value] = limit.split(' = ');
    CONFIG[key] = Number(value);
    await instance.run();
    assert.match(instance.state.status, /limit exceeded/);
    assert.equal(instance.state.busy, false);
    CONFIG.maxExportBytes = 4096;
    CONFIG.maxExportRows = 10;
    await instance.run();
    assert.equal(instance.state.status, 'Preview ready.');
  }
});

test('response stream is cancelled at its byte limit before JSON parsing', async t => {
  let cancelled = false;
  const instance = app(t, () => new Response(new ReadableStream({
    pull(controller) { controller.enqueue(new TextEncoder().encode('unbounded')); },
    cancel() { cancelled = true; },
  })));
  CONFIG.maxResponseBytes = 10;
  await instance.run();
  assert.equal(cancelled, true);
  assert.match(instance.state.status, /byte limit exceeded/);
});

test('issue and PR list requests overlap after metadata validation', async t => {
  const issue = Promise.withResolvers();
  const seen = [];
  const instance = app(t, path => {
    seen.push(path);
    if (path.endsWith('/issues')) return issue.promise;
    return response(path.endsWith('/pulls') ? [] : { name: 'example' });
  });
  const running = instance.run();
  await turn();
  const beforeIssueCompletes = [...seen];
  issue.resolve(response([{ number: 1 }]));
  await running;
  assert.deepEqual(beforeIssueCompletes, [
    '/repos/fixture/example', '/repos/fixture/example/issues', '/repos/fixture/example/pulls',
  ]);
  assert.equal(instance.state.summary.issues, 1);
  assert.equal(instance.state.status, 'Preview ready.');
});

test('list failure cancels its sibling and a fresh retry succeeds', async t => {
  let fail = true;
  let aborted = 0;
  const signals = [];
  const instance = app(t, (path, signal) => {
    signals.push(signal);
    if (path.endsWith('/issues')) return response(fail ? { message: 'Fixture failure' } : [{ number: 1 }], fail ? 500 : 200);
    if (path.endsWith('/pulls') && fail) return new Promise((_, reject) => {
      signal.addEventListener('abort', () => { aborted++; reject(signal.reason); }, { once: true });
    });
    return response(path.endsWith('/pulls') ? [] : { name: 'example' });
  });
  await instance.run();
  assert.equal(aborted, 1);
  assert.match(instance.state.status, /GitHub API 500: Fixture failure/);
  assert.equal(instance.state.summary, undefined);
  assert.equal(instance.state.busy, false);
  const previousSignal = signals[0];
  fail = false;
  await instance.run();
  assert.notEqual(signals.at(-1), previousSignal);
  assert.equal(instance.state.summary.issues, 1);
  assert.equal(instance.state.status, 'Preview ready.');
});

test('only explicit zero counts skip comment requests and empty lists still reach the archive', async t => {
  const requests = [];
  const instance = app(t, path => {
    if (path.endsWith('/issues')) return response([
      { number: 1, comments: 0 }, { number: 2, comments: false }, { number: 3 },
      { number: 4, comments: 0, pull_request: {} }, { number: 5, comments: 0, pull_request: {} },
    ]);
    if (path.endsWith('/pulls')) return response([{ number: 4 }, { number: 5, comments: 1, review_comments: 0 }]);
    if (!path.endsWith('/comments')) return response({ name: 'example' });
    requests.push(path.replace('/repos/fixture/example/', ''));
    return response([{ body: path }]);
  });
  instance.request.includeComments = true;
  const save = t.mock.fn();
  await instance.run(save);
  assert.equal(instance.state.error, false, instance.state.status);
  assert.deepEqual(requests.sort(), ['issues/2/comments', 'issues/3/comments', 'issues/5/comments', 'pulls/4/comments']);
  const { commentMaps } = save.mock.calls[0].arguments[0];
  assert.deepEqual(commentMaps.issueComments[1], []);
  assert.deepEqual(commentMaps.prIssueComments[4], []);
  assert.deepEqual(commentMaps.prReviewComments[5], []);
  assert.deepEqual(instance.state.summary, { issues: 3, prs: 2, comments: 4 });
  assert.equal(instance.state.progress, 100);
});

test('conflicting counts for a PR repeated across issue pages cannot erase its discussion', async t => {
  let page = 0;
  const instance = app(t, path => {
    if (path.endsWith('/issues')) {
      if (++page === 2) return response([{ number: 1, pull_request: {}, comments: 1 }]);
      return response(Array.from({ length: 100 }, (_, i) => ({ number: i + 1, pull_request: {}, comments: 0 })));
    }
    if (path.endsWith('/pulls')) return response([{ number: 1, review_comments: 0 }]);
    if (path.endsWith('/issues/1/comments')) return response([{ body: 'discussion' }]);
    if (path.endsWith('/pulls/1/comments')) return response([]);
    return response({ name: 'example' });
  });
  instance.request.includeComments = true;
  const save = t.mock.fn();
  await instance.run(save);
  assert.equal(page, 2);
  assert.equal(instance.state.error, false, instance.state.status);
  assert.equal(save.mock.calls.length, 1);
  const { commentMaps } = save.mock.calls[0].arguments[0];
  assert.deepEqual(commentMaps.prIssueComments[1], [{ body: 'discussion' }]);
  assert.equal(instance.state.summary.comments, 1);
});

test('a late empty issue page cannot overwrite a repeated issue’s current discussion', async t => {
  const delayed = Promise.withResolvers();
  let page = 0, requests = 0;
  const instance = app(t, path => {
    if (path.endsWith('/issues')) {
      if (++page === 2) return response([{ number: 1, comments: 1 }]);
      return response(Array.from({ length: 100 }, (_, i) => ({ number: i + 1, comments: 0 })));
    }
    if (path.endsWith('/pulls')) return response([]);
    if (path.endsWith('/issues/1/comments')) {
      return ++requests === 1 ? delayed.promise : response([{ body: 'current' }]);
    }
    return response({ name: 'example' });
  });
  instance.request.includeComments = true;
  const save = t.mock.fn();
  const running = instance.run(save);
  await turn();
  const inFlight = requests;
  delayed.resolve(response([]));
  await running;
  assert.equal(instance.state.error, false, instance.state.status);
  const { issues, commentMaps } = save.mock.calls[0].arguments[0];
  assert.deepEqual(commentMaps.issueComments[1], [{ body: 'current' }]);
  assert.equal(inFlight, 1);
  assert.equal(requests, 2);
  assert.equal(issues.length, 101);
  assert.deepEqual(instance.state.summary, { issues: 101, prs: 0, comments: 1 });
  assert.equal(instance.state.progress, 100);
});

for (const { name, counts, latest } of [
  { name: 'includes the full discussion', counts: [1, 2], latest: [{ body: 'A' }, { body: 'B' }] },
  { name: 'respects a later deletion', counts: [2, 1], latest: [] },
]) {
  test(`one recheck of a short discussion on repeated issue pages ${name}`, async t => {
    let page = 0, requests = 0;
    const instance = app(t, path => {
      if (path.endsWith('/issues')) {
        if (++page === 2) return response([{ number: 1, comments: counts[1] }]);
        return response(Array.from({ length: 100 }, (_, i) => ({ number: i + 1, comments: i ? 0 : counts[0] })));
      }
      if (path.endsWith('/pulls')) return response([]);
      if (path.endsWith('/issues/1/comments')) return response(++requests === 1 ? [{ body: 'A' }] : latest);
      return response({ name: 'example' });
    });
    instance.request.includeComments = true;
    const save = t.mock.fn();
    await instance.run(save);
    assert.equal(instance.state.error, false, instance.state.status);
    const { issues, commentMaps } = save.mock.calls[0].arguments[0];
    assert.deepEqual(commentMaps.issueComments[1], latest);
    assert.deepEqual(issues.filter(row => row.number === 1).map(row => row.comments), counts);
    assert.equal(requests, 2);
    assert.deepEqual(instance.state.summary, { issues: 101, prs: 0, comments: latest.length });
  });
}

test('repeated PR rows share one discussion and one review request and keep archive order', async t => {
  const requests = [];
  const instance = app(t, path => {
    if (path.endsWith('/issues')) return response([{ number: 2, pull_request: {}, comments: 1 }]);
    if (path.endsWith('/pulls')) return response([
      { number: 2, title: 'first', review_comments: 0 },
      { number: 2, title: 'second', review_comments: 1 },
    ]);
    if (!path.endsWith('/comments')) return response({ name: 'example' });
    requests.push(path.replace('/repos/fixture/example/', ''));
    return response([{ body: path.includes('/issues/') ? 'discussion' : 'review' }]);
  });
  instance.request.includeComments = true;
  const save = t.mock.fn();
  await instance.run(save);
  assert.equal(instance.state.error, false, instance.state.status);
  assert.deepEqual(requests.sort(), ['issues/2/comments', 'pulls/2/comments']);
  const { prs, commentMaps } = save.mock.calls[0].arguments[0];
  assert.deepEqual(prs.map(pr => pr.title), ['first', 'second']);
  assert.deepEqual(commentMaps.prIssueComments[2], [{ body: 'discussion' }]);
  assert.deepEqual(commentMaps.prReviewComments[2], [{ body: 'review' }]);
  assert.deepEqual(instance.state.summary, { issues: 0, prs: 2, comments: 2 });
  assert.equal(instance.state.progress, 100);
});

test('a comment failure aborts active workers without starting queued work', async t => {
  let commentRequests = 0, aborted = 0;
  const instance = app(t, (path, signal) => {
    if (path.endsWith('/issues')) return response(Array.from({ length: 5 }, (_, index) => ({ number: index + 1 })));
    if (path.endsWith('/pulls')) return response([]);
    if (!path.endsWith('/comments')) return response({ name: 'example' });
    commentRequests++;
    if (path.endsWith('/issues/1/comments')) return response({ message: 'Comment failure' }, 500);
    return new Promise((_, reject) => {
      signal.addEventListener('abort', () => { aborted++; reject(signal.reason); }, { once: true });
    });
  });
  instance.request.includeComments = true;
  await instance.run();
  assert.equal(commentRequests, 4);
  assert.equal(aborted, 3);
  assert.match(instance.state.status, /GitHub API 500: Comment failure/);
  assert.equal(instance.state.summary, undefined);
  assert.equal(instance.state.busy, false);
});

test('rejects invalid repository, invalid issue numbers and truncated lists before download', async t => {
  const instance = app(t, path => response(path.endsWith('/issues') ? [{ number: '../escape' }] : []));
  const save = t.mock.fn();
  instance.request.repository = 'https://example.test/fixture/example';
  await instance.run(save);
  assert.match(instance.state.status, /Only github.com/);
  instance.request.repository = 'https://github.com/fixture/example.git';
  await instance.run(save);
  assert.match(instance.state.status, /invalid issue/);
  CONFIG.maxPages = 0;
  await instance.run(save);
  assert.match(instance.state.status, /exceeded/);
  assert.equal(save.mock.calls.length, 0);
});

test('worker failures unblock the form and retry succeeds without leaking the token into ZIP data', async t => {
  const instance = app(t, (path, signal, headers) => {
    assert.equal(headers.Authorization, 'Bearer synthetic-token');
    if (path.endsWith('/issues')) return response([{ number: 1 }, { number: 2, pull_request: {} }]);
    if (path.endsWith('/pulls')) return response([{ number: 2 }]);
    if (path.endsWith('/comments')) return response([{ body: path }]);
    return response({ name: 'example' });
  });
  instance.request.includeComments = true;
  instance.request.token = ' synthetic-token ';
  await instance.run(async () => { throw new Error('test ZIP failure'); });
  assert.equal(instance.state.busy, false);
  assert.equal(instance.state.error, true);
  assert.match(instance.state.status, /test ZIP failure/);
  await instance.run(async data => {
    assert.doesNotMatch(JSON.stringify(data), /synthetic-token/);
    assert.equal(data.commentMaps.prReviewComments[2][0].body, '/repos/fixture/example/pulls/2/comments');
  });
  assert.deepEqual(instance.state.summary, { issues: 1, prs: 1, comments: 3 });
  assert.equal(instance.state.progress, 100);
  assert.equal(instance.state.error, false);
  assert.equal(instance.state.status, 'ZIP download started.');
});

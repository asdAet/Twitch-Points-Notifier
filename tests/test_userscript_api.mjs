import assert from 'node:assert';
import fs from 'node:fs';
import vm from 'node:vm';

const SRC_PATH = new URL('../userscript/tampermonkey_script.js', import.meta.url);
const src = fs.readFileSync(SRC_PATH, 'utf8');
const start = src.indexOf('const apiIntegration=(()=>{');
if (start < 0) throw new Error('apiIntegration block start not found');
const end = src.indexOf('\n})();', start);
if (end < 0) throw new Error('apiIntegration block end not found');
const block = src.slice(start, end + '\n})();'.length);
const loginStartMarker = '// BEGIN shared login helpers';
const loginEndMarker = '// END shared login helpers';
const loginStart = src.indexOf(loginStartMarker);
if (loginStart < 0) throw new Error('shared login helpers start not found');
const loginEnd = src.indexOf(loginEndMarker, loginStart);
if (loginEnd < 0) throw new Error('shared login helpers end not found');
const loginHelpers = src.slice(loginStart, loginEnd + loginEndMarker.length);

const sleep = ms => new Promise(r => setTimeout(r, ms));
const OP_PREFIX = 'twh.api.op.v2.';

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return {promise, resolve, reject};
}

const settlePromise = promise => promise.then(
  value => ({ok: true, value}),
  error => ({ok: false, error}),
);

async function waitUntil(check, {timeout = 2000, interval = 5, label = 'condition'} = {}) {
  const deadline = Date.now() + timeout;
  for (;;) {
    const value = await check();
    if (value) return value;
    if (Date.now() >= deadline) throw new Error('Timed out waiting for ' + label);
    await sleep(interval);
  }
}

function extractFunctionSource(name) {
  const marker = 'function ' + name + '(';
  const start = src.indexOf('\n      ' + marker);
  if (start < 0) throw new Error(marker + ' not found');
  let i = src.indexOf('{', start);
  let depth = 0, quote = null, escaped = false, lineComment = false, blockComment = false;
  for (; i < src.length; i++) {
    const ch = src[i], next = src[i + 1];
    if (lineComment) { if (ch === '\n') lineComment = false; continue; }
    if (blockComment) { if (ch === '*' && next === '/') { blockComment = false; i++; } continue; }
    if (quote) {
      if (escaped) { escaped = false; continue; }
      if (ch === '\\') { escaped = true; continue; }
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === '/' && next === '/') { lineComment = true; i++; continue; }
    if (ch === '/' && next === '*') { blockComment = true; i++; continue; }
    if (ch === "'" || ch === '"' || ch === '`') { quote = ch; continue; }
    if (ch === '{') depth++;
    else if (ch === '}') {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error('Unclosed function ' + name);
}

class SharedLocks {
  constructor() {
    this.tail = Promise.resolve();
    this.active = 0;
    this.maxConcurrent = 0;
    this.names = [];
  }
  request(name, task) {
    this.names.push(name);
    const run = this.tail.then(async () => {
      this.active++;
      this.maxConcurrent = Math.max(this.maxConcurrent, this.active);
      try { return await task(); } finally { this.active--; }
    });
    this.tail = run.then(() => {}, () => {});
    return run;
  }
}

class FakeServer {
  constructor() {
    this.handlers = new Map();
    this.requests = [];
    this.events = [];
    this.startWaiters = [];
    this.active = 1;
    this.profiles = [{id: 1, name: 'Основной'}];
    this.white = new Map();
    this.black = new Map();
    this.appliedOps = new Map();
    this.listSeq = 0;
  }

  applyListBatch(payload) {
    const operations = Array.isArray(payload && payload.operations) ? payload.operations : [];
    const plans = operations.map(op => {
      const login = String(op && op.login || '').toLowerCase();
      return {op, login, prior: this.appliedOps.get(op.operation_id)};
    });
    for (const {op, login, prior} of plans) {
      if (prior && (prior.login !== login || prior.list !== op.list)) {
        return {status: 409, body: {ok: false, error: 'operation_id reused for a different login/list'}};
      }
    }
    const results = plans.map(({op, login, prior}) => {
      if (prior) return {operation_id: op.operation_id, login, list: op.list, applied: false};
      this.appliedOps.set(op.operation_id, {login, list: op.list});
      this.white.delete(login);
      this.black.delete(login);
      const meta = {added_at: '2026-01-01T00:00:00.000Z', seq: ++this.listSeq};
      if (op.list === 'white') this.white.set(login, meta);
      if (op.list === 'black') this.black.set(login, meta);
      return {operation_id: op.operation_id, login, list: op.list, applied: true};
    });
    return {status: 200, body: {ok: true, results}};
  }

  setHandler(method, path, spec) {
    this.handlers.set(method.toUpperCase() + ' ' + path, spec);
  }

  resolveHandler(method, path, body) {
    method = String(method).toUpperCase();
    const pathname = new URL('http://fake.local' + path).pathname;
    let spec = this.handlers.get(method + ' ' + path);
    if (spec === undefined) spec = this.handlers.get(method + ' ' + pathname);
    if (spec === undefined) {
      if (method === 'GET' && pathname === '/v1/online') spec = {status: 200, body: {channels: []}};
      else if (method === 'GET' && pathname === '/v1/channels') spec = {status: 200, body: {channels: []}};
      else if (method === 'GET' && pathname === '/v1/profiles/status') spec = {status: 200, body: {active: this.active, date_migration_open: false}};
      else if (method === 'GET' && pathname === '/v1/profiles') spec = {status: 200, body: {active: this.active, profiles: this.profiles}};
      else if (method === 'GET' && pathname === '/v1/lists') spec = {status: 200, body: {active: this.active, white: [...this.white.keys()], black: [...this.black.keys()], white_meta: Object.fromEntries(this.white)}};
      else if (method === 'POST' && pathname === '/v1/lists/batch') spec = this.applyListBatch(body);
      else if (method === 'GET' && pathname === '/v1/settings') spec = {status: 200, body: {interval: 30, retention_global: 'no'}};
      else spec = {status: 200, body: {ok: true}};
    }
    if (typeof spec === 'function') spec = spec({method, path, body, server: this});
    return spec || {status: 200, body: {ok: true}};
  }

  countRequests(method, path) {
    const want = String(method).toUpperCase();
    return this.requests.filter(r => r.method === want && r.path === path).length;
  }

  waitForStart(method, path) {
    const want = String(method).toUpperCase();
    if (this.events.some(e => e.type === 'start' && e.method === want && e.path === path)) {
      return Promise.resolve();
    }
    return new Promise(res => this.startWaiters.push({method: want, path, res}));
  }

  notifyStart(method, path) {
    const remaining = [];
    for (const w of this.startWaiters) {
      if (w.method === method && w.path === path) w.res();
      else remaining.push(w);
    }
    this.startWaiters = remaining;
  }

  request(method, url, rawBody, headers, onload, onerror, onabort) {
    const u = new URL(url);
    const path = u.pathname + u.search;
    const methodUpper = String(method || 'GET').toUpperCase();
    let parsed;
    try { parsed = rawBody === undefined ? undefined : JSON.parse(rawBody); } catch { parsed = undefined; }
    this.requests.push({method: methodUpper, path, pathname: u.pathname, body: parsed, rawBody, headers: {...(headers || {})}});
    this.events.push({type: 'start', method: methodUpper, path});
    this.notifyStart(methodUpper, path);
    const isBatch = methodUpper === 'POST' && u.pathname === '/v1/batch';
    const hasOuterBatchHandler = isBatch && this.handlers.has('POST /v1/batch');
    if (isBatch && !hasOuterBatchHandler) {
      const items = Array.isArray(parsed && parsed.requests) ? parsed.requests : [];
      const results = items.map(item => {
        const spec = this.resolveHandler(item.method, item.path, item.body);
        if (spec.networkError || spec.hang) return {id: item.id, status: 599, body: {error: 'batch item failed'}};
        let body = spec.body === undefined ? {} : spec.body;
        if (spec.raw !== undefined) { try { body = JSON.parse(spec.raw); } catch { body = {}; } }
        return {id: item.id, status: spec.status === undefined ? 200 : spec.status, body};
      });
      setTimeout(() => {
        this.events.push({type: 'end', method: methodUpper, path});
        onload({status: 200, responseText: JSON.stringify({results})});
      }, 0);
      return {abort() {}};
    }
    let spec;
    if (hasOuterBatchHandler) {
      spec = this.handlers.get('POST /v1/batch');
      if (typeof spec === 'function') spec = spec({method: methodUpper, path, body: parsed, server: this});
    } else {
      spec = this.resolveHandler(methodUpper, path, parsed);
    }
    if (spec.hang) return {abort() {}};
    const deliver = () => {
      this.events.push({type: 'end', method: methodUpper, path});
      if (spec.networkError) { onerror && onerror({}); return; }
      const status = spec.status === undefined ? 200 : spec.status;
      const responseText = spec.raw !== undefined ? spec.raw : JSON.stringify(spec.body === undefined ? {} : spec.body);
      onload({status, responseText});
    };
    if (spec.wait && typeof spec.wait.then === 'function') {
      spec.wait.then(() => setTimeout(deliver, spec.delay || 0), () => {});
      return {abort() {}};
    }
    setTimeout(deliver, spec.delay || 0);
    return {abort() {}};
  }
}

function makeEnv(server, cfgOverride, opts = {}) {
  const cfg = cfgOverride === undefined || cfgOverride === null
    ? {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'}
    : cfgOverride;
  const store = new Map(Object.entries({
    'twh.profile.active.v1': 1,
    ...(opts.store || {}),
    'twh.api.config.v1': structuredClone(cfg),
  }));
  const clone = v => v === undefined ? undefined : structuredClone(v);
  const calls = opts.calls || {};
  const counter = name => (...args) => {
    calls[name] = (calls[name] || 0) + 1;
    calls[name + 'Args'] = args;
  };
  const GM_getValue = (k, d) => store.has(k) ? clone(store.get(k)) : d;
  const GM_setValue = (k, v) => {
    if (opts.failSet && opts.failSet(k, v)) throw new Error('storage disabled');
    store.set(k, clone(v));
  };
  const GM_deleteValue = (k) => {
    if (opts.failDelete && opts.failDelete(k)) throw new Error('delete disabled');
    store.delete(k);
  };
  const GM_listValues = () => [...store.keys()];
  const GM_xmlhttpRequest = (opts) => {
    const req = server.request(opts.method, opts.url, opts.data, opts.headers, opts.onload, opts.onerror || (() => {}), opts.onabort || (() => {}));
    return {abort() { if (req && req.abort) req.abort(); }};
  };
  const r = new Set(opts.r || []), d = new Set(opts.d || []);
  const timers = {intervals: [], timeouts: []};
  const ctx = {
    console, URL, performance, crypto, Promise, Date, Math, Array, Object, Set, Map, String, Number, JSON, Error, RegExp, isFinite,
    Event: class { constructor(type){ this.type = type; } },
    whiteOrderPrefix: 'twh.white.order.v1.',
    forgetWhiteOrder: (name) => { store.delete('twh.white.order.v1.' + name); },
    markWhiteAdded: (name) => { store.set('twh.white.order.v1.' + name, {time: Date.now(), sequence: 1}); },
    GM_getValue, GM_setValue, GM_deleteValue, GM_listValues, GM_xmlhttpRequest,
    window: {dispatchEvent(){}, addEventListener(){}, removeEventListener(){}},
    document: {visibilityState: 'visible', addEventListener(){}, querySelectorAll(){return [];}, querySelector(){return null;}, createElement(){return {style:{},setAttribute(){},append(){}};}, body:{append(){}}},
    navigator: opts.locks ? {locks: opts.locks} : {},
    g: {default: {createElement: () => null, Fragment: 'fragment', useRef: () => ({current: null}), useState: x => [typeof x === 'function' ? x() : x, () => {}], useEffect(){}, useLayoutEffect(){}, useMemo: f => f()}},
    TWH_VERSION: 'test',
    t: 'twh.white.v1.', e: 'twh.black.v1.', n: 'twh.settings.v2', a: 'twh.black.settings.v2', l: 'twh.lists.changed.v1',
    u: {}, i: {}, c: {}, o: {}, v: true, r, d,
    h: counter('h'), p: counter('p'), y: counter('y'), Ye: counter('Ye'), ll: counter('ll'), A: counter('A'), m: counter('m'), f: counter('f'),
    T: {events: []}, S: null,
    setInterval: (fn, ms, ...args) => { timers.intervals.push({fn, ms, args}); return 0; },
    clearInterval: () => {},
    setTimeout: (fn, ms, ...args) => {
      timers.timeouts.push({fn, ms, args});
      if (ms === 1000) return 0;
      if (ms === 15000) ms = 200;
      return setTimeout(fn, ms, ...args);
    },
    clearTimeout,
  };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(loginHelpers + '\n' + (opts.block || block) + '\nglobalThis.__api=apiIntegration;', ctx);
  const env = {ctx, api: ctx.__api, store, server, r, d, calls, cfg, timers};
  if (opts.extractUi) {
    for (const name of ['M', 'B', 'U1']) {
      const factory = vm.runInContext('(function(apiIntegration){ return (' + extractFunctionSource(name) + '); })', ctx);
      env[name] = factory(env.api);
    }
  }
  return env;
}

function opKeys(env) {
  return [...env.store.keys()].filter(k => k.startsWith(OP_PREFIX)).sort();
}

function batchRequests(server) {
  return server.requests.filter(r => r.method === 'POST' && r.path === '/v1/lists/batch');
}

function putListRequests(server) {
  return server.requests.filter(r => r.method === 'PUT' && r.path.startsWith('/v1/lists/'));
}

const tests = {};
tests.dedupes_identical_in_flight_gets = async () => {
  const server = new FakeServer();
  server.setHandler('GET', '/v1/online', {delay: 25, status: 200, body: {channels: [{login: 'alpha'}]}});
  const env = makeEnv(server);
  const p1 = env.api.apiCall('GET', '/v1/online', undefined, 'тест');
  const p2 = env.api.apiCall('GET', '/v1/online', undefined, 'тест');
  const [r1, r2] = await Promise.all([p1, p2]);
  assert.equal(server.requests.length, 1);
  assert.equal(server.requests[0].method, 'GET');
  assert.equal(server.requests[0].path, '/v1/online');
  assert.equal(r1.status, 200);
  assert.equal(r1.stage, 'done');
  assert.deepEqual(r1.data, {channels: [{login: 'alpha'}]});
  assert.deepEqual(r2, r1);
  assert.equal(env.api.debugInfo().requests.length, 1);
};

tests.batches_same_tick_gets_into_v1_batch = async () => {
  const server = new FakeServer();
  server.setHandler('GET', '/v1/online', {status: 200, body: {channels: []}});
  server.setHandler('GET', '/v1/channels', {status: 200, body: {channels: [{login: 'secret-response-marker'}]}});
  server.setHandler('GET', '/v1/profiles/status', {status: 200, body: {active: 1, date_migration_open: false}});
  const env = makeEnv(server);
  const cfg = env.store.get('twh.api.config.v1');
  const [a, b, c] = await Promise.all([
    env.api.apiCall('GET', '/v1/online', undefined, 'меню'),
    env.api.apiCall('GET', '/v1/channels', undefined, 'меню'),
    env.api.apiCall('GET', '/v1/profiles/status', undefined, 'меню'),
  ]);
  assert.equal(server.requests.length, 1);
  const req = server.requests[0];
  assert.equal(req.method, 'POST');
  assert.equal(req.path, '/v1/batch');
  assert.equal(req.body.requests.length, 3);
  assert.deepEqual(req.body.requests.map(x => x.path), ['/v1/online', '/v1/channels', '/v1/profiles/status']);
  assert.equal(a.status, 200);
  assert.equal(b.data.channels[0].login, 'secret-response-marker');
  assert.equal(c.data.active, 1);
  const log = env.api.debugInfo().requests;
  assert.equal(log.length, 1);
  const entry = log[0];
  assert.equal(entry.path, '/v1/batch');
  assert.equal(entry.items, 3);
  assert.equal(entry.method, 'POST');
  assert.equal(entry.ok, true);
  assert.equal(entry.status, 200);
  const serialized = JSON.stringify(log);
  assert(!serialized.includes(cfg.key));
  assert(!serialized.includes('X-API-Key'));
  assert(!serialized.includes('secret-response-marker'));
  assert(!serialized.includes('"requests"'));
  for (const forbidden of ['key', 'headers', 'body', 'requests']) {
    assert(!(forbidden in entry));
  }
};

tests.chunks_reads_at_50_and_retries_once = async () => {
  const server = new FakeServer();
  server.setHandler('GET', '/v1/online', {status: 200, body: {channels: []}});
  const env = makeEnv(server);
  const calls = [];
  for (let i = 0; i < 51; i++) calls.push(env.api.apiCall('GET', '/v1/online?n=' + i, undefined, 'тест'));
  const results = await Promise.all(calls);
  assert.equal(results.length, 51);
  for (const r of results) { assert.equal(r.status, 200); assert.equal(r.stage, 'done'); }
  assert.equal(server.requests.length, 2);
  const batchReq = server.requests.find(r => r.path === '/v1/batch');
  const directReq = server.requests.find(r => r.path !== '/v1/batch');
  assert(batchReq && directReq);
  assert.equal(batchReq.body.requests.length, 50);
  assert.equal(directReq.method, 'GET');
  assert.equal(directReq.path, '/v1/online?n=50');
  const batchLog = env.api.debugInfo().requests.find(x => x.path === '/v1/batch');
  assert(batchLog && batchLog.items === 50);

  const server2 = new FakeServer();
  let attempt = 0;
  server2.setHandler('GET', '/v1/flaky', () => {
    attempt++;
    return attempt === 1 ? {status: 503, body: {error: 'busy'}} : {status: 200, body: {ok: true}};
  });
  const env2 = makeEnv(server2);
  const ok = await env2.api.apiCall('GET', '/v1/flaky', undefined, 'тест');
  assert.equal(ok.status, 200);
  assert.equal(ok.stage, 'done');
  assert.deepEqual(ok.data, {ok: true});
  assert.equal(server2.countRequests('GET', '/v1/flaky'), 2);

  const server3 = new FakeServer();
  server3.setHandler('GET', '/v1/always503', {status: 503, body: {error: 'busy'}});
  const env3 = makeEnv(server3);
  let err = null;
  try { await env3.api.apiCall('GET', '/v1/always503', undefined, 'тест'); } catch (e) { err = e; }
  assert(err);
  assert.equal(err.kind, 'http');
  assert.equal(err.status, 503);
  assert.equal(err.retryable, true);
  assert.equal(server3.requests.length, 2);
};

tests.non_get_never_retries_and_batches_same_tick = async () => {
  const server = new FakeServer();
  server.setHandler('POST', '/v1/a', {status: 200, body: {ok: 'a'}});
  server.setHandler('POST', '/v1/b', {status: 200, body: {ok: 'b'}});
  const env = makeEnv(server);
  const [ra, rb] = await Promise.all([
    env.api.apiCall('POST', '/v1/a', {x: 1}, 'тест'),
    env.api.apiCall('POST', '/v1/b', {y: 2}, 'тест'),
  ]);
  assert.equal(server.requests.length, 1);
  const req = server.requests[0];
  assert.equal(req.method, 'POST');
  assert.equal(req.path, '/v1/batch');
  assert.equal(req.body.requests.length, 2);
  assert.deepEqual(req.body.requests[0], {id: req.body.requests[0].id, method: 'POST', path: '/v1/a', body: {x: 1}});
  assert.deepEqual(req.body.requests[1], {id: req.body.requests[1].id, method: 'POST', path: '/v1/b', body: {y: 2}});
  assert.deepEqual(ra, {status: 200, data: {ok: 'a'}, stage: 'done'});
  assert.deepEqual(rb, {status: 200, data: {ok: 'b'}, stage: 'done'});

  const server2 = new FakeServer();
  server2.setHandler('POST', '/v1/fail500', {status: 500, body: {error: 'boom'}});
  const env2 = makeEnv(server2);
  let err = null;
  try { await env2.api.apiCall('POST', '/v1/fail500', {x: 1}, 'тест'); } catch (e) { err = e; }
  assert(err);
  assert.equal(err.kind, 'http');
  assert.equal(err.status, 500);
  assert.equal(err.retryable, true);
  assert.equal(server2.requests.length, 1);
  assert.equal(server2.requests[0].path, '/v1/fail500');
};

tests.exclusive_drains_and_blocks_both_queues = async () => {
  const server = new FakeServer();
  server.setHandler('GET', '/v1/slow-get', {delay: 60, status: 200, body: {ok: 'slow'}});
  server.setHandler('POST', '/v1/exclusive', {delay: 40, status: 200, body: {ok: 'exclusive'}});
  server.setHandler('GET', '/v1/during', {delay: 10, status: 200, body: {ok: 'during'}});
  server.setHandler('POST', '/v1/during-post', {delay: 5, status: 200, body: {ok: 'during-post'}});
  server.setHandler('POST', '/v1/connloss', {networkError: true, delay: 5});
  server.setHandler('POST', '/v1/ex1', {delay: 20, status: 200, body: {n: 1}});
  server.setHandler('POST', '/v1/ex2', {delay: 5, status: 200, body: {n: 2}});
  const env = makeEnv(server);
  const getP = env.api.apiCall('GET', '/v1/slow-get', undefined, 'тест');
  await server.waitForStart('GET', '/v1/slow-get');
  const exP = env.api.apiCall('POST', '/v1/exclusive', {x: 1}, 'тест', {exclusive: true});
  const duringP = env.api.apiCall('GET', '/v1/during', undefined, 'тест');
  const duringPostP = env.api.apiCall('POST', '/v1/during-post', {x: 2}, 'тест');
  await sleep(10);
  assert(!server.requests.some(r => r.path === '/v1/exclusive'));
  assert(!server.requests.some(r => r.path === '/v1/during'));
  assert(!server.requests.some(r => r.path === '/v1/during-post'));
  await sleep(20);
  assert(!server.requests.some(r => r.path === '/v1/exclusive'));
  const [getRes, exRes, duringRes, duringPostRes] = await Promise.all([getP, exP, duringP, duringPostP]);
  assert.equal(getRes.status, 200);
  assert.equal(getRes.stage, 'done');
  assert.deepEqual(getRes.data, {ok: 'slow'});
  assert.deepEqual(exRes, {status: 200, data: {ok: 'exclusive'}, stage: 'done'});
  assert.equal(duringRes.status, 200);
  assert.equal(duringRes.stage, 'done');
  assert.equal(duringPostRes.status, 200);
  const idx = (type, path) => server.events.findIndex(e => e.type === type && e.path === path);
  assert(idx('end', '/v1/slow-get') >= 0);
  assert(idx('start', '/v1/exclusive') > idx('end', '/v1/slow-get'));
  assert(idx('start', '/v1/during') > idx('end', '/v1/exclusive'));
  assert(idx('start', '/v1/during-post') > idx('end', '/v1/exclusive'));
  assert.equal(server.requests.filter(r => r.path === '/v1/batch').length, 0);
  assert.equal(server.requests.find(r => r.path === '/v1/exclusive').method, 'POST');

  let connErr = null;
  try { await env.api.apiCall('POST', '/v1/connloss', {x: 3}, 'тест', {exclusive: true}); } catch (e) { connErr = e; }
  assert(connErr);
  assert.equal(connErr.kind, 'network');
  assert.equal(connErr.retryable, true);
  assert(connErr.message.length > 0);
  assert.equal(server.requests.filter(r => r.path === '/v1/connloss').length, 1);
  const after = await env.api.apiCall('GET', '/v1/online', undefined, 'тест');
  assert.equal(after.status, 200);
  assert.equal(after.stage, 'done');

  const ex1 = env.api.apiCall('POST', '/v1/ex1', {n: 1}, 'тест', {exclusive: true});
  const ex2 = env.api.apiCall('POST', '/v1/ex2', {n: 2}, 'тест', {exclusive: true});
  const [r1, r2] = await Promise.all([ex1, ex2]);
  assert.deepEqual(r1, {status: 200, data: {n: 1}, stage: 'done'});
  assert.deepEqual(r2, {status: 200, data: {n: 2}, stage: 'done'});
  assert(idx('start', '/v1/ex2') > idx('end', '/v1/ex1'));
};

tests.accepted_stage_is_reported_for_202_requested_queued = async () => {
  const server = new FakeServer();
  server.setHandler('GET', '/v1/stage/202', {status: 202, body: {ok: true}});
  server.setHandler('GET', '/v1/stage/requested', {status: 200, body: {status: 'requested'}});
  server.setHandler('GET', '/v1/stage/queued', {status: 200, body: {status: 'queued'}});
  server.setHandler('GET', '/v1/stage/ok', {status: 200, body: {status: 'ok'}});
  const env = makeEnv(server);
  const [a, b, c, d] = await Promise.all([
    env.api.apiCall('GET', '/v1/stage/202', undefined, 'тест'),
    env.api.apiCall('GET', '/v1/stage/requested', undefined, 'тест'),
    env.api.apiCall('GET', '/v1/stage/queued', undefined, 'тест'),
    env.api.apiCall('GET', '/v1/stage/ok', undefined, 'тест'),
  ]);
  assert.equal(server.requests.length, 1);
  assert.equal(a.status, 202);
  assert.equal(a.stage, 'accepted');
  assert.equal(b.status, 200);
  assert.equal(b.stage, 'accepted');
  assert.equal(c.stage, 'accepted');
  assert.equal(d.status, 200);
  assert.equal(d.stage, 'done');
  assert.equal(env.api.requestStage(202, {}), 'accepted');
  assert.equal(env.api.requestStage(200, {status: 'requested'}), 'accepted');
  assert.equal(env.api.requestStage(200, {status: 'queued'}), 'accepted');
  assert.equal(env.api.requestStage(200, {}), 'done');
};

tests.errors_are_normalized_and_config_guard_preserved = async () => {
  const server = new FakeServer();
  server.setHandler('GET', '/v1/err400', {status: 400, body: {error: 'bad request'}});
  server.setHandler('POST', '/v1/hang', {hang: true});
  server.setHandler('GET', '/v1/badjson', {status: 200, raw: 'not-json'});
  const env = makeEnv(server);
  const cfg = env.store.get('twh.api.config.v1');

  let err = null;
  try { await env.api.apiCall('GET', '/v1/err400', undefined, 'тест'); } catch (e) { err = e; }
  assert(err);
  assert.equal(err.kind, 'http');
  assert.equal(err.status, 400);
  assert.equal(err.retryable, false);
  assert(/400/.test(err.message));
  assert(/bad request/.test(err.message));
  assert.equal(server.countRequests('GET', '/v1/err400'), 1);

  const started = Date.now();
  err = null;
  try { await env.api.apiCall('POST', '/v1/hang', {x: 1}, 'тест'); } catch (e) { err = e; }
  assert(err);
  assert.equal(err.kind, 'timeout');
  assert.equal(err.retryable, true);
  assert.equal(err.status, null);
  assert(err.message.length > 0);
  assert(Date.now() - started < 1000);
  assert.equal(server.countRequests('POST', '/v1/hang'), 1);

  err = null;
  try { await env.api.apiCall('GET', '/v1/badjson', undefined, 'тест'); } catch (e) { err = e; }
  assert(err);
  assert.equal(err.kind, 'parse');
  assert.equal(err.retryable, false);
  assert.equal(server.countRequests('GET', '/v1/badjson'), 1);

  const custom = env.api.apiError('boom', {status: 418, kind: 'http', retryable: false});
  assert.equal(custom.message, 'boom');
  assert.equal(custom.status, 418);
  assert.equal(custom.kind, 'http');
  assert.equal(custom.retryable, false);

  const before = server.requests.length;
  env.store.set('twh.api.config.v1', {url: 'https://www.twitch.tv', key: cfg.key});
  err = null;
  try { await env.api.apiCall('GET', '/v1/config-twitch', undefined, 'тест'); } catch (e) { err = e; }
  assert(err);
  assert.equal(err.kind, 'config');
  assert.equal(err.retryable, false);
  assert.equal(err.status, null);
  assert(/Twitch/.test(err.message));
  assert.equal(server.requests.length, before);

  env.store.set('twh.api.config.v1', {url: 'http://example.com:8765', key: cfg.key});
  err = null;
  try { await env.api.apiCall('GET', '/v1/config-http', undefined, 'тест'); } catch (e) { err = e; }
  assert(err);
  assert.equal(err.kind, 'config');
  assert.equal(err.retryable, false);
  assert(/HTTPS/.test(err.message));
  assert.equal(server.requests.length, before);
};

tests.apply_list_changes_sets_final_state_and_records_ops = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  server.white.set('beta', {added_at: '2026-01-01T00:00:00.000Z', seq: 1});
  server.black.set('alpha', {added_at: '2026-01-01T00:00:00.000Z', seq: 2});
  const env = makeEnv(server, cfg, {
    store: {
      'twh.white.v1.beta': true,
      'twh.black.v1.alpha': true,
      'twh.white.order.v1.beta': {time: 123, sequence: 1},
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
    r: ['beta'],
    d: ['alpha'],
  });
  const result = env.api.applyListChanges([
    {login: '@Alpha', list: 'white'},
    {login: 'beta', list: 'black'},
    {login: 'bad nick!', list: 'white'},
  ]);
  assert.equal(result.changed, true);
  assert.equal(result.failed, false);
  assert.equal(result.added, 2);
  assert.equal(result.duplicates, 0);
  assert.equal(result.overlap, 2);
  assert.equal(result.removed, 0);
  assert.deepEqual([...result.invalid], ['bad nick!']);
  assert.deepEqual(result.results.map(x => [x.login, x.list, x.outcome]), [
    ['alpha', 'white', 'added'],
    ['beta', 'black', 'added'],
    [null, 'white', 'invalid'],
  ]);
  assert.equal(env.store.get('twh.white.v1.alpha'), true);
  assert.equal(env.store.get('twh.black.v1.alpha'), false);
  assert.equal(env.store.get('twh.white.v1.beta'), false);
  assert.equal(env.store.get('twh.black.v1.beta'), true);
  assert(env.r.has('alpha') && !env.r.has('beta'));
  assert(env.d.has('beta') && !env.d.has('alpha'));
  assert(env.store.has('twh.white.order.v1.alpha'));
  assert(!env.store.has('twh.white.order.v1.beta'));
  const keys = opKeys(env);
  assert.equal(keys.length, 2);
  const ops = keys.map(k => env.store.get(k));
  const alphaOp = ops.find(op => op.login === 'alpha');
  const betaOp = ops.find(op => op.login === 'beta');
  assert(alphaOp && betaOp);
  assert.equal(alphaOp.list, 'white');
  assert.equal(betaOp.list, 'black');
  for (const op of ops) {
    assert.match(op.id, /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i);
    assert.equal(env.store.has(OP_PREFIX + op.id), true);
    assert.equal(op.profile, 1);
    assert(Number.isFinite(op.created) && op.created > 0);
    assert(Number.isInteger(op.seq) && op.seq > 0);
  }
  assert.notEqual(alphaOp.seq, betaOp.seq);
  await waitUntil(() => env.api.listStatus().phase === 'done' && opKeys(env).length === 0, {label: 'initial apply sync done'});
  assert.equal(server.countRequests('GET', '/v1/profiles/status'), 1);
  const batches = batchRequests(server);
  assert.equal(batches.length, 1);
  assert.deepEqual(batches[0].body.operations.map(o => [o.login, o.list]).sort(), [['alpha', 'white'], ['beta', 'black']].sort());
  assert.equal(putListRequests(server).length, 0);

  const server2 = new FakeServer();
  const env2 = makeEnv(server2, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
    extractUi: true,
  });
  const mResult = env2.M(['@Alpha', 'beta', 'bad nick!'], 'white');
  assert.equal(mResult.added, 2);
  assert.equal(mResult.duplicates, 0);
  assert.equal(mResult.overlap, 0);
  assert.deepEqual([...mResult.invalid], ['bad nick!']);
  assert.equal(mResult.failed, false);
  await waitUntil(() => env2.api.listStatus().phase === 'done' && opKeys(env2).length === 0 && batchRequests(server2).length === 1, {label: 'M sync done'});
  assert.equal(server2.countRequests('GET', '/v1/profiles/status'), 1);
  assert.deepEqual(batchRequests(server2)[0].body.operations.map(o => [o.login, o.list]).sort(), [['alpha', 'white'], ['beta', 'white']]);
  assert.equal(env2.store.get('twh.white.v1.alpha'), true);
  assert.equal(env2.store.get('twh.white.v1.beta'), true);

  assert.equal(env2.U1('beta', 'black'), true);
  await waitUntil(() => env2.api.listStatus().phase === 'done' && opKeys(env2).length === 0 && batchRequests(server2).length === 2, {label: 'U1 sync done'});
  assert.equal(server2.countRequests('GET', '/v1/profiles/status'), 2);
  assert.equal(batchRequests(server2)[1].body.operations.length, 1);
  assert.equal(batchRequests(server2)[1].body.operations[0].login, 'beta');
  assert.equal(batchRequests(server2)[1].body.operations[0].list, 'black');
  assert.equal(env2.store.get('twh.white.v1.beta'), false);
  assert.equal(env2.store.get('twh.black.v1.beta'), true);
  assert(!env2.store.has('twh.white.order.v1.beta'));

  assert.equal(env2.B('alpha', 'white'), true);
  await waitUntil(() => env2.api.listStatus().phase === 'done' && opKeys(env2).length === 0 && batchRequests(server2).length === 3, {label: 'B sync done'});
  assert.equal(server2.countRequests('GET', '/v1/profiles/status'), 3);
  assert.equal(batchRequests(server2)[2].body.operations.length, 1);
  assert.equal(batchRequests(server2)[2].body.operations[0].login, 'alpha');
  assert.equal(batchRequests(server2)[2].body.operations[0].list, null);
  assert.equal(env2.store.get('twh.white.v1.alpha'), false);
  assert(!env2.r.has('alpha'));

  const invalidOnly = env2.M(['bad nick!'], 'white');
  assert.equal(invalidOnly.added, 0);
  assert.equal(invalidOnly.failed, false);
  assert.deepEqual([...invalidOnly.invalid], ['bad nick!']);
  assert.equal(server2.countRequests('GET', '/v1/profiles/status'), 3);
  const duplicate = env2.M(['beta'], 'black');
  assert.equal(duplicate.added, 0);
  assert.equal(duplicate.duplicates, 1);
  assert.equal(duplicate.failed, false);
  assert.equal(server2.countRequests('GET', '/v1/profiles/status'), 3);
};

tests.queue_compacts_and_chunks_1000_changes = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
  });
  const changes = [];
  for (let i = 0; i < 1000; i++) changes.push({login: 'user' + i, list: i % 2 === 0 ? 'white' : 'black'});
  const result = env.api.applyListChanges(changes);
  assert.equal(result.added, 1000);
  assert.equal(result.failed, false);
  await waitUntil(() => env.api.listStatus().phase === 'done' && opKeys(env).length === 0 && batchRequests(server).length === 2, {timeout: 5000, label: '1000 changes synced'});
  const batches = batchRequests(server);
  assert.equal(batches.length, 2);
  assert.equal(batches[0].body.operations.length, 500);
  assert.equal(batches[1].body.operations.length, 500);
  const sentLogins = new Set([...batches[0].body.operations, ...batches[1].body.operations].map(o => o.login));
  assert.equal(sentLogins.size, 1000);
  assert.equal(putListRequests(server).length, 0);
  assert.equal(server.countRequests('GET', '/v1/profiles/status'), 1);

  const server2 = new FakeServer();
  const env2 = makeEnv(server2, {url: '', key: ''});
  env2.api.applyListChanges([{login: 'Repeater', list: 'white'}]);
  env2.api.applyListChanges([{login: 'repeater', list: 'black'}]);
  env2.api.applyListChanges([{login: 'repeater', list: 'white'}]);
  const opsBefore = opKeys(env2).map(k => env2.store.get(k)).sort((a, b) => (a.created - b.created) || (a.seq - b.seq) || a.id.localeCompare(b.id));
  assert.equal(opsBefore.length, 3);
  assert.equal(new Set(opsBefore.map(o => o.id)).size, 3);
  assert.deepEqual(opsBefore.map(o => o.login), ['repeater', 'repeater', 'repeater']);
  assert(opsBefore[0].seq < opsBefore[1].seq && opsBefore[1].seq < opsBefore[2].seq);
  const latestOp = opsBefore[opsBefore.length - 1];
  assert.equal(latestOp.list, 'white');
  env2.store.set('twh.api.config.v1', cfg);
  env2.store.set('twh.profile.dates-migrated.v1', cfg.url);
  env2.store.set('twh.api.seed.v1', cfg.url);
  await env2.api.syncNow();
  assert.equal(env2.api.listStatus().phase, 'done');
  assert.equal(opKeys(env2).length, 0);
  const batches2 = batchRequests(server2);
  assert.equal(batches2.length, 1);
  assert.equal(batches2[0].body.operations.length, 1);
  assert.equal(batches2[0].body.operations[0].login, 'repeater');
  assert.equal(batches2[0].body.operations[0].list, 'white');
  assert.equal(batches2[0].body.operations[0].operation_id, latestOp.id);
  assert.equal(putListRequests(server2).length, 0);
};

tests.sync_keeps_newer_and_other_profile_operations = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const locks = new SharedLocks();
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
    locks,
  });
  const firstStarted = deferred();
  const releaseFirst = deferred();
  let batchCall = 0;
  let secondStoreKeys = null;
  let secondBody = null;
  server.setHandler('POST', '/v1/lists/batch', ({body, server: srv}) => {
    batchCall++;
    if (batchCall === 1) {
      const res = srv.applyListBatch(body);
      firstStarted.resolve({body});
      return {wait: releaseFirst.promise, ...res};
    }
    secondStoreKeys = opKeys(env);
    secondBody = body;
    return srv.applyListBatch(body);
  });
  env.api.applyListChanges([{login: 'alpha', list: 'white'}]);
  const started = await firstStarted.promise;
  assert.equal(started.body.operations.length, 1);
  const firstOpId = started.body.operations[0].operation_id;
  assert.equal(opKeys(env).length, 1);
  env.api.applyListChanges([{login: 'alpha', list: 'black'}]);
  assert.equal(opKeys(env).length, 2);
  const newerOp = opKeys(env).map(k => env.store.get(k)).find(op => op.id !== firstOpId);
  assert(newerOp);
  assert.equal(newerOp.list, 'black');
  releaseFirst.resolve();
  await waitUntil(() => batchCall >= 2 && opKeys(env).length === 0 && env.api.listStatus().phase === 'done' && !env.api.listStatus().syncing, {label: 'newer op sent next'});
  assert.equal(secondStoreKeys.length, 1);
  assert.equal(secondStoreKeys[0], OP_PREFIX + newerOp.id);
  assert.equal(secondBody.operations.length, 1);
  assert.equal(secondBody.operations[0].login, 'alpha');
  assert.equal(secondBody.operations[0].list, 'black');
  assert.equal(secondBody.operations[0].operation_id, newerOp.id);
  assert.notEqual(secondBody.operations[0].operation_id, firstOpId);
  assert.equal(batchRequests(server).length, 2);
  assert.equal(putListRequests(server).length, 0);
  assert(server.black.has('alpha'));
  assert.equal(locks.names.includes('twh.lists.sync.v1'), true);
  assert.equal(locks.maxConcurrent, 1);

  const server2 = new FakeServer();
  server2.active = 2;
  server2.profiles = [{id: 1, name: 'Первый'}, {id: 2, name: 'Второй'}];
  const env2 = makeEnv(server2, cfg, {
    store: {
      'twh.profile.active.v1': 2,
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
      [OP_PREFIX + 'p1']: {id: 'p1', login: 'profileone', list: 'white', profile: 1, created: 1, seq: 1},
      [OP_PREFIX + 'legacyadopt']: {id: 'legacyadopt', login: 'legacyuser', list: 'black', created: 2},
    },
  });
  let adoptedProfile;
  server2.setHandler('POST', '/v1/lists/batch', ({body, server: srv}) => {
    const record = env2.store.get(OP_PREFIX + 'legacyadopt');
    adoptedProfile = record && record.profile;
    return srv.applyListBatch(body);
  });
  await env2.api.syncNow();
  assert.equal(String(adoptedProfile), '2');
  const batches2 = batchRequests(server2);
  assert.equal(batches2.length, 1);
  assert.equal(batches2[0].headers['X-Profile-Id'], '2');
  assert.equal(batches2[0].body.operations.length, 1);
  assert.equal(batches2[0].body.operations[0].login, 'legacyuser');
  assert.equal(batches2[0].body.operations[0].list, 'black');
  const remaining = opKeys(env2);
  assert.deepEqual(remaining, [OP_PREFIX + 'p1']);
  assert.equal(env2.store.get(OP_PREFIX + 'p1').profile, 1);
  assert(server2.black.has('legacyuser'));
  assert(!server2.white.has('profileone'));
  const st = env2.api.listStatus();
  assert.equal(st.phase, 'other-profile');
  assert.equal(st.pending, 0);
  assert.equal(st.otherPending, 1);
  assert.equal(st.syncing, false);
  assert.equal(st.text, 'Не удалось синхронизировать изменения других профилей. Выберите нужный профиль или удалите ожидающие изменения.');
  assert.equal(env2.api.listStatus().error, '');
  const finalGet = server2.requests.find(r => r.method === 'GET' && r.path === '/v1/lists');
  assert(finalGet && finalGet.headers['X-Profile-Id'] === '2');
};

tests.failed_batch_keeps_operations_and_status_recovers = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
  });
  let calls = 0;
  let firstIds = null;
  server.setHandler('POST', '/v1/lists/batch', ({body, server: srv}) => {
    calls++;
    if (calls === 1) {
      firstIds = body.operations.map(o => o.operation_id);
      return {status: 503, body: {error: 'busy'}};
    }
    return srv.applyListBatch(body);
  });
  const result = env.api.applyListChanges([{login: 'alpha', list: 'white'}, {login: 'beta', list: 'black'}]);
  assert.equal(result.failed, false);
  await waitUntil(() => env.api.listStatus().phase === 'error' && !env.api.listStatus().syncing, {label: 'failed batch status'});
  const failed = env.api.listStatus();
  assert.equal(failed.phase, 'error');
  assert.equal(failed.syncing, false);
  assert.equal(failed.pending, 2);
  assert.equal(failed.otherPending, 0);
  assert(failed.text.startsWith('Не удалось синхронизировать списки: '));
  assert(failed.text.includes('503'));
  assert(failed.text.includes('Изменения сохранены локально'));
  assert.equal(failed.error, failed.text);
  assert.equal(env.api.listStatus().error, failed.text);
  assert.equal(opKeys(env).length, 2);
  assert.equal(server.countRequests('POST', '/v1/lists/batch'), 1);
  await env.api.syncNow();
  const recovered = env.api.listStatus();
  assert.equal(recovered.phase, 'done');
  assert.equal(recovered.error, '');
  assert.equal(recovered.text, 'Списки синхронизированы');
  assert.equal(recovered.pending, 0);
  assert.equal(recovered.syncing, false);
  assert.equal(opKeys(env).length, 0);
  assert.equal(env.api.listStatus().error, '');
  assert.equal(server.countRequests('POST', '/v1/lists/batch'), 2);
  const secondIds = batchRequests(server)[1].body.operations.map(o => o.operation_id);
  assert.deepEqual(secondIds.slice().sort(), firstIds.slice().sort());
};

tests.status_phases_and_subscription_and_discard = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, {url: '', key: ''});
  let st = env.api.listStatus();
  assert.equal(st.phase, 'unconfigured');
  assert.equal(st.text, 'Настройте API для синхронизации списков.');
  assert.equal(st.pending, 0);
  assert.equal(st.otherPending, 0);
  assert.equal(st.syncing, false);
  assert.equal(st.error, '');
  assert.equal(env.api.listStatus().text, 'Настройте API для синхронизации списков.');
  const events = [];
  const unsub = env.api.onListStateChange(s => events.push({...s}));
  const applied = env.api.applyListChanges([{login: 'alpha', list: 'white'}]);
  assert.equal(applied.changed, true);
  assert.equal(opKeys(env).length, 1);
  assert.equal(events.length, 1);
  assert.equal(events[0].phase, 'unconfigured');
  assert.equal(events[0].pending, 1);
  unsub();
  env.store.set('twh.api.config.v1', cfg);
  env.store.set('twh.profile.dates-migrated.v1', cfg.url);
  env.store.set('twh.api.seed.v1', cfg.url);
  st = env.api.listStatus();
  assert.equal(st.phase, 'pending');
  assert.equal(st.text, 'Синхронизация изменений…');
  assert.equal(st.pending, 1);
  assert.equal(st.syncing, false);
  env.store.set(OP_PREFIX + 'other', {id: 'other', login: 'otheruser', list: 'white', profile: 2, created: 1, seq: 1});
  st = env.api.listStatus();
  assert.equal(st.phase, 'other-profile');
  assert.equal(st.pending, 1);
  assert.equal(st.otherPending, 1);
  assert.equal(st.text, 'Не удалось синхронизировать изменения других профилей. Выберите нужный профиль или удалите ожидающие изменения.');
  const gate = deferred();
  server.setHandler('GET', '/v1/profiles/status', ({server: srv}) => ({wait: gate.promise, status: 200, body: {active: srv.active, date_migration_open: false}}));
  const events2 = [];
  const unsub2 = env.api.onListStateChange(s => events2.push({...s}));
  const syncP = env.api.syncNow();
  st = env.api.listStatus();
  assert.equal(st.phase, 'syncing');
  assert.equal(st.text, 'Синхронизация списков…');
  assert.equal(st.syncing, true);
  assert.equal(st.pending, 1);
  assert.equal(st.otherPending, 1);
  assert(events2.some(e => e.phase === 'syncing' && e.syncing === true));
  gate.resolve();
  await syncP;
  st = env.api.listStatus();
  assert.equal(st.phase, 'other-profile');
  assert.equal(st.pending, 0);
  assert.equal(st.otherPending, 1);
  assert.equal(st.syncing, false);
  assert(events2.some(e => e.phase === 'other-profile'));
  env.api.discardPending();
  assert.equal(opKeys(env).length, 0);
  st = env.api.listStatus();
  assert.equal(st.phase, 'done');
  assert.equal(st.text, 'Списки синхронизированы');
  assert.equal(st.pending, 0);
  assert.equal(st.otherPending, 0);
  assert.equal(st.syncing, false);
  assert.equal(st.error, '');
  assert(events2.some(e => e.phase === 'done'));
  const countAfterUnsub = events2.length;
  unsub2();
  env.store.set('twh.api.config.v1', {url: '', key: ''});
  env.api.applyListChanges([{login: 'gamma', list: 'white'}]);
  assert.equal(events2.length, countAfterUnsub);
  env.api.discardPending();
  assert.equal(opKeys(env).length, 0);

  const server2 = new FakeServer();
  const env2 = makeEnv(server2, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
  });
  server2.setHandler('POST', '/v1/lists/batch', ({body}) => {
    const first = body.operations[0];
    return {status: 200, body: {ok: true, results: [{operation_id: first.operation_id, login: first.login, list: first.list, applied: true}]}};
  });
  env2.api.applyListChanges([{login: 'one', list: 'white'}, {login: 'two', list: 'black'}]);
  await waitUntil(() => env2.api.listStatus().phase === 'error' && !env2.api.listStatus().syncing, {label: 'malformed batch error'});
  assert.equal(opKeys(env2).length, 2);
  const st2 = env2.api.listStatus();
  assert.equal(st2.phase, 'error');
  assert.equal(st2.pending, 2);
  assert.equal(st2.otherPending, 0);
  assert.equal(env2.api.listStatus().error, st2.text);
  env2.api.discardPending();
  assert.equal(opKeys(env2).length, 0);
  server2.setHandler('POST', '/v1/lists/batch', ({body, server: srv}) => srv.applyListBatch(body));
  await env2.api.syncNow();
  assert.equal(env2.api.listStatus().phase, 'done');
  assert.equal(env2.api.listStatus().error, '');
};

tests.reconcile_preserves_pending_state = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  server.white.set('existing', {added_at: '2026-01-01T00:00:00.000Z', seq: 1});
  server.black.set('late', {added_at: '2026-01-01T00:00:00.000Z', seq: 2});
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
      'twh.white.v1.existing': true,
    },
    r: ['existing'],
  });
  let listsGets = 0;
  server.setHandler('GET', '/v1/lists', ({server: srv}) => {
    listsGets++;
    const snapshot = {
      active: srv.active,
      white: [...srv.white.keys()],
      black: [...srv.black.keys()],
      white_meta: Object.fromEntries(srv.white),
    };
    if (listsGets === 1) env.api.applyListChanges([{login: 'late', list: 'white'}]);
    return {status: 200, body: snapshot};
  });
  await env.api.syncNow();
  assert.equal(listsGets, 1);
  assert.equal(opKeys(env).length, 1);
  assert.equal(env.store.get('twh.white.v1.late'), true);
  assert.equal(env.store.get('twh.black.v1.late'), false);
  assert(env.r.has('late'));
  assert(!env.d.has('late'));
  assert(env.store.has('twh.white.order.v1.late'));
  await waitUntil(() => opKeys(env).length === 0 && env.api.listStatus().phase === 'done' && !env.api.listStatus().syncing, {label: 'late pending op synced'});
  assert(server.white.has('late'));
  assert(!server.black.has('late'));
  assert.equal(env.store.get('twh.white.v1.late'), true);
  assert.equal(env.store.get('twh.white.v1.existing'), true);
};

tests.apply_list_changes_rolls_back_on_storage_failure = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  let opWrites = 0;
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
    failSet: k => {
      if (k.startsWith(OP_PREFIX)) {
        opWrites++;
        return opWrites === 2;
      }
      return false;
    },
  });
  const opFailure = env.api.applyListChanges([
    {login: 'alpha', list: 'white'},
    {login: 'beta', list: 'black'},
  ]);
  assert.equal(opFailure.failed, true);
  assert.equal(opFailure.changed, true);
  assert.equal(opKeys(env).length, 0);
  assert(!env.r.has('alpha') && !env.r.has('beta'));
  assert(!env.d.has('alpha') && !env.d.has('beta'));
  assert.equal(env.store.has('twh.white.v1.alpha'), false);
  assert.equal(env.store.has('twh.black.v1.beta'), false);
  assert.equal(env.calls.f >= 1, true);
  assert.equal(server.requests.length, 0);

  const server2 = new FakeServer();
  const writes = [];
  let failFlag = true;
  const env2 = makeEnv(server2, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
      'twh.white.v1.alpha': true,
    },
    r: ['alpha'],
    failSet: (k, v) => {
      writes.push([k, v]);
      return failFlag && k === 'twh.white.v1.beta' && v === true;
    },
  });
  const flagFailure = env2.api.applyListChanges([
    {login: 'alpha', list: 'black'},
    {login: 'beta', list: 'white'},
  ]);
  assert.equal(flagFailure.failed, true);
  assert.equal(flagFailure.changed, true);
  assert.equal(opKeys(env2).length, 0);
  assert.equal(env2.store.get('twh.white.v1.alpha'), true);
  assert.equal(env2.store.has('twh.black.v1.alpha'), false);
  assert.equal(env2.store.has('twh.white.v1.beta'), false);
  assert.equal(env2.store.has('twh.black.v1.beta'), false);
  assert(env2.r.has('alpha') && !env2.r.has('beta'));
  assert(!env2.d.has('alpha') && !env2.d.has('beta'));
  assert.equal(env2.calls.f >= 1, true);
  assert.equal(server2.requests.length, 0);
  assert.equal(writes.length >= 3, true);
  assert.equal(writes.slice(0, 2).every(([k]) => k.startsWith(OP_PREFIX)), true);
  assert.equal(writes[2][0].startsWith(OP_PREFIX), false);

  failFlag = false;
  const recovered = env2.api.applyListChanges([
    {login: 'alpha', list: 'black'},
    {login: 'beta', list: 'white'},
  ]);
  assert.equal(recovered.failed, false);
  await waitUntil(() => env2.api.listStatus().phase === 'done' && opKeys(env2).length === 0, {label: 'recovery after rollback'});
  assert.equal(env2.store.get('twh.white.v1.alpha'), false);
  assert.equal(env2.store.get('twh.black.v1.alpha'), true);
  assert.equal(env2.store.get('twh.white.v1.beta'), true);
  assert.equal(env2.store.get('twh.black.v1.beta'), false);
  assert(server2.black.has('alpha') && server2.white.has('beta'));
};

tests.discard_pending_delete_failure_reports_and_aborts_sync = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  let failDelete = false;
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
      [OP_PREFIX + 'one']: {id: 'one', login: 'alpha', list: 'white', profile: 1, created: 1, seq: 1},
      [OP_PREFIX + 'two']: {id: 'two', login: 'beta', list: 'black', profile: 1, created: 2, seq: 2},
    },
    failDelete: k => failDelete && k.startsWith(OP_PREFIX),
  });
  assert.equal(env.api.discardPending.length, 0);
  failDelete = true;
  assert.throws(() => env.api.discardPending(), /delete disabled/);
  assert.equal(opKeys(env).length, 2);
  assert.equal(env.calls.f >= 1, true);
  failDelete = false;
  env.api.discardPending('ignored-key');
  assert.equal(opKeys(env).length, 0);

  const server2 = new FakeServer();
  let failOpsDelete = true;
  const env2 = makeEnv(server2, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
      [OP_PREFIX + 'one']: {id: 'one', login: 'alpha', list: 'white', profile: 1, created: 1, seq: 1},
      [OP_PREFIX + 'two']: {id: 'two', login: 'beta', list: 'black', profile: 1, created: 2, seq: 2},
    },
    failDelete: k => failOpsDelete && k.startsWith(OP_PREFIX),
  });
  await env2.api.syncNow();
  let st = env2.api.listStatus();
  assert.equal(st.phase, 'error');
  assert.equal(st.syncing, false);
  assert.equal(st.pending, 2);
  assert(st.text.includes('delete disabled'));
  assert(st.text.includes('Изменения сохранены локально'));
  assert.equal(opKeys(env2).length, 2);
  assert.equal(batchRequests(server2).length, 1);
  assert.equal(env2.calls.f >= 1, true);
  failOpsDelete = false;
  await env2.api.syncNow();
  st = env2.api.listStatus();
  assert.equal(st.phase, 'done');
  assert.equal(st.error, '');
  assert.equal(st.pending, 0);
  assert.equal(opKeys(env2).length, 0);
  assert.equal(batchRequests(server2).length, 2);
  assert(server2.white.has('alpha') && server2.black.has('beta'));
  assert.equal(env2.store.get('twh.white.v1.alpha'), true);
  assert.equal(env2.store.get('twh.black.v1.beta'), true);
};

tests.apply_rejects_unknown_list_and_clears_noop_white_order = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
      'twh.white.order.v1.ghost': {time: 123, sequence: 1},
    },
  });
  const result = env.api.applyListChanges([
    {login: 'ghost', list: null},
    {login: 'newuser', list: 'purple'},
    {login: 'other'},
  ]);
  assert.equal(result.failed, false);
  assert.equal(result.changed, false);
  assert.equal(result.added, 0);
  assert.equal(result.removed, 0);
  assert.deepEqual([...result.invalid], ['newuser', 'other']);
  assert.deepEqual(result.results.map(x => [x.login, x.list, x.outcome]), [
    ['ghost', null, 'noop'],
    [null, 'purple', 'invalid'],
    [null, null, 'invalid'],
  ]);
  assert(!env.store.has('twh.white.order.v1.ghost'));
  assert(!env.store.has('twh.white.v1.ghost'));
  assert(!env.store.has('twh.black.v1.ghost'));
  assert(!env.store.has('twh.white.v1.newuser'));
  assert(!env.store.has('twh.black.v1.other'));
  assert.equal(opKeys(env).length, 0);
  assert.equal(server.requests.length, 0);
};

tests.sync_adopts_stored_key_and_uppercase_login = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
      [OP_PREFIX + 'odd-key']: {id: 'record-id', login: 'UpperUser', list: 'white', profile: null, created: 1, seq: 1},
    },
  });
  let batchCalls = 0;
  server.setHandler('POST', '/v1/lists/batch', ({body, server: srv}) => {
    batchCalls++;
    if (batchCalls > 1) return {status: 500, body: {error: 'unexpected resend'}};
    return srv.applyListBatch(body);
  });
  await env.api.syncNow();
  assert.equal(batchCalls, 1);
  assert.equal(batchRequests(server).length, 1);
  assert.equal(batchRequests(server)[0].body.operations.length, 1);
  assert.deepEqual(batchRequests(server)[0].body.operations[0], {login: 'UpperUser', list: 'white', operation_id: 'record-id'});
  assert.equal(opKeys(env).length, 0);
  assert.equal(env.store.has(OP_PREFIX + 'record-id'), false);
  assert.equal(env.api.listStatus().phase, 'done');
  assert(server.white.has('upperuser'));
};

tests.fake_server_batch_reuse_conflict_is_409 = async () => {
  const server = new FakeServer();
  const first = server.applyListBatch({operations: [{login: 'alpha', list: 'white', operation_id: 'call-1'}]});
  assert.equal(first.status, 200);
  assert.equal(first.body.ok, true);
  assert.equal(first.body.results[0].applied, true);
  const conflict = server.applyListBatch({operations: [{login: 'alpha', list: 'black', operation_id: 'call-1'}]});
  assert.equal(conflict.status, 409);
  assert.equal(conflict.body.ok, false);
  assert.equal(server.white.has('alpha'), true);
  assert.equal(server.black.has('alpha'), false);
  const replay = server.applyListBatch({operations: [{login: 'alpha', list: 'white', operation_id: 'call-1'}]});
  assert.equal(replay.status, 200);
  assert.equal(replay.body.results[0].applied, false);
  const batch = server.applyListBatch({operations: [
    {login: 'beta', list: 'white', operation_id: 'call-2'},
    {login: 'beta', list: 'black', operation_id: 'call-1'},
  ]});
  assert.equal(batch.status, 409);
  assert.equal(server.white.has('beta'), false);
  assert.equal(server.black.has('beta'), false);
};

tests.debug_info_exposes_list_status = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
  });
  env.store.set(OP_PREFIX + 'active-op', {id: 'active-op', login: 'alpha', list: 'white', profile: 1, created: 1, seq: 1});
  env.store.set(OP_PREFIX + 'other-op', {id: 'other-op', login: 'beta', list: 'black', profile: 2, created: 2, seq: 2});
  const status = env.api.listStatus();
  const info = env.api.debugInfo();
  assert.deepEqual(info.listStatus, status);
  assert.equal(info.listStatus.phase, 'other-profile');
  assert.equal(info.listStatus.pending, 1);
  assert.equal(info.listStatus.otherPending, 1);
  assert.equal(info.listStatus.syncing, false);
  assert.equal(info.sync, status.text);
  for (const field of ['phase', 'text', 'error', 'pending', 'otherPending', 'syncing']) {
    assert.equal(field in info.listStatus, true);
  }
};

tests.unexpected_processor_error_settles_all_taken_jobs_and_reschedules = async () => {
  const getMarker = 'const getState={jobs:[],flushScheduled:false,running:null,processJobs:processGetJobs};';
  const postMarker = 'const postState={jobs:[],flushScheduled:false,running:null,processJobs:processPostJobs};';
  const patched = block
    .replace(getMarker, 'const __processorTest={getThrow:true,getStarted:null,getRelease:null,postThrow:true};\n      globalThis.__processorTest=__processorTest;\n      const getState={jobs:[],flushScheduled:false,running:null,processJobs:async jobs=>{if(__processorTest.getThrow){__processorTest.getThrow=false;if(__processorTest.getStarted)__processorTest.getStarted();if(__processorTest.getRelease)await __processorTest.getRelease;throw Error("unexpected get processor failure");}return processGetJobs(jobs);}};')
    .replace(postMarker, 'const postState={jobs:[],flushScheduled:false,running:null,processJobs:async jobs=>{if(__processorTest.postThrow){__processorTest.postThrow=false;throw Error("unexpected post processor failure");}return processPostJobs(jobs);}};');
  assert.notEqual(patched, block);
  assert(!patched.includes(getMarker));
  assert(!patched.includes(postMarker));
  const server = new FakeServer();
  server.setHandler('GET', '/v1/one', {status: 200, body: {n: 1}});
  server.setHandler('GET', '/v1/two', {status: 200, body: {n: 2}});
  server.setHandler('GET', '/v1/online', {status: 200, body: {channels: [{login: 'alpha'}]}});
  server.setHandler('POST', '/v1/x', {status: 200, body: {ok: true}});
  const env = makeEnv(server, undefined, {block: patched});
  const started = deferred();
  const release = deferred();
  env.ctx.__processorTest.getStarted = () => started.resolve();
  env.ctx.__processorTest.getRelease = release.promise;
  const p1 = settlePromise(env.api.apiCall('GET', '/v1/one', undefined, 'тест'));
  const p2 = settlePromise(env.api.apiCall('GET', '/v1/two', undefined, 'тест'));
  const pPostFail = settlePromise(env.api.apiCall('POST', '/v1/x', {a: 1}, 'тест'));
  const postResult = await Promise.race([pPostFail, sleep(300).then(() => ({timeout: true}))]);
  assert.equal(postResult.timeout, undefined, 'POST processor failure must not hang callers');
  assert.equal(postResult.ok, false);
  assert.equal(postResult.error.kind, 'network');
  assert.match(postResult.error.message, /unexpected post processor failure/);
  await Promise.race([started.promise, sleep(300).then(() => { throw new Error('GET processor was not started'); })]);
  const queued = settlePromise(env.api.apiCall('GET', '/v1/online', undefined, 'тест'));
  release.resolve();
  const taken = await Promise.race([Promise.all([p1, p2]), sleep(300).then(() => ({timeout: true}))]);
  assert.equal(taken.timeout, undefined, 'GET processor failure must settle all taken jobs');
  for (const result of taken) {
    assert.equal(result.ok, false);
    assert.equal(result.error.kind, 'network');
    assert.match(result.error.message, /unexpected get processor failure/);
  }
  const queuedResult = await Promise.race([queued, sleep(300).then(() => ({timeout: true}))]);
  assert.equal(queuedResult.timeout, undefined, 'queued follow-up job must run after processor failure');
  assert.equal(queuedResult.ok, true);
  assert.equal(queuedResult.value.status, 200);
  assert.deepEqual(queuedResult.value.data, {channels: [{login: 'alpha'}]});
  assert.equal(server.requests.length, 1);
  assert.equal(server.requests[0].path, '/v1/online');
  const afterPostFail = await env.api.apiCall('POST', '/v1/x', {b: 1}, 'тест');
  assert.equal(afterPostFail.status, 200);
  assert.equal(server.requests.length, 2);
  assert.equal(server.countRequests('POST', '/v1/x'), 1);
  assert.equal(env.api.debugInfo().syncBusy, false);
};

tests.batch_response_requires_exact_unique_ids_and_statuses = async () => {
  const item = (id, status, body = {}) => ({id, status, body});
  const two = [item('r1', 200, {ok: 'a'}), item('r2', 200, {ok: 'b'})];
  const variants = [
    ['non-object data', []],
    ['missing results', {}],
    ['non-array results', {results: 'nope'}],
    ['empty results', {results: []}],
    ['extra result', {results: [...two, item('r3', 200)]}],
    ['duplicate id', {results: [item('r1', 200), item('r1', 200)]}],
    ['unknown id', {results: [item('r1', 200), item('r3', 200)]}],
    ['missing id', {results: [{status: 200, body: {}}, item('r2', 200)]}],
    ['non-integer status', {results: [item('r1', 200.5), item('r2', 200)]}],
    ['string status', {results: [item('r1', '200'), item('r2', 200)]}],
    ['out of range low', {results: [item('r1', 99), item('r2', 200)]}],
    ['out of range high', {results: [item('r1', 200), item('r2', 600)]}],
    ['missing body', {results: [{id: 'r1', status: 200}, item('r2', 200)]}],
    ['non-object body', {results: [item('r1', 200, null), item('r2', 200)]}],
  ];
  for (const [label, payload] of variants) {
    const server = new FakeServer();
    server.setHandler('POST', '/v1/batch', {status: 200, body: payload});
    const env = makeEnv(server);
    const results = await Promise.race([
      Promise.all([
        settlePromise(env.api.apiCall('GET', '/v1/a', undefined, 'тест')),
        settlePromise(env.api.apiCall('GET', '/v1/b', undefined, 'тест')),
      ]),
      sleep(300).then(() => null),
    ]);
    assert(results, label + ' must settle');
    for (const result of results) {
      assert.equal(result.ok, false, label + ' must reject the batch');
      assert.equal(result.error.kind, 'batch', label);
      assert.match(result.error.message, /Некорректный ответ пакетного API/, label);
      assert.equal(result.error.retryable, false, label);
    }
    assert.equal(server.countRequests('POST', '/v1/batch'), 1, label + ' must not retry malformed GET batch');
    assert.equal(server.requests.length, 1, label);
  }
  const validServer = new FakeServer();
  validServer.setHandler('POST', '/v1/batch', {status: 200, body: {results: [item('r2', 202, {ok: 'b'}), item('r1', 200, {ok: 'a'})]}});
  const validEnv = makeEnv(validServer);
  const [va, vb] = await Promise.all([
    settlePromise(validEnv.api.apiCall('GET', '/v1/a', undefined, 'тест')),
    settlePromise(validEnv.api.apiCall('GET', '/v1/b', undefined, 'тест')),
  ]);
  assert.equal(va.ok, true);
  assert.deepEqual(va.value, {status: 200, data: {ok: 'a'}, stage: 'done'});
  assert.equal(vb.ok, true);
  assert.deepEqual(vb.value, {status: 202, data: {ok: 'b'}, stage: 'accepted'});

  const postServer = new FakeServer();
  postServer.setHandler('POST', '/v1/x', {status: 503, body: {error: 'busy'}});
  postServer.setHandler('POST', '/v1/y', {status: 503, body: {error: 'busy'}});
  const postEnv = makeEnv(postServer);
  const [px, py] = await Promise.all([
    settlePromise(postEnv.api.apiCall('POST', '/v1/x', {a: 1}, 'тест')),
    settlePromise(postEnv.api.apiCall('POST', '/v1/y', {a: 2}, 'тест')),
  ]);
  for (const result of [px, py]) {
    assert.equal(result.ok, false);
    assert.equal(result.error.kind, 'http');
    assert.equal(result.error.status, 503);
    assert.equal(result.error.retryable, true);
  }
  assert.equal(postServer.countRequests('POST', '/v1/batch'), 1);
  assert.equal(postServer.requests.length, 1);

  const getServer = new FakeServer();
  let attempts = 0;
  getServer.setHandler('GET', '/v1/a', {status: 200, body: {ok: 'a'}});
  getServer.setHandler('GET', '/v1/b', () => {
    attempts++;
    return attempts === 1 ? {status: 503, body: {error: 'busy'}} : {status: 200, body: {ok: 'b'}};
  });
  const getEnv = makeEnv(getServer);
  const [ga, gb] = await Promise.all([
    settlePromise(getEnv.api.apiCall('GET', '/v1/a', undefined, 'тест')),
    settlePromise(getEnv.api.apiCall('GET', '/v1/b', undefined, 'тест')),
  ]);
  assert.equal(ga.ok, true);
  assert.equal(gb.ok, true);
  assert.deepEqual(gb.value.data, {ok: 'b'});
  assert.equal(getServer.countRequests('POST', '/v1/batch'), 1);
  assert.equal(getServer.requests.length, 2);
  assert.equal(getServer.countRequests('GET', '/v1/b'), 1);
};

tests.sync_lists_is_single_flight_and_newer_pending_triggers_one_follow_up = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
  });
  const listsStarted = deferred();
  const gate = deferred();
  let listsCalls = 0;
  const snapshot = srv => ({status: 200, body: {
    active: srv.active,
    white: [...srv.white.keys()],
    black: [...srv.black.keys()],
    white_meta: Object.fromEntries(srv.white),
  }});
  server.setHandler('GET', '/v1/lists', ({server: srv}) => {
    listsCalls++;
    if (listsCalls === 1) {
      listsStarted.resolve();
      return {wait: gate.promise, ...snapshot(srv)};
    }
    return snapshot(srv);
  });
  const first = env.api.syncNow();
  const joined = env.api.syncNow();
  assert.strictEqual(first, joined, 'concurrent syncLists calls must join one flight');
  await Promise.race([listsStarted.promise, sleep(300).then(() => { throw new Error('first lists GET did not start'); })]);
  assert.equal(server.countRequests('GET', '/v1/profiles/status'), 1);
  assert.equal(env.api.listStatus().phase, 'syncing');
  env.api.applyListChanges([{login: 'late', list: 'white'}]);
  assert.equal(env.api.debugInfo().syncPending, true);
  gate.resolve();
  await Promise.all([first, joined]);
  await waitUntil(
    () => server.countRequests('GET', '/v1/profiles/status') === 2
      && env.api.listStatus().phase === 'done'
      && !env.api.listStatus().syncing
      && opKeys(env).length === 0,
    {label: 'single follow-up sync'},
  );
  await sleep(40);
  assert.equal(server.countRequests('GET', '/v1/profiles/status'), 2);
  assert.equal(batchRequests(server).length, 1);
  assert.equal(batchRequests(server)[0].body.operations.length, 1);
  assert.equal(batchRequests(server)[0].body.operations[0].login, 'late');
  assert(server.white.has('late'));
  assert.equal(env.api.debugInfo().syncPending, false);
  assert.equal(env.timers.intervals.length, 0);
  assert.equal(env.timers.timeouts.filter(t => t.ms === 30).length, 0);
  assert.equal(env.timers.timeouts.filter(t => t.ms === 0).length, 0);
};

tests.direct_sync_during_flight_queues_follow_up = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
  });
  const listsStarted = deferred();
  const gate = deferred();
  let listsCalls = 0;
  const snapshot = srv => ({status: 200, body: {
    active: srv.active,
    white: [...srv.white.keys()],
    black: [...srv.black.keys()],
    white_meta: Object.fromEntries(srv.white),
  }});
  server.setHandler('GET', '/v1/lists', ({server: srv}) => {
    listsCalls++;
    if (listsCalls === 1) {
      listsStarted.resolve();
      return {wait: gate.promise, ...snapshot(srv)};
    }
    return snapshot(srv);
  });
  const first = env.api.syncNow();
  await Promise.race([listsStarted.promise, sleep(300).then(() => { throw new Error('first lists GET did not start'); })]);
  const queued = env.api.syncNow();
  assert.strictEqual(queued, first, 'direct sync during flight must join the current flight');
  assert.equal(env.api.debugInfo().syncPending, true, 'direct sync during flight must schedule one follow-up');
  gate.resolve();
  await Promise.all([first, queued]);
  await waitUntil(
    () => listsCalls === 2
      && env.api.listStatus().phase === 'done'
      && !env.api.listStatus().syncing,
    {label: 'direct follow-up sync'},
  );
  await sleep(40);
  assert.equal(listsCalls, 2, 'only one direct follow-up sync should run');
  assert.equal(env.api.debugInfo().syncPending, false);
};

tests.sync_error_is_scoped_to_url_and_profile = async () => {
  const instrumented = block
    .replace('      function debugInfo(){', '      function __testSetActiveProfile(profile){activeProfile=profile;}\n      function debugInfo(){')
    .replace('return {applyListChanges,', 'return {__testSetActiveProfile,applyListChanges,');
  assert.notEqual(instrumented, block);
  const cfgA = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const cfgB = {url: 'http://localhost:8766', key: 'second-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, cfgA, {
    block: instrumented,
    store: {
      [OP_PREFIX + 'alpha']: {id: 'op-alpha', login: 'alpha', list: 'white', profile: 1, created: 1, seq: 1},
      'twh.profile.dates-migrated.v1': cfgA.url,
      'twh.api.seed.v1': cfgA.url,
    },
  });
  server.setHandler('POST', '/v1/lists/batch', {status: 503, body: {error: 'busy'}});
  await env.api.syncNow();
  let st = env.api.listStatus();
  assert.equal(st.phase, 'error');
  assert.match(st.error, /503/);
  assert(!st.error.includes(cfgA.key));
  const firstError = st.error;
  assert.equal(env.api.debugInfo().syncError, firstError);

  env.store.set('twh.api.config.v1', cfgB);
  st = env.api.listStatus();
  assert.equal(st.phase, 'pending');
  assert.equal(st.error, '');
  assert.equal(env.api.debugInfo().syncError, '');
  assert(!env.api.debugInfo().sync.includes('Не удалось синхронизировать списки'));
  env.store.set('twh.api.config.v1', cfgA);
  st = env.api.listStatus();
  assert.equal(st.phase, 'error');
  assert.equal(st.error, firstError);

  env.api.__testSetActiveProfile(2);
  assert.equal(env.api.listStatus().error, '', 'profile switch must hide foreign-scope error');
  env.api.__testSetActiveProfile(1);
  assert.equal(env.api.listStatus().error, firstError);

  const batchStarted = deferred();
  const batchRelease = deferred();
  server.setHandler('POST', '/v1/lists/batch', () => {
    batchStarted.resolve();
    return {wait: batchRelease.promise, status: 503, body: {error: 'second-fail'}};
  });
  const failing = env.api.syncNow();
  await batchStarted.promise;
  env.api.__testSetActiveProfile(2);
  batchRelease.resolve();
  await failing;
  st = env.api.listStatus();
  assert.equal(st.phase, 'other-profile');
  assert.equal(st.error, '', 'in-flight error must stay scoped to the sync run profile');
  assert.equal(env.api.debugInfo().syncError, '');
  env.api.__testSetActiveProfile(1);
  st = env.api.listStatus();
  assert.equal(st.phase, 'error');
  assert.match(st.error, /second-fail/);
  assert(!st.text.includes(cfgA.key));

  server.handlers.delete('POST /v1/lists/batch');
  await env.api.syncNow();
  st = env.api.listStatus();
  assert.equal(st.phase, 'done');
  assert.equal(st.error, '');
  assert.equal(st.pending, 0);
  assert.equal(env.api.debugInfo().syncError, '');
  env.api.__testSetActiveProfile(2);
  env.store.set('twh.api.config.v1', cfgB);
  assert.equal(env.api.listStatus().error, '', 'successful sync must clear the previous scope');
  env.api.__testSetActiveProfile(1);
  env.store.set('twh.api.config.v1', cfgA);
  assert.equal(env.api.listStatus().error, '');
  assert(!JSON.stringify(env.api.debugInfo()).includes(cfgA.key));
};

tests.timers_do_not_stack = async () => {
  const instrumented = block.replace('return {applyListChanges,', 'return {__scheduleRefreshPoll:scheduleRefreshPoll,applyListChanges,');
  assert.notEqual(instrumented, block);
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, cfg, {
    block: instrumented,
    store: {
      [OP_PREFIX + 'alpha']: {id: 'op-alpha', login: 'alpha', list: 'white', profile: 1, created: 1, seq: 1},
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
  });
  const countMs = ms => env.timers.timeouts.filter(t => t.ms === ms).length;
  assert.equal(env.timers.intervals.length, 0, 'apiIntegration must not create setInterval polling');
  assert.equal(countMs(60000), 1);
  assert.equal(countMs(20000), 0);
  for (let i = 0; i < 8; i++) env.api.__scheduleRefreshPoll();
  assert.equal(countMs(60000), 1, 'repeated refresh scheduling must not stack timers');
  assert.equal(env.timers.intervals.length, 0);

  server.setHandler('POST', '/v1/lists/batch', {status: 503, body: {error: 'busy'}});
  const results = await Promise.allSettled([
    env.api.syncNow(), env.api.syncNow(), env.api.syncNow(), env.api.syncNow(),
  ]);
  assert.equal(results.length, 4);
  await waitUntil(
    () => server.countRequests('POST', '/v1/lists/batch') >= 2
      && env.api.listStatus().phase === 'error'
      && !env.api.listStatus().syncing
      && env.api.debugInfo().syncPending === false,
    {label: 'queued follow-up failure'},
  );
  assert.equal(env.api.listStatus().phase, 'error');
  assert.equal(env.timers.intervals.length, 0);
  assert.equal(countMs(60000), 1);
  assert.equal(countMs(30000), 0);
  assert.equal(countMs(20000), 0);
  assert.equal(countMs(30), 0);
  assert.equal(countMs(0), 0);

  server.handlers.delete('POST /v1/lists/batch');
  await env.api.syncNow();
  assert.equal(env.api.listStatus().phase, 'done');
  assert.equal(env.timers.intervals.length, 0);
  assert.equal(countMs(60000), 1);
  assert.equal(countMs(20000), 0);
  assert.equal(countMs(30), 0);
  assert.equal(countMs(0), 0);
};

tests.apply_list_changes_reports_pending_delete_rollback_failure = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  let failDeletes = true;
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
    failSet: (k, v) => k === 'twh.black.v1.beta' && v === true,
    failDelete: k => failDeletes && k.startsWith(OP_PREFIX),
  });
  const result = env.api.applyListChanges([
    {login: 'alpha', list: 'white'},
    {login: 'beta', list: 'black'},
  ]);
  assert.equal(result.failed, true);
  assert.equal(result.changed, true);
  assert.equal(result.rollbackFailed, true);
  assert.match(String(result.error), /delete disabled/);
  assert.equal(env.store.has('twh.white.v1.alpha'), false);
  assert.equal(env.store.has('twh.black.v1.alpha'), false);
  assert.equal(env.store.has('twh.white.v1.beta'), false);
  assert.equal(env.store.has('twh.black.v1.beta'), false);
  assert(env.calls.f >= 2, 'rollback failure must be logged');
  const leftover = opKeys(env).map(k => env.store.get(k));
  assert.equal(leftover.length, 2);
  for (const record of leftover) {
    assert.equal(record.cancelled, true, 'orphan pending op must be neutralized');
  }
  assert.equal(env.api.listStatus().pending, 0);
  assert.equal(env.api.listStatus().otherPending, 0);
  await env.api.syncNow();
  assert.equal(batchRequests(server).length, 0, 'cancelled rollback ops must never be synced');
  env.store.set('twh.api.config.v1', cfg);
  failDeletes = false;
  env.api.discardPending();
  assert.equal(opKeys(env).length, 0, 'discard must clean neutralized rollback records');
};

tests.insert_shortcut_and_keybinds_ignore_editable_targets = async () => {
  const helperSource = extractFunctionSource('twhIsEditableTarget');
  class Element {
    constructor({tag = 'div', attrs = {}, contentEditable = false} = {}) {
      this.tag = tag.toLowerCase();
      this.attrs = attrs;
      this.isContentEditable = contentEditable === true;
    }
    matches(selector) {
      if (!/input/i.test(selector) || !/textarea/i.test(selector) || !/select/i.test(selector)) return false;
      if (['input', 'textarea', 'select'].includes(this.tag)) return true;
      if (this.attrs.role === 'textbox') return true;
      if (Object.prototype.hasOwnProperty.call(this.attrs, 'contenteditable')) {
        return String(this.attrs.contenteditable).toLowerCase() !== 'false' && selector.includes('[contenteditable]');
      }
      return false;
    }
  }
  const ctx = vm.createContext({Element});
  const helper = vm.runInContext('(' + helperSource + ')', ctx);
  const eventFor = nodes => ({target: nodes[0], composedPath: () => nodes});
  for (const editable of [
    new Element({tag: 'input'}),
    new Element({tag: 'textarea'}),
    new Element({tag: 'select'}),
    new Element({tag: 'div', attrs: {contenteditable: 'true'}}),
    new Element({tag: 'div', attrs: {contenteditable: ''}}),
    new Element({tag: 'div', attrs: {role: 'textbox'}}),
    new Element({tag: 'span', contentEditable: true}),
  ]) {
    assert.equal(helper(eventFor([new Element(), editable])), true, 'editable target/path must be filtered');
    assert.equal(helper({target: editable}), true, 'target fallback must be filtered');
  }
  for (const plain of [
    new Element({tag: 'div'}),
    new Element({tag: 'button'}),
    new Element({tag: 'div', attrs: {contenteditable: 'false'}}),
  ]) {
    assert.equal(helper(eventFor([plain])), false, 'non-editable target must not be filtered');
  }
  assert.equal(helper(null), false);
  const source = fs.readFileSync(SRC_PATH, 'utf8');
  const insertListener = source.slice(source.indexOf('document.addEventListener("keydown"'));
  assert(insertListener.includes('twhIsEditableTarget('), 'Insert/keybind listener must use the editable-target helper');
  const helperCalls = (source.match(/twhIsEditableTarget\(/g) || []).length;
  assert(helperCalls >= 3, 'helper definition and both Insert/keybind guards must use the shared helper');
};

tests.config_validation_uses_url_and_rejects_malformed_storage = async () => {
  const server = new FakeServer();
  const env = makeEnv(server, undefined);
  for (const bad of [
    {url: 'https://twitch.tv.', key: 'test-key-1234567890abcdef1234567890'},
    {url: 'https://www.twitch.tv./api', key: 'test-key-1234567890abcdef1234567890'},
    {url: 'http://example.com:8765', key: 'test-key-1234567890abcdef1234567890'},
    {url: 'https://example.com:8765', key: ''},
  ]) {
    env.store.set('twh.api.config.v1', bad);
    let err = null;
    try { await env.api.apiCall('GET', '/v1/config-invalid', undefined, 'тест'); } catch (e) { err = e; }
    assert(err);
    assert.equal(err.kind, 'config');
  }
  for (const valid of ['http://localhost:8765', 'http://127.0.0.1:8765', 'http://[::1]:8765']) {
    env.store.set('twh.api.config.v1', {url: valid, key: 'test-key-1234567890abcdef1234567890'});
    const result = await env.api.apiCall('GET', '/v1/config-valid', undefined, 'тест');
    assert.equal(result.status, 200);
  }
  env.store.set('twh.api.config.v1', 'not-an-object');
  let malformed = null;
  try { await env.api.apiCall('GET', '/v1/config-malformed', undefined, 'тест'); } catch (e) { malformed = e; }
  assert(malformed);
  assert.equal(malformed.kind, 'config');
};

tests.sync_pending_follow_up_runs_once_after_busy_clears_even_if_reentered = async () => {
  const cfg = {url: 'http://127.0.0.1:8765', key: 'test-key-1234567890abcdef1234567890'};
  const server = new FakeServer();
  const env = makeEnv(server, cfg, {
    store: {
      'twh.profile.dates-migrated.v1': cfg.url,
      'twh.api.seed.v1': cfg.url,
    },
  });
  const gate = deferred();
  let statusCalls = 0;
  server.setHandler('GET', '/v1/profiles/status', ({server: srv}) => {
    statusCalls++;
    if (statusCalls === 1) return {wait: gate.promise, status: 200, body: {active: srv.active, date_migration_open: false}};
    return {status: 200, body: {active: srv.active, date_migration_open: false}};
  });
  const first = env.api.syncNow();
  await waitUntil(() => statusCalls === 1, {label: 'first sync started'});
  env.api.applyListChanges([{login: 'one', list: 'white'}]);
  env.api.applyListChanges([{login: 'two', list: 'black'}]);
  assert.equal(env.api.debugInfo().syncPending, true);
  gate.resolve();
  await first;
  await waitUntil(
    () => env.api.listStatus().phase === 'done' && !env.api.listStatus().syncing && opKeys(env).length === 0 && batchRequests(server).length === 1,
    {label: 'coalesced follow-up sync'},
  );
  await sleep(30);
  assert.equal(statusCalls, 2, 'coalesced pending changes must trigger exactly one follow-up');
  assert.equal(batchRequests(server).length, 1);
  assert.equal(batchRequests(server)[0].body.operations.length, 2);
  assert.equal(env.api.debugInfo().syncPending, false);
  assert.equal(env.timers.intervals.length, 0);
  assert.equal(env.timers.timeouts.filter(t => t.ms === 30 || t.ms === 0).length, 0);
};

/*TEST_INSERT_MARKER*/

let failed = 0;
for (const [name, fn] of Object.entries(tests)) {
  try {
    await fn();
    console.log('PASS', name);
  } catch (err) {
    failed++;
    console.log('FAIL', name);
    console.log(err && err.stack ? err.stack : err);
  }
}
process.exit(failed ? 1 : 0);

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const crypto = require('node:crypto');
const { removeLeftProfiles, allowRequest, launchGuarded, discoverHls, discoverCandidates, probeFrames, rank, PROBE_LIMITS, DISCOVERY, browserEnv, browserChannel, browserFilter, CHROME_ARGS, countReply, watchVideo, waitForFirefox } = require('./relay-browser.cjs');

// hasBrowser() runs at load time inside test options, so this must be defined before the first test.
const CHROME_DIR = '/opt/google/chrome';
const fakeResolve = async h => h !== 'rebind.example';
const flush = () => new Promise(resolve => setImmediate(resolve));

function emitter() {
  const handlers = {};
  return {
    on(ev, fn) { (handlers[ev] ||= []).push(fn); },
    emit(ev, ...args) { for (const fn of handlers[ev] || []) fn(...args); },
  };
}

function fakeChromium({ launchReject = false, launchHold = null, handlerWorks = true, gotoReject = false, gotoHang = false, onGoto = () => {} } = {}) {
  const state = { launchOpts: null, contextOpts: null, closed: false, route: null, wsRoute: null, profile: null, preferences: null, opened: [], cdp: [], gotoArgs: null, mainFrame: { main: true }, frames: [] };
  const pendingGotos = [];
  const browser = Object.assign(emitter(), {
    async newContext(opts) { state.contextOpts = opts; return context; },
    // Like Playwright: closing rejects pending navigations and emits 'disconnected'.
    async close() {
      state.closed = true;
      for (const reject of pendingGotos.splice(0)) reject(new Error('browser closed'));
      browser.emit('disconnected');
    },
  });
  const context = Object.assign(emitter(), {
    async route(pattern, fn) { state.route = fn; },
    async routeWebSocket(matcher, fn) { state.wsRoute = fn; },
    async newPage() { return page; },
    async newCDPSession() { return { send: async method => { state.cdp.push(method); } }; },
  });
  const page = Object.assign(emitter(), {
    closed: false,
    mainFrame: () => state.mainFrame,
    frames: () => state.frames,
    async goto(url, opts) {
      state.gotoArgs = { url, opts };
      if (gotoReject) throw new Error('net::ERR_FAILED');
      if (gotoHang) await new Promise((_, reject) => pendingGotos.push(reject));
      await onGoto(page);
    },
    async close() { page.closed = true; },
    async waitForEvent() { if (!handlerWorks) throw new Error('timeout'); },
    async evaluate(_fn, link) { state.opened.push(link); },
  });
  const chromium = {
    executablePath: () => __filename,
    async launch(opts) {
      state.launchOpts = opts;
      if (launchHold) await launchHold;
      if (launchReject) throw new Error('no browser');
      return browser;
    },
    async launchPersistentContext(profile, opts) {
      state.profile = profile;
      state.preferences = JSON.parse(fs.readFileSync(path.join(profile, 'Default', 'Preferences'), 'utf8'));
      await chromium.launch(opts);
      return Object.assign(context, { browser: () => browser, pages: () => [page], once: (_event, fn) => browser.on('disconnected', fn) });
    },
  };
  return { chromium, state, browser, context, page };
}

function fakeResponse(url, { status = 200, headers = {}, body = Buffer.alloc(0), frame = null } = {}) {
  const r = { calls: 0, url: () => url, status: () => status, headers: () => headers, frame: () => frame, body: async () => { r.calls++; return body; } };
  return r;
}

function fakeRoute(url, { nav = false, frame = null } = {}) {
  const calls = [];
  const route = {
    request: () => ({ url: () => url, isNavigationRequest: () => nav, frame: () => frame }),
    continue: async () => calls.push('continue'),
    abort: async (reason) => calls.push(`abort:${reason ?? ''}`),
  };
  return { calls, route };
}

test('allowRequest table', async () => {
  const allowed = ['https://cdn.example/a.m3u8', 'data:text/plain,x', 'wss://chat.example/ws'];
  const blocked = ['http://cdn.example/', 'ws://chat.example/', 'https://127.0.0.1/', 'https://192.168.1.1/', 'https://[::1]/', 'https://localhost/', 'https://cdn.example:8443/', 'https://rebind.example/'];
  for (const url of allowed) assert.equal(await allowRequest(url, { resolve: fakeResolve }), true, url);
  for (const url of blocked) assert.equal(await allowRequest(url, { resolve: fakeResolve }), false, url);
  assert.equal(await allowRequest('https://evil.example/', { mainNavigation: true, navigateHosts: ['site.example'], resolve: fakeResolve }), false);
  assert.equal(await allowRequest('https://site.example/watch/x', { mainNavigation: true, navigateHosts: ['site.example'], resolve: fakeResolve }), true);
  assert.equal(await allowRequest('https://cdn.example/x', { mainNavigation: false, navigateHosts: ['site.example'], resolve: fakeResolve }), true);
});

test('allowRequest treats a throwing resolver as blocked', async () => {
  assert.equal(await allowRequest('https://cdn.example/x', { resolve: async () => { throw new Error('dns'); } }), false);
});

test('launchGuarded coalesces only pending same-host HTTP and WebSocket lookups', async () => {
  let release; const held = new Promise(r => { release = r; }); const calls = [];
  const { chromium, state } = fakeChromium();
  await launchGuarded({ chromium, resolve: async host => { calls.push(host); await held; return true; } });
  const a = fakeRoute('https://same.example/a');
  const ws = { url: () => 'wss://same.example/ws', connectToServer() { this.connected = true; }, async close() { this.closed = true; } };
  const one = state.route(a.route), two = state.wsRoute(ws);
  await flush(); assert.deepEqual(calls, ['same.example']);
  release(); await Promise.all([one, two]);
  assert.deepEqual(a.calls, ['continue']); assert.equal(ws.connected, true);
});

test('launchGuarded isolates pending hosts and each browser launch', async () => {
  const calls = [], releases = [];
  const resolve = async host => { calls.push(host); await new Promise(r => releases.push(r)); return true; };
  const first = fakeChromium(), second = fakeChromium();
  await launchGuarded({ chromium: first.chromium, resolve }); await launchGuarded({ chromium: second.chromium, resolve });
  const tasks = [first.state.route(fakeRoute('https://a.example/').route), first.state.route(fakeRoute('https://b.example/').route), second.state.route(fakeRoute('https://a.example/').route)];
  await flush(); assert.deepEqual(calls.sort(), ['a.example', 'a.example', 'b.example']);
  releases.splice(0).forEach(r => r()); await Promise.all(tasks);
});

test('launchGuarded retries denied and rejected lookups and observes fresh answers', async () => {
  for (const reject of [false, true]) {
    let release, calls = 0; const held = new Promise(r => { release = r; });
    const { chromium, state } = fakeChromium();
    await launchGuarded({ chromium, resolve: async () => { calls++; await held; if (reject && calls === 1) throw Error('dns'); return calls > 1; } });
    const first = fakeRoute('https://fresh.example/');
    const socket = { url: () => 'wss://fresh.example/ws', connectToServer() { this.connected = true; }, async close() { this.closed = true; } };
    const tasks = [state.route(first.route), state.wsRoute(socket)];
    await flush(); assert.equal(calls, 1); release(); await Promise.all(tasks);
    const retry = fakeRoute('https://fresh.example/'); await state.route(retry.route);
    assert.equal(calls, 2); assert.deepEqual(first.calls, ['abort:blockedbyclient']); assert.equal(socket.closed, true);
    assert.deepEqual(retry.calls, ['continue']);
  }
});

test('launchGuarded does not reuse a settled allowed answer', async () => {
  let allow = true, calls = 0;
  const { chromium, state } = fakeChromium();
  await launchGuarded({ chromium, resolve: async () => { calls++; return allow; } });
  const first = fakeRoute('https://answer.example/'); await state.route(first.route);
  allow = false;
  const second = fakeRoute('https://answer.example/'); await state.route(second.route);
  assert.equal(calls, 2); assert.deepEqual(first.calls, ['continue']); assert.deepEqual(second.calls, ['abort:blockedbyclient']);
});

async function withChannel(value, fn) {
  const saved = process.env.BEAMOS_BROWSER_CHANNEL;
  if (value === undefined) delete process.env.BEAMOS_BROWSER_CHANNEL;
  else process.env.BEAMOS_BROWSER_CHANNEL = value;
  try {
    return await fn();
  } finally {
    if (saved === undefined) delete process.env.BEAMOS_BROWSER_CHANNEL;
    else process.env.BEAMOS_BROWSER_CHANNEL = saved;
  }
}

test('launch options are service-safe and contexts block workers and downloads', async () => {
  const { chromium, state } = fakeChromium();
  await withChannel(undefined, () => launchGuarded({ chromium, resolve: fakeResolve }));
  assert.equal(state.launchOpts.headless, true);
  assert.equal(state.launchOpts.chromiumSandbox, true);
  assert.equal('channel' in state.launchOpts, false);
  assert.deepEqual(state.launchOpts.args, CHROME_ARGS);
  assert.deepEqual(state.launchOpts.env, browserEnv());
  assert.equal(state.contextOpts.serviceWorkers, 'block');
  assert.equal(state.contextOpts.acceptDownloads, false);
});

test('BEAMOS_BROWSER_CHANNEL=chrome selects the Chrome channel with the same sandboxed options', async () => {
  const { chromium, state } = fakeChromium();
  await withChannel('chrome', () => launchGuarded({ chromium, resolve: fakeResolve }));
  assert.equal(state.launchOpts.channel, 'chrome');
  assert.equal(state.launchOpts.headless, true);
  assert.equal(state.launchOpts.chromiumSandbox, true);
  assert.deepEqual(state.launchOpts.args, CHROME_ARGS);
  assert.equal(state.launchOpts.args.some(a => /sandbox|user-agent/i.test(a)), false);
  assert.equal('BEAMOS_BROWSER_CHANNEL' in state.launchOpts.env, false);
});

test('browserChannel accepts only chrome and chromium and fails closed on anything else', async () => {
  assert.equal(browserChannel({}), undefined);
  assert.equal(browserChannel({ BEAMOS_BROWSER_CHANNEL: '' }), undefined);
  assert.equal(browserChannel({ BEAMOS_BROWSER_CHANNEL: 'chrome' }), 'chrome');
  assert.equal(browserChannel({ BEAMOS_BROWSER_CHANNEL: 'chromium' }), 'chromium');
  for (const bad of ['msedge', 'Chromium', 'Chrome', 'chrome-beta', ' chrome']) {
    assert.throws(() => browserChannel({ BEAMOS_BROWSER_CHANNEL: bad }), { code: 'browser_unavailable' }, bad);
  }
  const { chromium, state } = fakeChromium();
  await assert.rejects(withChannel('msedge', () => launchGuarded({ chromium, resolve: fakeResolve })), { code: 'browser_unavailable' });
  assert.equal(state.launchOpts, null);
});

test('BEAMOS_BROWSER_CHANNEL=chromium: a profile of its own that catches mailto:, proved before any page is opened', async () => {
  const { chromium, state, browser } = fakeChromium();
  await withChannel('chromium', () => launchGuarded({ chromium, resolve: fakeResolve }));
  assert.equal(state.launchOpts.channel, 'chromium');
  assert.equal(state.launchOpts.serviceWorkers, 'block');
  assert.equal(state.launchOpts.acceptDownloads, false);
  assert.equal(state.launchOpts.headless, true);
  assert.equal(state.launchOpts.chromiumSandbox, true);
  assert.deepEqual(state.launchOpts.args.slice(0, CHROME_ARGS.length), CHROME_ARGS);
  assert.equal(state.launchOpts.args.some(a => /no-sandbox|user-agent|AutomationControlled/i.test(a)), false);
  assert.deepEqual(state.preferences.custom_handlers.registered_protocol_handlers.map(h => [h.protocol, new URL(h.url).hostname]), [['web+beamos', 'handler.beamos.invalid'], ['mailto', 'handler.beamos.invalid']]);
  assert.deepEqual(state.opened, ['web+beamos:x', 'mailto:x']);
  assert.deepEqual(state.cdp, ['WebAuthn.enable']);
  await browser.close();
  for (let i = 0; i < 50 && fs.existsSync(state.profile); i++) await new Promise(resolve => setTimeout(resolve, 20));
  assert.equal(fs.existsSync(state.profile), false);
});

test('profiles that a crashed relay left are removed, and those of a running relay stay', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const gone = require('node:child_process').spawnSync(process.execPath, ['-e', '']).pid;
  const keep = [`beamos-browser-${process.pid}-a`, `beamos-browser-${process.ppid}-b`, 'beamos-browser-c', `other-${gone}-d`].sort();
  for (const name of [...keep, `beamos-browser-${gone}-e`]) fs.mkdirSync(path.join(dir, name, 'Default'), { recursive: true });
  removeLeftProfiles(dir);
  for (let i = 0; i < 100 && fs.readdirSync(dir).length > keep.length; i++) await new Promise(resolve => setTimeout(resolve, 20));
  assert.deepEqual(fs.readdirSync(dir).sort(), keep);
});

test('BEAMOS_BROWSER_CHANNEL=chromium: no browser when mailto: is not caught, and mailto: itself is not tried', async () => {
  const { chromium, state } = fakeChromium({ handlerWorks: false });
  await assert.rejects(withChannel('chromium', () => launchGuarded({ chromium, resolve: fakeResolve })), { code: 'browser_unavailable' });
  assert.deepEqual(state.opened, ['web+beamos:x']);
  assert.equal(state.closed, true);
});

test('BEAMOS_BROWSER_CHANNEL=chromium: the headless shell is used until the complete browser is unpacked', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const folder = path.join(dir, 'chromium-1234');
  fs.mkdirSync(folder);
  const channel = async () => {
    const { chromium, state } = fakeChromium();
    chromium.executablePath = () => path.join(folder, 'chrome-linux', 'chrome');
    await withChannel('chromium', () => launchGuarded({ chromium, resolve: fakeResolve }));
    return state.launchOpts.channel;
  };
  assert.equal(await channel(), undefined);
  fs.writeFileSync(path.join(folder, 'INSTALLATION_COMPLETE'), '');
  assert.equal(await channel(), 'chromium');
});

test('BEAMOS_BROWSER_FILTER: unset changes nothing, 1 adds the proxy, anything else fails closed', async () => {
  const args = async opts => { const f = fakeChromium(); await withChannel(undefined, () => launchGuarded({ chromium: f.chromium, ...opts })); return f.state.launchOpts.args; };
  assert.equal(browserFilter({}), undefined);
  assert.equal(browserFilter({ BEAMOS_BROWSER_FILTER: '' }), undefined);
  assert.throws(() => browserFilter({ BEAMOS_BROWSER_FILTER: 'true' }), { code: 'browser_unavailable' });
  assert.deepEqual(await args(), CHROME_ARGS);
  const port = await browserFilter({ BEAMOS_BROWSER_FILTER: '1' })();
  assert.deepEqual(await args({ filter: async () => port }), [...CHROME_ARGS, `--proxy-server=http://127.0.0.1:${port}`, '--proxy-bypass-list=<-loopback>']);
  await assert.rejects(args({ filter: async () => { throw new Error('no port'); } }), { code: 'browser_unavailable' });
});

test('Firefox: as before without the filter, and never without its profile when the filter is on', async t => {
  const { chromium } = fakeChromium(), launched = [];
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const folder = path.join(dir, 'firefox-1234');
  let profiles = 0;
  const firefox = { executablePath: () => path.join(folder, 'firefox', 'firefox'), launch: async opts => { launched.push(opts); return chromium.launch(opts); }, launchPersistentContext: async () => { profiles++; throw new Error('no profile'); } };
  await launchGuarded({ firefox, resolve: fakeResolve });
  assert.deepEqual(launched, [{ headless: true, env: browserEnv(), firefoxUserPrefs: { 'media.peerconnection.enabled': false } }]);
  const refused = () => assert.rejects(launchGuarded({ firefox, resolve: fakeResolve, filter: async () => 1 }), { code: 'browser_unavailable' });
  await refused();
  assert.equal(profiles, 0, 'not while it is unpacked only in part');
  fs.mkdirSync(folder);
  fs.writeFileSync(path.join(folder, 'INSTALLATION_COMPLETE'), '');
  await refused();
  assert.equal(profiles, 1);
  assert.equal(launched.length, 1);
});

test('browser environment excludes secrets and keeps required variables', async () => {
  const saved = { ...process.env };
  try {
    Object.assign(process.env, { BEAMOS_TOKEN: 'synthetic-token-0123456789abcdef0123456789', AWS_SECRET_ACCESS_KEY: 'synthetic-aws', BEAMOS_BASE_URL: 'http://192.0.2.1:18763', HOME: '/tmp', TZ: 'UTC' });
    const { chromium, state } = fakeChromium();
    await launchGuarded({ chromium, resolve: fakeResolve });
    const env = state.launchOpts.env;
    for (const key of ['BEAMOS_TOKEN', 'AWS_SECRET_ACCESS_KEY', 'BEAMOS_BASE_URL']) assert.equal(key in env, false, key);
    assert.equal(JSON.stringify(env).includes('synthetic'), false);
    assert.equal(env.PATH, process.env.PATH);
    assert.equal(env.HOME, '/tmp');
    assert.equal(env.TZ, 'UTC');
    assert.deepEqual(browserEnv({ PATH: '/bin', BEAMOS_TOKEN: 'x', LANG: 'C.UTF-8' }), { PATH: '/bin', LANG: 'C.UTF-8' });
  } finally {
    for (const key of Object.keys(process.env)) if (!(key in saved)) delete process.env[key];
    Object.assign(process.env, saved);
  }
});

test('route and websocket handlers enforce the guard', async () => {
  const { chromium, state, page } = fakeChromium();
  await launchGuarded({ chromium, resolve: fakeResolve });
  const blockedRoute = fakeRoute('https://10.0.0.1/x');
  await state.route(blockedRoute.route);
  assert.deepEqual(blockedRoute.calls, ['abort:blockedbyclient']);
  const okRoute = fakeRoute('https://cdn.example/x');
  await state.route(okRoute.route);
  assert.deepEqual(okRoute.calls, ['continue']);

  const calls = [];
  const wsBlocked = { url: () => 'ws://10.0.0.1/', connectToServer: () => calls.push('connect'), close: async () => calls.push('close') };
  await state.wsRoute(wsBlocked);
  const wsOk = { url: () => 'wss://chat.example/', connectToServer: () => calls.push('connect'), close: async () => calls.push('close') };
  await state.wsRoute(wsOk);
  assert.deepEqual(calls, ['close', 'connect']);
  assert.ok(page);
});

test('navigation to the main frame is judged by navigateHosts', async () => {
  const { chromium, state } = fakeChromium();
  await launchGuarded({ chromium, navigateHosts: ['site.example'], resolve: fakeResolve });
  const nav = fakeRoute('https://evil.example/', { nav: true, frame: state.mainFrame });
  await state.route(nav.route);
  assert.deepEqual(nav.calls, ['abort:blockedbyclient']);
  const sub = fakeRoute('https://cdn.example/x', { nav: false, frame: {} });
  await state.route(sub.route);
  assert.deepEqual(sub.calls, ['continue']);
});

test('popups are closed and the main page is kept', async () => {
  const { chromium, state, context, page } = fakeChromium();
  await launchGuarded({ chromium, resolve: fakeResolve });
  const popup = Object.assign(emitter(), { closed: false, async close() { this.closed = true; } });
  context.emit('page', popup);
  await flush();
  assert.equal(popup.closed, true);
  assert.equal(page.closed, false);
});

test('launch failure rejects with browser_unavailable', async () => {
  const { chromium } = fakeChromium({ launchReject: true });
  await assert.rejects(launchGuarded({ chromium, resolve: fakeResolve }), { code: 'browser_unavailable' });
});

test('discoverHls resolves the first https playlist response and closes the browser', async () => {
  const { chromium, state } = fakeChromium({ onGoto: page => page.emit('response', fakeResponse('https://cdn.example/live/index.m3u8?token=abc')) });
  assert.equal(await discoverHls({ url: 'https://pub.example/player', chromium, timeoutMs: 1000, probeMs: 5, settleMs: 20, resolve: fakeResolve }), 'https://cdn.example/live/index.m3u8?token=abc');
  assert.equal(state.closed, true);
});

test('discoverHls matches playlist content-type on a non-.m3u8 path', async () => {
  const { chromium, state } = fakeChromium({ onGoto: page => page.emit('response', fakeResponse('https://cdn.example/play', { headers: { 'content-type': 'application/vnd.apple.mpegurl' } })) });
  assert.equal(await discoverHls({ url: 'https://pub.example/player', chromium, timeoutMs: 1000, probeMs: 5, settleMs: 20, resolve: fakeResolve }), 'https://cdn.example/play');
  assert.equal(state.closed, true);
});

test('discoverHls ignores plain http, private and non-443 responses and times out to null', async () => {
  const { chromium, state } = fakeChromium({ onGoto: page => ['http://cdn.example/x.m3u8', 'https://10.0.0.1/x.m3u8', 'https://cdn.example:8443/x.m3u8'].forEach(u => page.emit('response', fakeResponse(u))) });
  assert.equal(await discoverHls({ url: 'https://pub.example/player', chromium, timeoutMs: 50, resolve: fakeResolve }), null);
  assert.equal(state.closed, true);
});

// A frame whose probe returns `results`; a list of URL strings becomes one video of `area` naming them.
// `parent` and `view` (the iframe element's area and centre hit in the parent) make it an embedded frame.
function fakeFrame(results, { area = 0, parent = null, view = { area: 1e6, hit: true }, url = 'https://pub.example/' } = {}) {
  const shape = r => (Array.isArray(r) && r.every(x => typeof x === 'string') ? { videos: [{ area, srcs: r }], clicked: 0 } : r);
  const f = {
    calls: 0, args: [], parentFrame: () => parent, url: () => url,
    async frameElement() { return { evaluate: async () => view, dispose: async () => {} }; },
    async evaluate(fn, arg) { f.args.push(arg); const r = typeof results === 'function' ? results(f.calls, arg) : results; f.calls++; if (r instanceof Error) throw r; return shape(r); },
  };
  return f;
}

test('discoverHls finds a playlist named by a video in an embedded frame and skips unsafe candidates', async () => {
  const { chromium, state } = fakeChromium();
  const broken = fakeFrame(new Error('frame detached'));
  const embed = fakeFrame(['http://cdn.example/a.m3u8', 'https://10.0.0.1/a.m3u8', 'https://cdn.example:8443/a.m3u8', 'https://user:pw@cdn.example/a.m3u8', 'https://cdn.example/live.m3u8']);
  state.frames = [fakeFrame([]), broken, embed];
  assert.equal(await discoverHls({ url: 'https://pub.example/page', chromium, timeoutMs: 1000, probeMs: 5, settleMs: 20, resolve: fakeResolve }), 'https://cdn.example/live.m3u8');
  assert.ok(broken.calls >= 1);
  assert.equal(state.closed, true);
});

test('discoverHls catches a playlist requested only after the probe starts playback', async () => {
  const { chromium, state, page } = fakeChromium();
  // The first probe stands in for play(); the player then requests its playlist over the network.
  state.frames = [fakeFrame(n => { if (n === 0) setImmediate(() => page.emit('response', fakeResponse('https://cdn.example/after-play.m3u8'))); return []; })];
  assert.equal(await discoverHls({ url: 'https://pub.example/page', chromium, timeoutMs: 1000, probeMs: 5, settleMs: 20, resolve: fakeResolve }), 'https://cdn.example/after-play.m3u8');
  assert.ok(state.frames[0].calls >= 1);
  assert.equal(state.closed, true);
});

test('discoverHls with only unsafe video candidates times out to null and stops probing', async () => {
  const { chromium, state } = fakeChromium();
  const frame = fakeFrame(['http://cdn.example/a.m3u8', 'https://192.168.1.5/a.m3u8']);
  state.frames = [frame];
  assert.equal(await discoverHls({ url: 'https://pub.example/page', chromium, timeoutMs: 60, probeMs: 5, resolve: fakeResolve }), null);
  assert.equal(state.closed, true);
  const after = frame.calls;
  assert.ok(after >= 1);
  await new Promise(r => setTimeout(r, 30));
  assert.equal(frame.calls, after);
});

test('discoverHls aborted while probing resolves null and closes the browser', async () => {
  const ac = new AbortController();
  const { chromium, state } = fakeChromium();
  state.frames = [fakeFrame([])];
  const p = discoverHls({ url: 'https://pub.example/page', chromium, timeoutMs: 30000, probeMs: 5, resolve: fakeResolve, signal: ac.signal });
  setTimeout(() => ac.abort(), 30);
  assert.equal(await p, null);
  assert.equal(state.closed, true);
});

test('probeFrames fails closed on malicious frame results and honours the caps', async () => {
  const long = 'https://cdn.example/' + 'a'.repeat(PROBE_LIMITS.urlLength) + '.m3u8';
  const top = { parentFrame: () => null };
  const junk = [null, 'https://cdn.example/x.m3u8', { videos: 'https://cdn.example/x.m3u8' }, { videos: [{ area: 'huge', srcs: 'https://cdn.example/x.m3u8' }] },
    { videos: [{ area: Infinity, srcs: [{ toString: () => 'https://cdn.example/x.m3u8' }, 42, long, 'not a url', 'https://[::1]/a.m3u8'] }], clicked: 1e9 }].map(r => Object.assign(fakeFrame(r), top));
  const out = await probeFrames({ frames: () => junk });
  assert.deepEqual(out.found, []);
  assert.equal(out.clicked, 0);
  assert.ok([...out.areas.values()].every(a => a === 0));
  const flood = [...Array(PROBE_LIMITS.sources + 1)].map(() => 'http://cdn.example/a.m3u8');
  const many = { videos: [...Array(PROBE_LIMITS.videos)].map(() => ({ area: 1, srcs: flood })).concat([{ area: 1, srcs: ['https://cdn.example/late.m3u8'] }]) };
  assert.deepEqual((await probeFrames({ frames: () => [Object.assign(fakeFrame(many), top)] })).found, []);
  const frames = [...Array(PROBE_LIMITS.frames)].map(() => fakeFrame([]));
  const extra = fakeFrame(['https://cdn.example/extra.m3u8']);
  assert.deepEqual((await probeFrames({ frames: () => [...frames, extra] })).found, []);
  assert.equal(extra.calls, 0);
});

test('probeFrames caps an embedded video by its iframe and grants clicks only to uncovered frames within the budget', async () => {
  const main = fakeFrame({ videos: [], clicked: 0 });
  const tiny = fakeFrame(['https://cdn.example/tiny.m3u8'], { area: 1e6, parent: main, view: { area: 100, hit: true } });
  const covered = fakeFrame((n, arg) => ({ videos: [], clicked: arg.clicks }), { parent: main, view: { area: 5e5, hit: false } });
  const hidden = fakeFrame(['https://cdn.example/hidden.m3u8'], { area: 1e6, parent: main, view: { area: 0, hit: false } });
  const deep = fakeFrame(['https://cdn.example/deep.m3u8'], { area: 1e6, parent: tiny, view: { area: 5e5, hit: true } });
  const out = await probeFrames({ frames: () => [main, tiny, covered, hidden, deep] }, { clicks: 1, waiting: new WeakSet([main, covered, tiny]) });
  assert.deepEqual(out.found.map(c => [c.url, c.area]), [['https://cdn.example/tiny.m3u8', 100], ['https://cdn.example/hidden.m3u8', 0], ['https://cdn.example/deep.m3u8', 100]]);
  assert.deepEqual([main, tiny, covered, hidden, deep].map(f => f.args[0].clicks), [1, 0, 0, 0, 0]);
  const none = await probeFrames({ frames: () => [main, covered] }, { clicks: 0, waiting: new WeakSet([main]) });
  assert.equal(none.clicked, 0);
  // A frame that never reported a waiting player gets no press even with budget left.
  const idle = fakeFrame((n, arg) => ({ videos: [], clicked: arg.clicks }));
  idle.parentFrame = () => null;
  assert.equal((await probeFrames({ frames: () => [idle] }, { clicks: 3 })).clicked, 0);
});

test('rank orders by visible player area, uses exact DOM area over the frame, keeps ads last and dedupes', () => {
  const frame = { url: () => 'https://player.example/embed' };
  const adFrame = { url: () => 'https://ads.example/vast/x' };
  const seen = new Map([
    ['https://cdn.example/net-main.m3u8', { order: 0, frames: new Set([frame]), ad: false }],
    ['https://cdn.example/small-dom.m3u8', { order: 1, frames: new Set([frame]), ad: false }],
    ['https://cdn.example/ad-frame.m3u8', { order: 2, frames: new Set([adFrame]), ad: false }],
    ['https://cdn.example/preroll/x.m3u8', { order: 3, frames: new Set(), ad: true }],
    ['https://cdn.example/unknown.m3u8', { order: 4, frames: new Set(), ad: false }],
  ]);
  const latest = {
    found: [{ url: 'https://cdn.example/small-dom.m3u8', area: 50 }, { url: 'https://cdn.example/preroll/x.m3u8', area: 9e5 }],
    areas: new Map([[frame, 4e5], [adFrame, 9e5]]),
  };
  // Ads sort last even when larger than a zero-area non-ad.
  assert.deepEqual(rank(seen, latest), ['https://cdn.example/net-main.m3u8', 'https://cdn.example/small-dom.m3u8', 'https://cdn.example/unknown.m3u8', 'https://cdn.example/ad-frame.m3u8', 'https://cdn.example/preroll/x.m3u8']);
});

test('discoverCandidates reports each candidate once when it is first seen, but no likely ad, and marks its steps', async () => {
  const { chromium, state, page } = fakeChromium();
  const main = fakeFrame({ videos: [{ area: 4e5, srcs: [] }], clicked: 0 });
  state.frames = [main];
  const early = [], marks = [];
  page.goto = async () => {
    for (const name of ['main', 'main', 'preroll/ad', 'other']) page.emit('response', fakeResponse(`https://cdn.example/${name}.m3u8`, { frame: main }));
  };
  const list = await discoverCandidates({ url: 'https://pub.example/page', chromium, timeoutMs: 1000, probeMs: 5, settleMs: 30, resolve: fakeResolve,
    onCandidate: u => early.push(u), diag: { mark: name => { if (!marks.includes(name)) marks.push(name); } } });
  assert.deepEqual(early, ['https://cdn.example/main.m3u8', 'https://cdn.example/other.m3u8']);
  assert.equal(list.at(-1), 'https://cdn.example/preroll/ad.m3u8');
  assert.deepEqual(marks.sort(), ['browser', 'page', 'playlist']);
});

test('discoverCandidates collects network and DOM candidates across frames, deduped, bounded and ranked', async () => {
  const { chromium, state, page } = fakeChromium();
  const main = fakeFrame({ videos: [{ area: 4e5, srcs: [] }], clicked: 0 });
  const adEmbed = fakeFrame(['https://cdn.example/named.m3u8', 'https://cdn.example/named.m3u8'], { area: 9e5, parent: main, view: { area: 300 * 250, hit: true } });
  state.frames = [main, adEmbed];
  let n = 0;
  page.goto = async () => {
    const big = 'https://cdn.example/' + 'a'.repeat(PROBE_LIMITS.urlLength) + '.m3u8';
    page.emit('response', fakeResponse(big, { frame: main }));
    for (let i = 0; i < DISCOVERY.maxSeen + 5; i++) page.emit('response', fakeResponse(`https://cdn.example/flood${i}.m3u8`));
    page.emit('response', fakeResponse('https://cdn.example/main.m3u8', { frame: main }));
    page.emit('response', fakeResponse('https://cdn.example/main.m3u8', { frame: main }));
    n++;
  };
  const list = await discoverCandidates({ url: 'https://pub.example/page', chromium, timeoutMs: 1000, probeMs: 5, settleMs: 30, resolve: fakeResolve });
  assert.equal(n, 1);
  assert.equal(list.length, DISCOVERY.maxCandidates);
  assert.equal(new Set(list).size, list.length);
  assert.ok(list.every(u => u.length <= PROBE_LIMITS.urlLength));
  // The network flood filled its share of the set before main.m3u8 arrived, so that network URL was dropped,
  // but the URL the DOM names was still admitted.
  assert.equal(list.includes('https://cdn.example/main.m3u8'), false);
  assert.equal(list[0], 'https://cdn.example/named.m3u8');
  assert.equal(state.closed, true);

  const second = fakeChromium();
  const m2 = fakeFrame({ videos: [{ area: 4e5, srcs: [] }], clicked: 0 });
  const e2 = fakeFrame(['https://cdn.example/small.m3u8'], { area: 9e5, parent: m2, view: { area: 300 * 250, hit: true } });
  second.state.frames = [m2, e2];
  second.page.goto = async () => { second.page.emit('response', fakeResponse('https://cdn.example/small.m3u8', { frame: e2 })); second.page.emit('response', fakeResponse('https://cdn.example/main.m3u8', { frame: m2 })); };
  assert.deepEqual(await discoverCandidates({ url: 'https://pub.example/page', chromium: second.chromium, timeoutMs: 1000, probeMs: 5, settleMs: 30, resolve: fakeResolve }), ['https://cdn.example/main.m3u8', 'https://cdn.example/small.m3u8']);
});

test('discoverCandidates caps player control presses across polling passes', async () => {
  const { chromium, state } = fakeChromium();
  const main = fakeFrame((n, arg) => ({ videos: [], clicked: arg.clicks, waiting: 1 }));
  main.parentFrame = () => null;
  state.frames = [main];
  await discoverCandidates({ url: 'https://pub.example/page', chromium, timeoutMs: 600, probeMs: 5, resolve: fakeResolve });
  assert.ok(main.calls > DISCOVERY.maxClicks + 1);
  assert.equal(main.args[0].clicks, 0);
  assert.equal(main.args.reduce((n, a) => n + a.clicks, 0), DISCOVERY.maxClicks);
});

test('discoverCandidates gives the click budget to a later iframe with a player, not to earlier frames without one', async () => {
  const { chromium, state } = fakeChromium();
  const main = fakeFrame({ videos: [], clicked: 0, waiting: 0 });
  main.parentFrame = () => null;
  const empties = [...Array(DISCOVERY.maxClicks + 1)].map(() => fakeFrame({ videos: [], clicked: 0, waiting: 0 }, { parent: main }));
  // Like the in-page marker: once pressed, the player is no longer waiting.
  let pressed = false;
  const player = fakeFrame((n, arg) => {
    if (arg.clicks && !pressed) { pressed = true; return { videos: [], clicked: 1, waiting: 0 }; }
    return { videos: [], clicked: 0, waiting: pressed ? 0 : 1 };
  }, { parent: main });
  state.frames = [main, ...empties, player];
  await discoverCandidates({ url: 'https://pub.example/page', chromium, timeoutMs: 600, probeMs: 5, resolve: fakeResolve });
  assert.ok([main, ...empties].every(f => f.args.every(a => a.clicks === 0)));
  assert.equal(player.args.reduce((n, a) => n + a.clicks, 0), 1);
});

test('aborting before chromium.launch resolves closes the browser and rejects', async () => {
  const ac = new AbortController();
  let release;
  const { chromium, state } = fakeChromium({ launchHold: new Promise(r => { release = r; }) });
  const p = launchGuarded({ chromium, resolve: fakeResolve, signal: ac.signal });
  ac.abort();
  release();
  await assert.rejects(p, { code: 'source_error' });
  assert.equal(state.closed, true);
  assert.equal(state.contextOpts, null);
});

test('discoverHls aborted mid-wait resolves null quickly and closes the browser', async () => {
  const ac = new AbortController();
  const { chromium, state } = fakeChromium();
  const started = Date.now();
  const p = discoverHls({ url: 'https://pub.example/player', chromium, timeoutMs: 30000, resolve: fakeResolve, signal: ac.signal });
  setTimeout(() => ac.abort(), 20);
  assert.equal(await p, null);
  assert.ok(Date.now() - started < 1000);
  assert.equal(state.closed, true);
});

test('real chromium blocks private and plain-http requests', { skip: !hasBrowser() }, async () => {
  const { chromium } = require('playwright');
  const g = await launchGuarded({ chromium, resolve: async () => true });
  const failed = [];
  try {
    g.page.on('requestfailed', r => failed.push([r.url(), r.failure()?.errorText]));
    await g.page.setContent('<img src="https://10.0.0.1/a.png"><img src="http://example.com/b.png"><img src="https://localhost/c.png">');
    const deadline = Date.now() + 5000;
    while (failed.length < 3 && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 50));
    assert.equal(failed.length, 3);
    for (const [, text] of failed) assert.match(text, /ERR_BLOCKED_BY_CLIENT/);
  } finally {
    await g.close();
  }
});

const complete = () => hasBrowser() && browserChannel() === 'chromium';
const page = async (g, html) => {
  await g.context.route('https://page.example/**', route => (route.request().url().endsWith('.pdf')
    ? route.fulfill({ contentType: 'application/pdf', body: '%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 9 9]>>endobj\ntrailer<</Root 1 0 R>>' })
    : route.fulfill({ contentType: 'text/html', body: html })));
  await g.page.goto('https://page.example/');
};

test('real complete chromium: nothing of the proof is left when the browser is handed over', { skip: !complete() }, async () => {
  const { chromium } = require('playwright');
  const slow = {
    executablePath: () => chromium.executablePath(),
    launchPersistentContext: async (...args) => {
      const context = await chromium.launchPersistentContext(...args), route = context.route.bind(context);
      context.route = (pattern, handler) => route(pattern, r => {
        const fulfill = r.fulfill.bind(r);
        r.fulfill = async answer => { await new Promise(resolve => setTimeout(resolve, 200)); return fulfill(answer); };
        return handler(r);
      });
      return context;
    },
  };
  const g = await launchGuarded({ chromium: slow, resolve: async () => true });
  try {
    const seen = [];
    for (const event of ['request', 'requestfailed', 'requestfinished']) g.context.on(event, r => seen.push([event, r.url()]));
    await new Promise(resolve => setTimeout(resolve, 600));
    assert.deepEqual(seen, []);
  } finally { await g.close(); }
});

test('real chromium: a page that needs a PDF viewer finds one in the complete browser and not in the shell', { skip: !hasBrowser() }, async () => {
  const g = await launchGuarded({ chromium: require('playwright').chromium, resolve: async () => true });
  try {
    await page(g, '<object data="/a.pdf" type="application/pdf" width="300" height="300"><p>no viewer</p></object>');
    await new Promise(resolve => setTimeout(resolve, 500));
    assert.equal(await g.page.locator('p').isVisible(), browserChannel() === undefined);
  } finally { await g.close(); }
});

test('real complete chromium: mailto: ends at our address after real input, in a new browser after a crash too, and system windows are off', { skip: !complete() }, async () => {
  const { chromium } = require('playwright');
  for (const crash of [true, false]) {
    const g = await launchGuarded({ chromium, resolve: async () => true });
    try {
      const caught = [];
      g.page.on('request', r => { if (r.url().startsWith('https://handler.beamos.invalid/')) caught.push(new URL(r.url()).searchParams.get('u')); });
      await page(g, '<button onclick="location.href = \'mailto:a@example.com\'">Mail</button><iframe></iframe>');
      await g.page.click('button');
      await g.page.evaluate(() => { document.querySelector('iframe').src = 'mailto:b@example.com'; });
      await until(() => caught.length, n => n === 2);
      assert.deepEqual(caught.sort(), ['mailto:a@example.com', 'mailto:b@example.com']);
      assert.equal(g.page.url(), 'https://page.example/');
      assert.deepEqual(await g.page.evaluate(() => ['share' in navigator, 'bluetooth' in navigator, 'EyeDropper' in window, 'getDisplayMedia' in MediaDevices.prototype, navigator.webdriver]), [false, false, false, false, true]);
      if (!crash) continue;
      const gone = new Promise(resolve => g.browser.once('disconnected', resolve));
      (await g.browser.newBrowserCDPSession()).send('Browser.crash').catch(() => {});
      await gone;
    } finally { await g.close(); }
  }
});

// Real-Chromium probe results hold Playwright frames; assertions must only ever see these extracted strings and numbers,
// because a failing assert formats both values and a Playwright object graph is enormous.
async function probedUrls(page, opts) {
  return [...new Set((await probeFrames(page, opts)).found.map(c => c.url))];
}

async function rankedUrls(page) {
  const out = await probeFrames(page);
  return rank(new Map(out.found.map((c, i) => [c.url, { order: i, frames: new Set(), ad: c.ad }])), out);
}

async function until(fn, ok) {
  let v;
  for (let i = 0; i < 50; i++) { v = await fn(); if (ok(v)) break; await new Promise(r => setTimeout(r, 50)); }
  return v;
}

test('real chromium probe reads an embedded video and starts a click-to-play video', { skip: !hasBrowser() }, async () => {
  const { chromium } = require('playwright');
  // Every network request is refused, so the fixture stays offline; only the DOM is read.
  const g = await launchGuarded({ chromium, resolve: async () => false });
  try {
    const embedded = '<video preload="none"><source src="https://cdn.example/embed/index.m3u8" type="application/vnd.apple.mpegurl"></video>';
    await g.page.setContent(`<iframe srcdoc='${embedded}'></iframe>`);
    assert.deepEqual(await until(() => probedUrls(g.page), v => v.length > 0), ['https://cdn.example/embed/index.m3u8']);

    await g.page.setContent('<video id="v"></video><script>v.addEventListener("play", () => { v.src = "https://cdn.example/after-play/index.m3u8"; }, { once: true });</script>');
    assert.deepEqual(await probedUrls(g.page), []);
    assert.deepEqual(await until(() => probedUrls(g.page), v => v.length > 0), ['https://cdn.example/after-play/index.m3u8']);

    await g.page.setContent('<video src="http://cdn.example/a.m3u8"></video><video src="https://cdn.example/clip.mp4"></video>');
    assert.deepEqual(await probedUrls(g.page), []);
  } finally {
    await g.close();
  }
});

test('real chromium probe plays each visible video once, skips hidden ones and survives a hostile page', { skip: !hasBrowser() }, async () => {
  const { chromium } = require('playwright');
  const g = await launchGuarded({ chromium, resolve: async () => false });
  try {
    await g.page.setContent('<video style="width:40px;height:30px" src="https://cdn.example/small.m3u8"></video><video style="width:640px;height:360px" src="https://cdn.example/big.m3u8"></video><video style="display:none" src="https://cdn.example/hidden.m3u8"></video>');
    assert.deepEqual((await rankedUrls(g.page))[0], 'https://cdn.example/big.m3u8');

    await g.page.setContent('<video style="display:none"></video>'.repeat(PROBE_LIMITS.videos + 2) + '<video src="https://cdn.example/visible.m3u8"></video>');
    assert.deepEqual(await probedUrls(g.page), ['https://cdn.example/visible.m3u8']);

    // No src: a failed load would make play() reject without a play event.
    await g.page.setContent(`<video id="small" style="width:40px;height:30px"></video><video id="big"></video><video id="hidden" style="display:none"></video>
      <script>window.plays = {}; for (const v of document.querySelectorAll('video')) v.addEventListener('play', () => { plays[v.id] = (plays[v.id] || 0) + 1; v.pause(); });</script>`);
    for (let i = 0; i < 4; i++) { await probeFrames(g.page); await new Promise(r => setTimeout(r, 50)); }
    assert.equal(await g.page.evaluate(() => JSON.stringify(Object.entries(window.plays).sort())), JSON.stringify([['big', 1], ['small', 1]]));

    await g.page.setContent('<video src="https://cdn.example/x.m3u8"></video><script>document.querySelectorAll = () => { throw new Error("no"); };</script>');
    assert.deepEqual(await probedUrls(g.page), []);
  } finally {
    await g.close();
  }
});

test('real chromium ranks the main player above a big video in a tiny iframe, a hidden iframe and an ad slot', { skip: !hasBrowser() }, async () => {
  const { chromium } = require('playwright');
  const g = await launchGuarded({ chromium, resolve: async () => false });
  try {
    const inner = name => `<video style='width:1200px;height:700px' src='https://cdn.example/${name}.m3u8'></video>`;
    await g.page.setContent(`
      <iframe style="width:100px;height:80px" srcdoc="${inner('tiny-frame')}"></iframe>
      <iframe style="width:900px;height:500px;visibility:hidden" srcdoc="${inner('hidden-frame')}"></iframe>
      <div class="ad-slot"><video style="width:800px;height:450px" src="https://cdn.example/promo.m3u8"></video></div>
      <video style="width:640px;height:360px" src="https://cdn.example/main.m3u8"></video>`);
    const ranked = await until(() => rankedUrls(g.page), v => v.length === 4);
    assert.deepEqual(ranked, ['https://cdn.example/main.m3u8', 'https://cdn.example/tiny-frame.m3u8', 'https://cdn.example/hidden-frame.m3u8', 'https://cdn.example/promo.m3u8']);
  } finally {
    await g.close();
  }
});

test('real chromium reads lazy and masked playlist attributes relative to the base URL and drops invalid values', { skip: !hasBrowser() }, async () => {
  const { chromium } = require('playwright');
  const g = await launchGuarded({ chromium, resolve: async () => false });
  try {
    const long = 'a'.repeat(PROBE_LIMITS.urlLength) + '.m3u8';
    await g.page.setContent(`<base href="https://cdn.example/base/">
      <video data-src="lazy/index.m3u8"></video>
      <video src="https://cdn.example/poster.mp4" data-hls="https://cdn.example/live/hls.m3u8"></video>
      <video><source data-src="../source-lazy.m3u8?t=1" type="application/x-mpegURL"></video>
      <video data-src="http://cdn.example/plain.m3u8" data-hls="https://[bad"></video>
      <video data-src="https://10.0.0.1/private.m3u8" data-hls="${long}"></video>
      <video data-src="javascript:alert(1)" data-hls="   "></video>
      <video><source data-src="https://cdn.example/lazy-not-playlist" type="application/x-mpegURL"></video>`);
    assert.deepEqual((await probedUrls(g.page)).sort(), ['https://cdn.example/base/lazy/index.m3u8', 'https://cdn.example/live/hls.m3u8', 'https://cdn.example/source-lazy.m3u8?t=1']);
  } finally {
    await g.close();
  }
});

test('real chromium reads videos inside nested open shadow roots, not closed ones, within the shadow caps', { skip: !hasBrowser() }, async () => {
  const { chromium } = require('playwright');
  const g = await launchGuarded({ chromium, resolve: async () => false });
  try {
    // Hosts are looked up with getElementById: a bare id like `closed` would resolve to window.closed instead. Each fixture writes its own
    // marker after every attach, so a script that threw part-way cannot pass, even if the window keeps an earlier fixture's marker.
    await g.page.setContent(`<base href="https://cdn.example/"><div id="outer"></div><div id="closed-host"></div><script>
      const inner = document.getElementById('outer').attachShadow({ mode: 'open' });
      inner.innerHTML = '<div id="host"></div>';
      inner.getElementById('host').attachShadow({ mode: 'open' }).innerHTML = '<video data-hls="shadow/deep.m3u8"></video>';
      document.getElementById('closed-host').attachShadow({ mode: 'closed' }).innerHTML = '<video src="https://cdn.example/closed.m3u8"></video>';
      window.fixtureReady = 'nested';
      </script>`);
    assert.equal(await g.page.evaluate(() => window.fixtureReady), 'nested');
    assert.deepEqual(await probedUrls(g.page), ['https://cdn.example/shadow/deep.m3u8']);

    // A shadow host's ad classes carry into its shadow tree, so that video ranks after a smaller plain one.
    await g.page.setContent(`<div id="plain"></div><div id="promo" class="ad-slot"></div><script>
      document.getElementById('plain').attachShadow({ mode: 'open' }).innerHTML = '<video style="width:200px;height:100px" src="https://cdn.example/main.m3u8"></video>';
      document.getElementById('promo').attachShadow({ mode: 'open' }).innerHTML = '<video style="width:800px;height:450px" src="https://cdn.example/promo.m3u8"></video>';
      window.fixtureReady = 'ads';
      </script>`);
    assert.equal(await g.page.evaluate(() => window.fixtureReady), 'ads');
    assert.deepEqual(await rankedUrls(g.page), ['https://cdn.example/main.m3u8', 'https://cdn.example/promo.m3u8']);

    // Many shadow hosts, later ones larger: only the first PROBE_LIMITS.shadowRoots roots are read, and at most PROBE_LIMITS.videos kept.
    const hosts = PROBE_LIMITS.shadowRoots * 3;
    await g.page.setContent(`<div id="wrap"></div><script>
      for (let i = 0; i < ${hosts}; i++) {
        const h = document.createElement('div');
        document.getElementById('wrap').appendChild(h);
        h.attachShadow({ mode: 'open' }).innerHTML = '<video style="width:' + (10 + i) + 'px;height:10px" src="https://cdn.example/cap' + i + '.m3u8"></video>';
      }
      window.fixtureReady = 'caps';
      </script>`);
    assert.equal(await g.page.evaluate(() => window.fixtureReady), 'caps');
    const capped = (await probedUrls(g.page)).map(u => Number(u.match(/cap(\d+)\.m3u8$/)[1]));
    assert.equal(capped.length, PROBE_LIMITS.videos);
    assert.ok(Math.max(...capped) < PROBE_LIMITS.shadowRoots);
    assert.equal(Math.max(...capped), PROBE_LIMITS.shadowRoots - 1);
    // One root holding more videos than the shadow video cap: only the first PROBE_LIMITS.shadowScan are read.
    await g.page.setContent(`<div id="many"></div><script>
      document.getElementById('many').attachShadow({ mode: 'open' }).innerHTML =
        Array.from({ length: ${PROBE_LIMITS.shadowScan + 16} }, (_, i) => '<video style="width:' + (10 + i) + 'px;height:10px" src="https://cdn.example/many' + i + '.m3u8"></video>').join('');
      window.fixtureReady = 'many';
      </script>`);
    assert.equal(await g.page.evaluate(() => window.fixtureReady), 'many');
    const many = (await probedUrls(g.page)).map(u => Number(u.match(/many(\d+)\.m3u8$/)[1]));
    assert.equal(many.length, PROBE_LIMITS.videos);
    assert.equal(Math.max(...many), PROBE_LIMITS.shadowScan - 1);

    // A throwing shadowRoot getter costs only the shadow scan; the light video is still found.
    await g.page.setContent(`<video src="https://cdn.example/light.m3u8"></video><div id="evil"></div><script>
      Object.defineProperty(document.getElementById('evil'), 'shadowRoot', { get() { throw new Error('no'); } });
      window.fixtureReady = 'evil';
      </script>`);
    assert.equal(await g.page.evaluate(() => window.fixtureReady), 'evil');
    assert.deepEqual(await probedUrls(g.page), ['https://cdn.example/light.m3u8']);

    // Shadow videos are only read, never started (checked on the many-hosts fixture, reloaded).
    await g.page.setContent(`<div id="wrap"></div><script>
      for (let i = 0; i < 4; i++) document.getElementById('wrap').appendChild(document.createElement('div')).attachShadow({ mode: 'open' }).innerHTML = '<video src="https://cdn.example/s' + i + '.m3u8"></video>';
      window.fixtureReady = 'read-only';
      </script>`);
    assert.equal(await g.page.evaluate(() => window.fixtureReady), 'read-only');
    await probeFrames(g.page);
    assert.equal(await g.page.evaluate(() => [...document.getElementById('wrap').children].some(h => !h.shadowRoot.querySelector('video').paused)), false);
  } finally {
    await g.close();
  }
});

test('real chromium presses only an uncovered, enabled, unambiguous player Play button, once, within the budget', { skip: !hasBrowser() }, async () => {
  const { chromium } = require('playwright');
  const g = await launchGuarded({ chromium, resolve: async () => false });
  try {
    const player = (id, { cls = 'video-js', videos = 1, attrs = '', label = 'Play', cover = false } = {}) => `
      <div class="${cls}" id="${id}" style="position:relative;width:280px;height:160px">
        ${'<video style="width:280px;height:160px"></video>'.repeat(videos)}
        <button class="vjs-big-play-button" id="${id}-btn" ${attrs} style="position:absolute;left:100px;top:50px;width:80px;height:60px">${label}</button>
        ${cover ? '<div style="position:absolute;inset:0;z-index:9"></div>' : ''}
      </div>`;
    await g.page.setContent(`<div style="display:flex;flex-wrap:wrap">
      ${player('good')}${player('covered', { cover: true })}${player('disabled', { attrs: 'disabled' })}${player('consent', { label: 'Accept cookies' })}
      ${player('ad', { cls: 'video-js ad-container' })}${player('two', { videos: 2 })}${player('aria', { attrs: 'aria-disabled="true"' })}</div>
      <button id="generic" class="play">Play</button><a href="#gate" class="vjs-big-play-button" id="link">Play</a>
      <script>window.clicks = []; document.addEventListener('click', e => clicks.push(e.target.id), true);</script>`);
    const waiting = new WeakSet();
    let pressed = 0;
    for (let i = 0; i < 4; i++) pressed += (await probeFrames(g.page, { clicks: 3, waiting })).clicked;
    assert.equal(pressed, 1);
    assert.deepEqual(await g.page.evaluate(() => window.clicks.join(',')), 'good-btn');

    // No budget, no press, however long it polls.
    await g.page.setContent(`${player('good')}<script>window.clicks = []; document.addEventListener('click', e => clicks.push(e.target.id), true);</script>`);
    const none = new WeakSet();
    for (let i = 0; i < 3; i++) await probeFrames(g.page, { clicks: 0, waiting: none });
    assert.deepEqual(await g.page.evaluate(() => window.clicks.join(',')), '');
  } finally {
    await g.close();
  }
});

test('real chromium launches with the minimal environment and without the token', { skip: !hasBrowser() }, async () => {
  const secret = `synthetic-${crypto.randomBytes(16).toString('hex')}`;
  const saved = process.env.BEAMOS_TOKEN;
  process.env.BEAMOS_TOKEN = secret;
  const { chromium } = require('playwright');
  let g;
  try {
    g = await launchGuarded({ chromium, resolve: async () => true });
    await g.page.setContent('<p id="ok">ok</p>');
    assert.equal(await g.page.textContent('#ok'), 'ok');
    // Linux exposes child environments in /proc; macOS does not, so there the launch itself is the check.
    if (process.platform === 'linux') {
      // bundled headless mode runs the headless-shell build, so match the shared Playwright browsers directory; the Chrome image runs /opt/google/chrome
      const dir = browserChannel() === 'chrome' ? CHROME_DIR : path.dirname(path.dirname(path.dirname(chromium.executablePath())));
      const envs = fs.readdirSync('/proc').filter(pid => /^\d+$/.test(pid)).flatMap(pid => {
        try { return fs.readFileSync(`/proc/${pid}/cmdline`, 'utf8').includes(dir) ? [fs.readFileSync(`/proc/${pid}/environ`, 'utf8')] : []; } catch { return []; }
      });
      assert.ok(envs.length > 0);
      for (const env of envs) assert.equal(env.includes(secret), false);
    }
  } finally {
    await g?.close();
    if (saved === undefined) delete process.env.BEAMOS_TOKEN; else process.env.BEAMOS_TOKEN = saved;
  }
});

// In the Chrome image (BEAMOS_BROWSER_CHANNEL=chrome) the real-browser tests run Google Chrome, not the bundled build.
// An invalid channel throws here, outside the try, so the file fails loudly instead of skipping every real-browser test.
function hasBrowser() {
  if (browserChannel() === 'chrome') return fs.existsSync(`${CHROME_DIR}/chrome`);
  try {
    return fs.existsSync(require('playwright').chromium.executablePath());
  } catch {
    return false;
  }
}

test('countReply counts playlist and media replies by status, by path, content type or the media callback', () => {
  const diag = { playlists: {}, media: {} };
  countReply(diag, fakeResponse('https://cdn.example/a/index.m3u8'), () => false);
  countReply(diag, fakeResponse('https://cdn.example/live', { status: 404, headers: { 'content-type': 'application/vnd.apple.mpegurl' } }), () => false);
  countReply(diag, fakeResponse('https://cdn.example/seg.ts', { status: 403 }), () => false);
  countReply(diag, fakeResponse('https://cdn.example/key', { headers: { 'content-type': 'video/mp2t' } }), () => false);
  countReply(diag, fakeResponse('https://cdn.example/opaque'), () => true);
  countReply(diag, fakeResponse('https://cdn.example/page'), () => false);
  assert.deepEqual(diag, { playlists: { 200: 1, 404: 1 }, media: { 403: 1, 200: 2 } });
});

test('watchVideo records the video state and nulls values that are not usable', async () => {
  const diag = {};
  let stop = false;
  const frame = { evaluate: async () => ({ paused: 1, readyState: 9, currentTime: NaN }) };
  watchVideo(frame, diag, () => stop);
  await new Promise(resolve => setImmediate(resolve));
  for (let i = 0; i < 50 && !diag.video; i++) await new Promise(resolve => setTimeout(resolve, 10));
  stop = true;
  assert.deepEqual(diag.video, { paused: false, readyState: null, currentTime: null });
});

test('Firefox by name: starts when it is there, is waited for only when somebody can download it, and gives up', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const folder = path.join(dir, 'firefox-1234'), wanted = path.join(dir, 'wanted-firefox');
  const firefox = { executablePath: () => path.join(folder, 'firefox', 'firefox') };
  await assert.rejects(waitForFirefox(firefox, { wanted: '' }), { code: 'browser_unavailable' });
  await assert.rejects(waitForFirefox(firefox, { wanted: path.join(dir, 'missing', 'file') }), { code: 'browser_unavailable' });
  const calls = [];
  const diag = { wait: what => { calls.push(what); return () => calls.push('over'); } };
  await assert.rejects(waitForFirefox(firefox, { diag, wanted, limitMs: 20, everyMs: 5 }), { code: 'browser_missing' });
  assert.equal(fs.existsSync(wanted), true);
  const stop = new AbortController();
  const stopped = waitForFirefox(firefox, { diag, wanted, everyMs: 5, signal: stop.signal });
  stop.abort();
  await assert.rejects(stopped, { code: 'source_error' });
  fs.mkdirSync(folder); // unpacked only in part
  let there = false;
  const waiting = waitForFirefox(firefox, { diag, wanted, everyMs: 5 }).then(() => { there = true; });
  await new Promise(resolve => setTimeout(resolve, 50));
  assert.equal(there, false);
  fs.writeFileSync(path.join(folder, 'INSTALLATION_COMPLETE'), '');
  await waiting;
  assert.deepEqual(calls, ['browser', 'over', 'browser', 'over', 'browser', 'over']);
  await waitForFirefox(firefox, { diag, wanted: '' });
  assert.equal(calls.length, 6, 'no wait when it is there');

  const { chromium } = fakeChromium();
  await launchGuarded({ browser: 'firefox', firefox: { ...firefox, launch: chromium.launch }, resolve: fakeResolve });
  fs.rmSync(folder, { recursive: true });
  fs.rmSync(wanted);
  process.env.BEAMOS_BROWSER_WANTED = wanted;
  t.after(() => { delete process.env.BEAMOS_BROWSER_WANTED; });
  const leaving = new AbortController();
  const started = launchGuarded({ browser: 'firefox', firefox, diag, signal: leaving.signal, resolve: fakeResolve });
  leaving.abort();
  await assert.rejects(started, { code: 'source_error' });
  assert.equal(fs.existsSync(wanted), true);
  assert.equal(calls.length, 8);
  await assert.rejects(launchGuarded({ browser: 'other', chromium, resolve: fakeResolve }), { code: 'browser_unavailable' });
});

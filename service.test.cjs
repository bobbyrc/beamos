const test = require('node:test');
const assert = require('node:assert/strict');
const { createService, readConfig, STATES } = require('./service.cjs');
const relayTvPlayer = require('./relay-tvplayer.cjs');
const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { createCore, loadInstalled } = require('./relay-plugins.cjs');

const TOKEN = 'x'.repeat(40);
const OK = 'https://ok.example/watch/1';

const noId = ({ streamId, earlyPlaylistUrl, ...rest }) => rest;

function ts(n) {
  const b = Buffer.alloc(188 * 2, n);
  b[0] = 0x47;
  b[188] = 0x47;
  return b;
}
const seg = n => ({ bytes: ts(n), duration: 4.096, discontinuity: false });

function fakeSources() {
  const opened = [];
  const openSource = ({ source, onSegment, onError, signal }) => {
    const rec = { source, onSegment, onError, signal, closed: false, close() { this.closed = true; } };
    opened.push(rec);
    return Promise.resolve(rec);
  };
  return { opened, openSource };
}

const parseSource = u => {
  if (!u.startsWith('https://ok.example/')) throw Object.assign(new Error('x'), { code: 'unsupported_url' });
  return { kind: 'public', url: u };
};

async function setup(overrides = {}) {
  const ctx = { t: 1000 };
  const src = fakeSources();
  const logLines = [];
  const service = createService({
    host: '127.0.0.1', port: 0, tickMs: 0, token: TOKEN, baseUrl: 'http://192.168.1.20:18763',
    memory: 2048 * 1024 * 1024, parseSource, openSource: src.openSource, log: (event, fields) => logLines.push({ event, ...fields }),
    now: () => ctx.t, ...overrides,
  });
  await service.listen();
  const base = `http://127.0.0.1:${service.server.address().port}`;
  async function api(method, path, { auth = true, headers = {}, json, body } = {}) {
    const h = { ...headers };
    if (auth && !h.authorization) h.authorization = `Bearer ${TOKEN}`;
    let payload = body;
    if (json !== undefined) {
      h['content-type'] = 'application/json';
      payload = JSON.stringify(json);
    }
    const res = await fetch(base + path, { method, headers: h, body: payload });
    const buffer = Buffer.from(await res.arrayBuffer());
    const text = buffer.toString('utf8');
    const isJson = (res.headers.get('content-type') || '').includes('json');
    return { status: res.status, headers: res.headers, buffer, text, body: isJson ? JSON.parse(text) : null };
  }
  return { service, src, logLines, ctx, api, base, advance: ms => { ctx.t += ms; } };
}

async function withService(fn, overrides) {
  const h = await setup(overrides);
  try {
    await fn(h);
  } finally {
    await h.service.close();
  }
}

async function post(h, url = OK) {
  return h.api('POST', '/streams', { json: { url } });
}

// Starts a stream and feeds three fresh segments so it reaches ready.
async function startAndReady(h) {
  const r = await post(h);
  assert.equal(r.status, 202);
  const s = h.src.opened.at(-1);
  for (let i = 1; i <= 3; i++) {
    h.advance(1000);
    s.onSegment(seg(i));
  }
  const cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'ready');
  return { s, playlistPath: new URL(cur.body.playlistUrl).pathname };
}

test('requires bearer auth and exposes only the idle status', () => withService(async h => {
  let r = await h.api('GET', '/streams/current', { auth: false });
  assert.equal(r.status, 401);
  assert.equal(r.headers.get('www-authenticate'), 'Bearer');
  r = await h.api('GET', '/streams/current', { headers: { authorization: `Bearer ${'y'.repeat(40)}` } });
  assert.equal(r.status, 401);
  r = await h.api('GET', '/streams/current');
  assert.equal(r.status, 200);
  assert.deepEqual(r.body, { state: 'idle', error: null });
  assert.equal(r.headers.get('access-control-allow-origin'), null);
  r = await h.api('GET', '/nope');
  assert.equal(r.status, 404);
  r = await h.api('GET', '/nope', { auth: false });
  assert.equal(r.status, 401);
  r = await h.api('POST', '/streams/current');
  assert.equal(r.status, 405);
  assert.equal(r.headers.get('allow'), 'GET, DELETE');
  assert.deepEqual(STATES, ['idle', 'starting', 'ready', 'recovering', 'failed']);
}));

test('POST validates content type, size, JSON, url type and URL support', () => withService(async h => {
  let r = await h.api('POST', '/streams', { headers: { 'content-type': 'text/plain' }, body: '{}' });
  assert.equal(r.status, 415);
  r = await post(h, OK + 'a'.repeat(4200));
  assert.equal(r.status, 413);
  assert.deepEqual(r.body, { error: 'payload_too_large' });
  r = await h.api('POST', '/streams', { headers: { 'content-type': 'application/json' }, body: '{bad' });
  assert.equal(r.status, 400);
  assert.deepEqual(r.body, { error: 'invalid_request' });
  r = await h.api('POST', '/streams', { json: { url: 5 } });
  assert.deepEqual(r.body, { error: 'invalid_request' });
  r = await post(h, 'https://evil.example/x');
  assert.equal(r.status, 400);
  assert.deepEqual(r.body, { error: 'unsupported_url' });
  r = await h.api('GET', '/streams/current');
  assert.deepEqual(r.body, { state: 'idle', error: null });
}));

test('a valid POST starts once and a second POST gets 409 while starting', () => withService(async h => {
  const r1 = await post(h);
  assert.equal(r1.status, 202);
  assert.deepEqual(noId(r1.body), { state: 'starting', error: null });
  const r2 = await post(h);
  assert.equal(r2.status, 409);
  assert.deepEqual(noId(r2.body), { state: 'starting', error: null });
  assert.equal(h.src.opened.length, 1);
}));

test('a loaded page with no segments is not ready and times out at startup', () => withService(async h => {
  await post(h);
  assert.equal(h.src.opened.length, 1);
  let cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'starting', error: null });
  h.advance(75001);
  h.service.tick();
  cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'failed', error: 'startup_timeout' });
  assert.equal(h.src.opened[0].closed, true);
  const r = await post(h);
  assert.equal(r.status, 202);
}));

test('ready needs fresh consecutive segments', () => withService(async h => {
  await post(h);
  const s = h.src.opened[0];
  s.onSegment(seg(1));
  s.onSegment(seg(2));
  let cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'starting', error: null });
  h.advance(25000);
  s.onSegment(seg(3));
  cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'starting', error: null });
  h.advance(1000);
  s.onSegment(seg(4));
  h.advance(1000);
  s.onSegment(seg(5));
  cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'ready');
  assert.match(cur.body.playlistUrl, /^http:\/\/192\.168\.1\.20:18763\/[0-9a-f]{64}\/live\.m3u8$/);
}));

test('HLS playlist and segments are served without auth', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const pl = await h.api('GET', playlistPath, { auth: false });
  assert.equal(pl.status, 200);
  assert.equal(pl.headers.get('content-type'), 'application/vnd.apple.mpegurl');
  assert.equal(pl.headers.get('access-control-allow-origin'), '*');
  assert.match(pl.text, /#EXTM3U/);
  for (const n of [1, 2, 3]) assert.match(pl.text, new RegExp(`${n}\\.ts`));
  const seg2 = await h.api('GET', playlistPath.replace('live.m3u8', '2.ts'), { auth: false });
  assert.equal(seg2.status, 200);
  assert.equal(seg2.headers.get('content-type'), 'video/mp2t');
  assert.equal(seg2.headers.get('access-control-allow-origin'), '*');
  assert.ok(seg2.buffer.equals(ts(2)));
  const wrong = await h.api('GET', `/${'0'.repeat(64)}/live.m3u8`, { auth: false });
  assert.equal(wrong.status, 404);
  const missing = await h.api('GET', playlistPath.replace('live.m3u8', '99.ts'), { auth: false });
  assert.equal(missing.status, 404);
  const api = await h.api('GET', '/streams/current');
  assert.equal(api.body.state, 'ready');
  assert.equal(api.headers.get('access-control-allow-origin'), null);
}));

test('stale stream recovers on a new handle and ignores the old one', () => withService(async h => {
  const { s: first, playlistPath } = await startAndReady(h);
  h.advance(20001);
  h.service.tick();
  let cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'recovering', error: null });
  assert.equal(first.closed, true);
  assert.equal(h.src.opened.length, 2);
  for (let i = 1; i <= 3; i++) {
    h.advance(1000);
    first.onSegment(seg(i));
  }
  cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'recovering', error: null });
  const second = h.src.opened[1];
  for (let i = 4; i <= 6; i++) {
    h.advance(1000);
    second.onSegment(seg(i));
  }
  cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'ready');
  const pl = await h.api('GET', playlistPath, { auth: false });
  assert.match(pl.text, /#EXT-X-DISCONTINUITY\n#EXTINF:4\.096,\n4\.ts/);
}));

test('recovery that never produces fresh segments fails as stream_stale', () => withService(async h => {
  await startAndReady(h);
  h.advance(20001);
  h.service.tick();
  h.advance(45001);
  h.service.tick();
  const cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'failed', error: 'stream_stale' });
}));

test('a stream that recovers successfully four times stays alive', () => withService(async h => {
  await startAndReady(h);
  for (let episode = 0; episode < 4; episode++) {
    h.advance(20001);
    h.service.tick();
    assert.equal((await h.api('GET', '/streams/current')).body.state, 'recovering');
    const latest = h.src.opened.at(-1);
    for (let i = 1; i <= 3; i++) {
      h.advance(1000);
      latest.onSegment(seg(10 * episode + i));
    }
  }
  const cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'ready');
  assert.equal(h.src.opened.at(-1).closed, false);
}));

test('onError while ready starts a recovery', () => withService(async h => {
  await startAndReady(h);
  h.src.opened.at(-1).onError('source_error');
  const cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'recovering', error: null });
  assert.equal(h.src.opened.length, 2);
}));

test('onError while starting fails with the known code', () => withService(async h => {
  await post(h);
  h.src.opened[0].onError('encrypted_media');
  let cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'failed', error: 'encrypted_media' });
  await post(h);
  h.src.opened.at(-1).onError('weird');
  cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'failed', error: 'source_error' });
}));

test('openSource rejecting fails with its code', () => withService(async h => {
  await post(h);
  const cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'failed', error: 'browser_unavailable' });
}, {
  openSource: () => Promise.reject(Object.assign(new Error('x'), { code: 'browser_unavailable' })),
}));

test('ready stream with no playlist requests goes idle after idleMs', () => withService(async h => {
  const { s } = await startAndReady(h);
  for (let i = 0; i < 181; i++) {
    h.advance(1000);
    s.onSegment(seg(i));
  }
  h.service.tick();
  const cur = await h.api('GET', '/streams/current');
  assert.deepEqual(cur.body, { state: 'idle', error: null });
  assert.equal(s.closed, true);
}));

test('HEAD of the player page is no viewer and is not logged: the stream still goes idle after idleMs', () => withService(async h => {
  const { s, playlistPath } = await startAndReady(h);
  const head = async () => (await h.api('HEAD', pagePath(playlistPath), { auth: false })).status;
  for (let i = 1; i <= 180; i++) {
    h.advance(1000);
    s.onSegment(seg(i));
    if (i % 15 === 0) assert.equal(await head(), 200);
  }
  h.service.tick();
  assert.equal(await head(), 200);
  h.advance(1000);
  h.service.tick();
  assert.equal(await head(), 404);
  assert.equal(s.closed, true);
  assert.deepEqual(h.logLines.filter(line => line.event === 'hls_request'), []);
}, { hlsLog: true }));

test('a playlist request in between keeps a ready stream alive', () => withService(async h => {
  const { s, playlistPath } = await startAndReady(h);
  for (let i = 0; i < 100; i++) {
    h.advance(1000);
    s.onSegment(seg(i));
  }
  await h.api('GET', playlistPath, { auth: false });
  for (let i = 0; i < 100; i++) {
    h.advance(1000);
    s.onSegment(seg(i));
  }
  h.service.tick();
  const cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'ready');
}));

test('DELETE stops a ready stream, is idempotent, and clears a failed one', () => withService(async h => {
  const { s, playlistPath } = await startAndReady(h);
  let d = await h.api('DELETE', '/streams/current');
  assert.deepEqual(d.body, { state: 'idle', error: null });
  assert.equal(s.closed, true);
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 404);
  d = await h.api('DELETE', '/streams/current');
  assert.deepEqual(d.body, { state: 'idle', error: null });
  await post(h);
  h.src.opened.at(-1).onError('encrypted_media');
  let cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'failed');
  d = await h.api('DELETE', '/streams/current');
  assert.deepEqual(d.body, { state: 'idle', error: null });
}));

test('DELETE while the source is still opening closes the late handle', () => {
  let resolveOpen;
  const handle = { closed: false, close() { this.closed = true; } };
  return withService(async h => {
    const r = await post(h);
    assert.equal(r.status, 202);
    const d = await h.api('DELETE', '/streams/current');
    assert.deepEqual(d.body, { state: 'idle', error: null });
    resolveOpen(handle);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(handle.closed, true);
  }, { openSource: () => new Promise(resolve => { resolveOpen = () => resolve(handle); }) });
});

test('max lifetime stops the stream', () => withService(async h => {
  await post(h);
  h.advance(3 * 3600 * 1000 + 1);
  h.service.tick();
  const cur = await h.api('GET', '/streams/current');
  assert.deepEqual(cur.body, { state: 'idle', error: null });
  assert.equal(h.src.opened[0].closed, true);
}));

test('logs never contain the bearer token, source URL or playlist token', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  await h.api('GET', playlistPath, { auth: false });
  await h.api('GET', playlistPath.replace('live.m3u8', '1.ts'), { auth: false });
  await h.api('DELETE', '/streams/current');
  const logged = JSON.stringify(h.logLines);
  assert.ok(h.logLines.some(line => line.event === 'state' && line.state === 'ready'));
  assert.ok(!logged.includes(TOKEN));
  assert.ok(!logged.includes('ok.example'));
  assert.ok(!logged.includes(playlistPath.split('/')[1]));
}));

test('readConfig accepts a valid environment and only enables public HTTPS for "1"', () => {
  const good = { BEAMOS_HOST: '192.168.1.20', BEAMOS_BASE_URL: 'http://192.168.1.20:18763', BEAMOS_TOKEN: TOKEN };
  assert.deepEqual(readConfig(good), { host: '192.168.1.20', baseUrl: 'http://192.168.1.20:18763', token: TOKEN, publicHttps: false });
  assert.equal(readConfig({ ...good, BEAMOS_PUBLIC_HTTPS: 'true' }).publicHttps, false);
  assert.equal(readConfig({ ...good, BEAMOS_PUBLIC_HTTPS: '1' }).publicHttps, true);
  assert.equal(readConfig({ ...good, BEAMOS_HOST: '0.0.0.0' }).host, '0.0.0.0');
});

test('readConfig rejects bad settings without echoing the token', () => {
  const good = { BEAMOS_HOST: '192.168.1.20', BEAMOS_BASE_URL: 'http://192.168.1.20:18763', BEAMOS_TOKEN: TOKEN };
  const bad = [
    { BEAMOS_HOST: undefined },
    { BEAMOS_HOST: 'localhost' },
    { BEAMOS_BASE_URL: 'http://192.168.1.20:18763/' },
    { BEAMOS_BASE_URL: 'http://192.168.1.20:18763/path' },
    { BEAMOS_BASE_URL: 'http://0.0.0.0:18763' },
    { BEAMOS_BASE_URL: 'http://user:pw@192.168.1.20:18763' },
    { BEAMOS_TOKEN: 'short' },
  ];
  for (const override of bad) {
    assert.throws(() => readConfig({ ...good, ...override }), error => {
      assert.ok(error instanceof Error);
      assert.ok(!error.message.includes(TOKEN));
      return true;
    });
  }
});

test('backlog alone is never ready; one new segment makes it ready with the backlog in the playlist', () => withService(async h => {
  await post(h);
  const s = h.src.opened[0];
  for (let i = 1; i <= 3; i++) {
    h.advance(1000);
    s.onSegment({ ...seg(i), backlog: true });
  }
  let cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'starting', error: null });
  h.advance(1000);
  s.onSegment(seg(3)); // new, but repeating bytes already stored
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'starting');
  h.advance(1000);
  s.onSegment({ ...seg(4), duration: 6.2 });
  cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'ready');
  const pl = await h.api('GET', h.service.playlistPath(), { auth: false });
  assert.deepEqual(pl.text.match(/\d+\.ts/g), ['1.ts', '2.ts', '3.ts', '4.ts']);
  assert.match(pl.text, /#EXT-X-TARGETDURATION:7\n#EXT-X-MEDIA-SEQUENCE:1\n/);
  assert.doesNotMatch(pl.text, /#EXT-X-DISCONTINUITY\n/);
}));

test('backlog before a break in the media is dropped, so the first playlist has no hole', () => withService(async h => {
  await post(h);
  const s = h.src.opened[0];
  s.onSegment({ ...seg(1), backlog: true });
  s.onSegment({ ...seg(3), backlog: true, discontinuity: true });
  s.onSegment({ ...seg(4), backlog: true });
  s.onSegment(seg(5));
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'ready');
  const get = async p => (await h.api('GET', h.service.playlistPath().replace('live.m3u8', p), { auth: false }));
  const pl = (await get('live.m3u8')).text;
  assert.deepEqual(pl.match(/\d+\.ts/g), ['1.ts', '2.ts', '3.ts']);
  assert.doesNotMatch(pl, /#EXT-X-DISCONTINUITY\n/);
  assert.deepEqual((await get('1.ts')).buffer, ts(3));
}));

test('a break between the backlog and the first new segment waits for 3 new ones', () => withService(async h => {
  await post(h);
  const s = h.src.opened[0];
  for (const i of [1, 2, 3]) s.onSegment({ ...seg(i), backlog: true });
  for (const i of [5, 6]) s.onSegment({ ...seg(i), discontinuity: i === 5 });
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'starting');
  s.onSegment(seg(7));
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'ready');
}));

test('with fewer than 2 backlog segments, ready waits for more new ones', async () => {
  for (const [backlog, fresh] of [[0, 3], [1, 2], [2, 1]]) await withService(async h => {
    await post(h);
    const s = h.src.opened[0];
    for (let i = 1; i <= backlog; i++) s.onSegment({ ...seg(i), backlog: true });
    for (let i = 1; i <= fresh; i++) {
      assert.equal((await h.api('GET', '/streams/current')).body.state, 'starting', `${backlog} backlog, ${i - 1} new`);
      h.advance(1000);
      s.onSegment(seg(backlog + i));
    }
    assert.equal((await h.api('GET', '/streams/current')).body.state, 'ready');
  });
});

test('recovery keeps only backlog newer than the media already served, and counts only that', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const names = async () => (await h.api('GET', playlistPath, { auth: false })).text.match(/\d+\.ts/g);
  const body = async n => (await h.api('GET', playlistPath.replace('live.m3u8', `${n}.ts`), { auth: false })).buffer;
  h.advance(20001);
  h.service.tick();
  const second = h.src.opened.at(-1);
  // 90 and 91 were never served but come before 2 and 3, which were; 4 is the only new backlog.
  for (const i of [90, 91, 2, 3, 4, 4]) second.onSegment({ ...seg(i), backlog: true });
  assert.deepEqual(await names(), ['1.ts', '2.ts', '3.ts']);
  h.advance(1000);
  second.onSegment(seg(5));
  assert.deepEqual(await names(), ['1.ts', '2.ts', '3.ts', '4.ts', '5.ts']);
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'recovering');
  h.advance(1000);
  second.onSegment(seg(6));
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'ready');
  for (const n of [4, 5, 6]) assert.deepEqual(await body(n), ts(n));
  const pl = (await h.api('GET', playlistPath, { auth: false })).text;
  assert.match(pl, /3\.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:4\.096,\n4\.ts/);
  assert.equal(pl.match(/#EXT-X-DISCONTINUITY\n/g).length, 1);
}));

test('recovery is ready at the first new segment when 2 backlog segments are new to the viewer', () => withService(async h => {
  await startAndReady(h);
  h.advance(20001);
  h.service.tick();
  const second = h.src.opened.at(-1);
  for (const i of [3, 4, 5]) second.onSegment({ ...seg(i), backlog: true });
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'recovering');
  second.onSegment(seg(6));
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'ready');
}));

test('backlog held by a recovery that drops again is never served', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  h.src.opened.at(-1).onError('source_error');
  const second = h.src.opened.at(-1);
  for (const i of [4, 5]) second.onSegment({ ...seg(i), backlog: true });
  second.onSegment(seg(6));
  second.onError('source_error');
  const third = h.src.opened.at(-1);
  for (const i of [5, 6, 7]) third.onSegment({ ...seg(i), backlog: true });
  third.onSegment(seg(8));
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'recovering');
  third.onSegment(seg(9));
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'ready');
  const pl = (await h.api('GET', playlistPath, { auth: false })).text;
  assert.match(pl, /6\.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:4\.096,\n7\.ts\n#EXTINF:4\.096,\n8\.ts\n#EXTINF:4\.096,\n9\.ts/);
}));

// Feeds a ready stream and reads back what it lists and serves.
async function windowed(h) {
  await post(h);
  const s = h.src.opened[0];
  const get = name => h.api('GET', h.service.playlistPath().replace('live.m3u8', name), { auth: false });
  return {
    s, get,
    feed: (bytes, duration, over) => { h.advance(1000); s.onSegment({ bytes, duration, discontinuity: false, ...over }); },
    list: async () => { const { text } = await get('live.m3u8'); return { text, seqs: text.match(/\d+(?=\.ts)/g).map(Number) }; },
    status: async n => (await get(`${n}.ts`)).status,
  };
}
const unique = n => { const b = ts(0); b.writeUInt32BE(n, 1); return b; };

test('the service lists 120 seconds and still serves the 6 segments before them, no more', () => withService(async h => {
  const w = await windowed(h);
  for (let i = 1; i <= 50; i++) {
    w.feed(unique(i), 4);
    if (i < 3) continue; // still starting: a request would bring up the screen
    const { seqs } = await w.list();
    assert.deepEqual([seqs[0], seqs.at(-1)], [Math.max(1, i - 29), i]);
    assert.equal(await w.status(Math.max(1, seqs[0] - 6)), 200);
    if (seqs[0] > 7) assert.equal(await w.status(seqs[0] - 7), 404);
  }
}));

test('a long run of mixed lengths never moves the playlist back or drops what the last playlist listed', () => withService(async h => {
  const w = await windowed(h);
  let before = [1];
  for (let i = 1; i <= 150; i++) {
    w.feed(unique(i), [1, 9, 2.5, 6, 0.5, 12][(i * i) % 6]);
    const { seqs } = await w.list();
    assert.ok(seqs[0] >= before[0]);
    assert.equal(await w.status(before[0]), 200, `segment ${before[0]} after ${i}`);
    before = seqs;
  }
}));

test('above 256 MiB the oldest segments are dropped, also from the playlist, with 6 older ones still served', () => withService(async h => {
  const w = await windowed(h);
  const MiB = 1024 * 1024;
  const pool = crypto.randomBytes(12 * MiB + 100); // overlapping views: distinct bytes without the memory
  for (let i = 1; i <= 21; i++) w.feed(pool.subarray(i, i + 12 * MiB), 4);
  assert.equal((await w.list()).seqs.length, 21); // 252 MiB
  for (let i = 22; i <= 30; i++) w.feed(pool.subarray(i, i + 12 * MiB), 4);
  assert.deepEqual((await w.list()).seqs, Array.from({ length: 15 }, (_, i) => 16 + i));
  assert.equal(await w.status(10), 200);
  assert.equal(await w.status(9), 404);
}));

test('segments of 30 MiB: the size still holds, with 2 older ones than the 6 listed', () => withService(async h => {
  const w = await windowed(h);
  const MiB = 1024 * 1024;
  const pool = crypto.randomBytes(30 * MiB + 100);
  for (let i = 1; i <= 15; i++) w.feed(pool.subarray(i, i + 30 * MiB), 4);
  assert.deepEqual((await w.list()).seqs, [10, 11, 12, 13, 14, 15]);
  assert.equal(await w.status(8), 200);
  assert.equal(await w.status(7), 404);
}));

const setBuffer = (h, megabytes) => h.api('PUT', '/buffer', { json: { megabytes } });
const MIB = 1024 * 1024;

test('GET /buffer reports the limits of this memory; PUT sets a size and null is Automatic', () => withService(async h => {
  const automatic = { megabytes: null, inUse: 256, automatic: 256, min: 64, max: 512, automaticSeconds: 120, maxSeconds: 1800, bitsPerSecond: null, unlistedSeconds: null };
  assert.deepEqual((await h.api('GET', '/buffer')).body, automatic);
  let r = await setBuffer(h, 512);
  assert.deepEqual([r.status, r.body], [200, { ...automatic, megabytes: 512, inUse: 512 }]);
  assert.deepEqual((await h.api('GET', '/buffer')).body, r.body);
  assert.equal((await setBuffer(h, 64)).status, 200);
  r = await setBuffer(h, null);
  assert.deepEqual(r.body, automatic);
}));

test('PUT /buffer refuses sizes outside the limits, bad bodies, other methods and no token, and keeps the size', () => withService(async h => {
  await setBuffer(h, 128);
  for (const megabytes of [63, 513, 0, -64, 100.5, '128', true, [128], {}]) {
    const r = await setBuffer(h, megabytes);
    assert.deepEqual([r.status, r.body], [400, { error: 'invalid_request' }], JSON.stringify(megabytes));
  }
  for (const json of [{}, [], null, { size: 128 }, { megabytes: 128, extra: 1 }]) assert.equal((await h.api('PUT', '/buffer', { json })).status, 400);
  assert.equal((await h.api('PUT', '/buffer', { headers: { 'content-type': 'text/plain' }, body: '{}' })).status, 415);
  assert.equal((await h.api('PUT', '/buffer', { json: { megabytes: null, pad: 'a'.repeat(4200) } })).status, 413);
  const r = await h.api('DELETE', '/buffer');
  assert.deepEqual([r.status, r.headers.get('allow')], [405, 'GET, PUT']);
  assert.equal((await h.api('GET', '/buffer', { auth: false })).status, 401);
  assert.equal((await h.api('PUT', '/buffer', { auth: false, json: { megabytes: 64 } })).status, 401);
  assert.equal((await h.api('GET', '/buffer')).body.megabytes, 128);
}));

test('a restarted relay is back at Automatic', async () => {
  await withService(async h => { await setBuffer(h, 512); });
  await withService(async h => { assert.equal((await h.api('GET', '/buffer')).body.megabytes, null); });
});

test('a size chosen during a stream lengthens the window at once, up to 30 minutes, and a smaller one drops the oldest', () => withService(async h => {
  const w = await windowed(h);
  for (let i = 1; i <= 50; i++) w.feed(unique(i), 4);
  assert.equal((await w.list()).seqs.length, 30);
  const before = (await h.api('GET', '/streams/current')).body;
  await setBuffer(h, 512);
  assert.equal((await w.list()).seqs[0], 21, 'the oldest listed one never moves back: 15 to 20 stay for older playlists');
  for (let i = 51; i <= 600; i++) w.feed(unique(i), 4);
  let { seqs } = await w.list();
  assert.deepEqual([seqs.length, seqs.at(-1)], [450, 600]);
  assert.equal(await w.status(seqs[0] - 6), 200);
  assert.equal(await w.status(seqs[0] - 7), 404);
  await setBuffer(h, null);
  ({ seqs } = await w.list());
  assert.deepEqual([seqs.length, seqs.at(-1)], [30, 600]);
  assert.equal(await w.status(seqs[0] - 7), 404);
  const { body } = await h.api('GET', '/streams/current');
  assert.deepEqual([body.state, body.streamId, body.playlistUrl], ['ready', before.streamId, before.playlistUrl]);
}));

test('a size chosen at any moment never lists again what had left the playlist', async () => {
  for (const chosenAt of [3, 30, 31, 32, 34, 36, 37, 38, 45]) {
    await withService(async h => {
      const w = await windowed(h);
      const sequence = text => Number(text.match(/DISCONTINUITY-SEQUENCE:(\d+)/)[1]);
      for (let i = 1; i <= chosenAt; i++) w.feed(unique(i), 4, { discontinuity: i === 2 });
      const before = await w.list();
      await setBuffer(h, 512);
      const after = await w.list();
      assert.ok(after.seqs[0] >= before.seqs[0], `${before.seqs[0]} to ${after.seqs[0]} at ${chosenAt}`);
      assert.ok(sequence(after.text) >= sequence(before.text));
      assert.equal(await w.status(before.seqs[0]), 200);
    });
  }
});

for (const megabytes of [64, 128, 512]) {
  test(`${megabytes} MB: the video held stays within the size, and all that is listed is served`, () => withService(async h => {
    await setBuffer(h, megabytes);
    const w = await windowed(h);
    const pool = crypto.randomBytes(12 * MIB + 1000);
    const size = i => (1 + (i * i) % 12) * MIB;
    let first = 1;
    for (let i = 1; i <= 150; i++) {
      w.feed(pool.subarray(i, i + size(i)), 4);
      if (i % 10) continue;
      const { seqs } = await w.list();
      assert.ok(seqs[0] >= first, 'the window moved back');
      first = seqs[0];
      assert.equal(await w.status(seqs[0]), 200);
      let oldest = seqs[0], held = 0;
      while (oldest > 1 && await w.status(oldest - 1) === 200) oldest--;
      for (let n = oldest; n <= i; n++) held += size(n);
      assert.ok(held <= megabytes * MIB, `${held / MIB} MB held after ${i}`);
      assert.ok(oldest === 1 || oldest < seqs[0], 'the next to go is still listed');
      assert.ok(oldest === 1 || held > (megabytes - 12) * MIB, `only ${held / MIB} MB used after ${i}`);
    }
  }));
}

test('the bit rate is reported once 20 seconds of video are held', () => withService(async h => {
  const w = await windowed(h);
  const rate = async () => (await h.api('GET', '/buffer')).body.bitsPerSecond;
  for (let i = 1; i <= 4; i++) w.feed(unique(i), 4);
  assert.equal(await rate(), null);
  w.feed(unique(5), 4);
  assert.equal(await rate(), Math.round(376 * 8 / 4));
  assert.equal((await h.api('GET', '/buffer')).body.unlistedSeconds, 24);
}));

test('the clips of a screen do not count in the bit rate', () => withService(async h => {
  const w = await windowed(h);
  await w.list(); // the starting screen
  for (let i = 1; i <= 5; i++) w.feed(unique(i), 4);
  assert.match((await w.list()).text, /EXTINF:1\.920/);
  assert.equal((await h.api('GET', '/buffer')).body.bitsPerSecond, 752);
}));

// Returns the seconds without a request after which the stream stops.
async function keptFor(h, w) {
  for (let i = 1; i <= 700; i++) { h.advance(3000); w.feed(unique(i), 4); await w.list(); }
  for (let n = 1; ; n++) {
    h.advance(3000);
    w.feed(unique(700 + n), 4);
    h.service.tick();
    if ((await h.api('GET', '/streams/current')).body.state === 'idle') return n * 4;
  }
}

test('a paused viewer is kept for 3 minutes with Automatic, and for the whole window with a chosen size', async () => {
  await withService(async h => { assert.equal(await keptFor(h, await windowed(h)), 184); });
  await withService(async h => { await setBuffer(h, 512); const kept = await keptFor(h, await windowed(h)); assert.ok(kept >= 1800 && kept <= 1804, `${kept} s`); });
});

test('a stream nobody ever watched stops after 3 minutes, whatever the size', () => withService(async h => {
  await setBuffer(h, 512);
  const w = await windowed(h);
  for (let i = 1; i <= 46; i++) { h.advance(3000); w.feed(unique(i), 4); }
  h.service.tick();
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'ready');
  h.advance(10000);
  h.service.tick();
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'idle');
}));

test('a viewer that plays on after a pause has its video ahead of it: a short silence brings no screen', () => withService(async h => {
  await setBuffer(h, 512);
  const w = await windowed(h);
  const screen = async () => (await h.api('GET', '/streams/current')).body.screen;
  for (let i = 1; i <= 3; i++) w.feed(unique(i), 4);
  await w.list();
  await w.get('1.ts');
  for (let i = 4; i <= 60; i++) { h.advance(3000); w.feed(unique(i), 4); } // paused meanwhile
  await w.list();
  await w.get('2.ts');
  h.advance(12000);
  await w.list();
  await w.list();
  assert.equal(await screen(), undefined);
}));

test('one long segment makes hls.js ask less often for as long as it is listed, so the screen starts sooner', () => withService(async h => {
  const w = await windowed(h);
  w.feed(unique(1), 10);
  for (let i = 2; i <= 6; i++) w.feed(unique(i), 2);
  assert.match((await w.list()).text, /TARGETDURATION:10\n/); // so it asks again after 5 s
  await w.get('4.ts'); // 6 s before the end
  h.advance(2500);
  await answered(w.list(), ms => { h.advance(ms); h.service.tick(); });
  assert.equal((await h.api('GET', '/streams/current')).body.screen, 'reconnecting');
}));

test('the discontinuity sequence counts a break only once it has left the 120 second window', () => withService(async h => {
  const w = await windowed(h);
  const sequence = text => Number(text.match(/#EXT-X-DISCONTINUITY-SEQUENCE:(\d+)/)[1]);
  const tags = text => (text.match(/#EXT-X-DISCONTINUITY\n/g) ?? []).length;
  for (let i = 1; i <= 60; i++) {
    w.feed(unique(i), 4, { discontinuity: i === 5 || i === 20 });
    if (i < 3) continue; // still starting: a request would bring up the screen
    const { text, seqs } = await w.list();
    const gone = [5, 20].filter(n => n < seqs[0]).length;
    assert.deepEqual([sequence(text), tags(text)], [gone, [5, 20].filter(n => n <= i).length - gone], `after ${i}`);
  }
}));

test('a held backlog still keeps only the 12 newest', () => withService(async h => {
  const w = await windowed(h);
  for (let i = 1; i <= 20; i++) w.feed(unique(i), 4, { backlog: true });
  w.feed(unique(21), 4);
  assert.equal((await w.list()).seqs.length, 13);
}));

test('bytes repeated within 12 segments are a replay, later ones are new media', () => withService(async h => {
  const w = await windowed(h);
  for (let i = 1; i <= 20; i++) w.feed(unique(i), 4);
  w.feed(unique(9), 4);
  assert.equal((await w.list()).seqs.at(-1), 20);
  w.feed(unique(8), 4);
  assert.equal((await w.list()).seqs.at(-1), 21);
}));

const entries = text => [...text.matchAll(/(#EXT-X-DISCONTINUITY\n)?#EXTINF:([\d.]+),\n(\d+)\.ts/g)].map(m => `${m[1] ? '| ' : ''}${Number(m[2])}`);

test('a viewer during the start gets the starting screen, then a fade out and all real video that waited', () => withService(async h => {
  const w = await windowed(h);
  const current = async () => noId((await h.api('GET', '/streams/current')).body);
  const early = (await h.api('GET', '/streams/current')).body.earlyPlaylistUrl;
  assert.equal(new URL(early).pathname, h.service.playlistPath());
  w.feed(unique(1), 4); // arrived before the first viewer: it must not play before the screen
  assert.deepEqual(entries((await w.list()).text), ['1.92', '1.92', '1.92']);
  assert.deepEqual(await current(), { state: 'starting', error: null, screen: 'starting' });
  w.feed(unique(2), 4);
  h.advance(920);
  h.service.tick();
  assert.deepEqual(entries((await w.list()).text), ['1.92', '1.92', '1.92', '1.92']);
  w.feed(unique(3), 4);
  const { text } = await w.list();
  assert.deepEqual(entries(text), ['1.92', '1.92', '1.92', '1.92', '0.64', '| 4', '4', '4']);
  assert.ok((await w.get('6.ts')).buffer.equals(unique(1)));
  assert.equal((await current()).state, 'ready');
  assert.equal((await current()).screen, undefined);
  assert.equal((await h.api('GET', '/streams/current')).body.earlyPlaylistUrl, undefined);
}));

test('a start that nobody watches never shows a screen', () => withService(async h => {
  const w = await windowed(h);
  for (let i = 1; i <= 3; i++) w.feed(unique(i), 4);
  assert.deepEqual(entries((await w.list()).text), ['4', '4', '4']);
}));

test('the starting screen is no evidence of a live feed: the start still times out and its playlist is gone', () => withService(async h => {
  const w = await windowed(h);
  const path = h.service.playlistPath();
  await w.list();
  for (let i = 0; i < 76; i++) { h.advance(1000); h.service.tick(); }
  assert.deepEqual(noId((await h.api('GET', '/streams/current')).body), { state: 'failed', error: 'startup_timeout' });
  assert.equal((await h.api('GET', path, { auth: false })).status, 404);
}));

// Runs the clock while a playlist reply is held: `pass` moves it by 100 ms.
async function answered(request, pass) {
  let done = false;
  const reply = request.finally(() => { done = true; });
  for (let i = 0; !done && i < 400; i++) {
    await new Promise(resolve => setTimeout(resolve, 20));
    if (!done) pass(100);
  }
  return reply;
}

// A viewer that starts at the first of three segments, takes every segment and asks as hls.js does: after half a target
// duration when nothing is new. Returns the seconds from the last segment to the screen, or null.
async function outage(h, w, { seconds, takes = true, until = 60 }) {
  for (let i = 1; i <= 3; i++) w.feed(unique(i), seconds);
  let taken = 0, clock = 0, last = 0, n = 3;
  const arrivals = [];
  const pass = ms => {
    for (; ms > 0; ms -= 100) {
      h.advance(100);
      clock += 100;
      if (clock >= arrivals[0]) {
        last = arrivals.shift();
        w.s.onSegment({ bytes: unique(++n), duration: seconds, discontinuity: false });
      }
      h.service.tick();
    }
  };
  const view = async () => {
    const { seqs } = await answered(w.list(), pass);
    if (takes) for (const q of seqs.filter(q => q > taken)) await w.get(`${taken = q}.ts`);
    return (await h.api('GET', '/streams/current')).body.screen;
  };
  await view();
  for (let i = 0, at = 0; i < 6; i++) { // healthy, some segments as late as the longest gap measured
    const late = Math.min(seconds * 1.05 + 2.3, seconds * 2 - 0.2);
    arrivals.push(at += Math.round([late, seconds * 2 - late, seconds][i % 3] * 10) * 100);
  }
  while (arrivals.length) {
    pass(seconds * 500);
    assert.equal(await view(), undefined, 'healthy');
  }
  while (clock - last < until * 1000) {
    if (await view()) return (clock - last) / 1000;
    pass(seconds * 500);
  }
  return null;
}

test('the reconnecting screen starts at the last request before the viewer runs out of video, never while the stream is healthy', async () => {
  for (const seconds of [2, 4, 6, 8]) await withService(async h => {
    const w = await windowed(h);
    const at = await outage(h, w, { seconds });
    // It holds three segments when the last one arrives.
    assert.ok(at >= seconds * 1.1 + 3.2 && at <= 3 * seconds, `${seconds} s segments: ${at}`);
  });
});

test('a viewer whose position is unknown gets the screen after three target durations and 2 s, at least 12 s', async () => {
  for (const [seconds, limit] of [[2, 12], [6, 20]]) await withService(async h => {
    const at = await outage(h, await windowed(h), { seconds, takes: false });
    assert.ok(at > limit && at <= limit + seconds / 2 + 1, `${seconds} s segments: ${at}`);
  });
});

test('a recovery during the reconnecting screen adds no second break, and the screen ends when the relay is ready again', () => withService(async h => {
  const w = await windowed(h);
  assert.ok(await outage(h, w, { seconds: 4 }));
  h.advance(20001);
  h.service.tick();
  assert.deepEqual(noId((await h.api('GET', '/streams/current')).body), { state: 'recovering', error: null, screen: 'reconnecting' });
  const again = h.src.opened.at(-1);
  for (let i = 8; i <= 9; i++) again.onSegment({ ...seg(1), bytes: unique(i), duration: 4 }); // seen before the outage: a replay
  for (let i = 50; i <= 52; i++) {
    assert.equal((await h.api('GET', '/streams/current')).body.screen, 'reconnecting');
    again.onSegment({ bytes: unique(i), duration: 4, discontinuity: false });
  }
  assert.deepEqual(noId((await h.api('GET', '/streams/current')).body).screen, undefined);
  const listed = entries((await w.list()).text);
  assert.equal(listed.filter(e => e.startsWith('|')).length, 2, listed.join(' '));
  assert.deepEqual(listed.slice(-4), ['0.64', '| 4', '4', '4']);
}));

test('a held playlist reply is answered as soon as the stream stops or the service closes', async () => {
  for (const how of ['stop', 'close']) await withService(async h => {
    const w = await windowed(h);
    for (let i = 1; i <= 3; i++) w.feed(unique(i), 2);
    await w.list();
    await w.get('1.ts');
    h.advance(4000); // it runs out soon, but the source is not silent for long enough yet
    const held = w.get('live.m3u8');
    assert.equal(await Promise.race([held, new Promise(resolve => setTimeout(resolve, 200, 'held'))]), 'held');
    if (how === 'stop') await h.api('DELETE', '/streams/current');
    else await h.service.close();
    assert.equal((await held).status, 404, how);
  });
});

test('an 11th reconnecting screen within 10 minutes ends the stream', () => withService(async h => {
  const w = await windowed(h);
  let n = 100;
  for (let i = 1; i <= 3; i++) w.feed(unique(i), 2);
  for (let shown = 1; shown <= 11; shown++) {
    let last;
    for (let i = 0; i < 25; i++) {
      h.advance(1000);
      last = await answered(w.get('live.m3u8'), ms => { h.advance(ms); h.service.tick(); });
      if (last.status !== 200 || (await h.api('GET', '/streams/current')).body.screen) break;
    }
    const { state, screen, error } = (await h.api('GET', '/streams/current')).body;
    if (shown === 11) assert.deepEqual([last.status, state, error], [404, 'failed', 'stream_stale']);
    else assert.deepEqual([state, screen], ['ready', 'reconnecting'], `screen ${shown}`);
    w.feed(unique(++n), 2);
  }
}));

test('a frozen source repeating the same bytes stays starting with one segment', () => withService(async h => {
  await post(h);
  const s = h.src.opened[0];
  for (let i = 0; i < 3; i++) {
    h.advance(1000);
    s.onSegment(seg(1));
  }
  const cur = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(cur.body), { state: 'starting', error: null });
  const pl = await h.api('GET', h.service.playlistPath(), { auth: false });
  assert.match(pl.text, /#EXTINF:1\.920,\n3\.ts\n$/); // the starting screen, not the frozen picture
}));

test('recovery replaying known media stays recovering until recoveryMs, then fails as stream_stale', () => withService(async h => {
  await startAndReady(h);
  h.advance(20001);
  h.service.tick();
  const second = h.src.opened.at(-1);
  for (const backlog of [true, false]) {
    for (let i = 1; i <= 3; i++) {
      h.advance(1000);
      second.onSegment({ ...seg(i), backlog });
    }
    assert.deepEqual(noId((await h.api('GET', '/streams/current')).body), { state: 'recovering', error: null });
  }
  h.advance(45001);
  h.service.tick();
  assert.deepEqual(noId((await h.api('GET', '/streams/current')).body), { state: 'failed', error: 'stream_stale' });
}));

test('recovery with new media after a replay is ready again with a discontinuity and no duplicates', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  h.advance(20001);
  h.service.tick();
  const second = h.src.opened.at(-1);
  for (let i = 1; i <= 3; i++) {
    h.advance(1000);
    second.onSegment(seg(i));
  }
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'recovering');
  for (let i = 4; i <= 6; i++) {
    h.advance(1000);
    second.onSegment(seg(i));
  }
  const cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'ready');
  const pl = await h.api('GET', playlistPath, { auth: false });
  assert.match(pl.text, /#EXT-X-DISCONTINUITY\n#EXTINF:4\.096,\n4\.ts/);
  assert.deepEqual(pl.text.match(/\d+\.ts/g), ['1.ts', '2.ts', '3.ts', '4.ts', '5.ts', '6.ts']);
}));

test('openSource receives an abort signal that fires on DELETE, recovery and startup failure', async () => {
  let pendingSignal;
  await withService(async h => {
    await post(h);
    assert.equal(pendingSignal.aborted, false);
    const d = await h.api('DELETE', '/streams/current');
    assert.deepEqual(d.body, { state: 'idle', error: null });
    assert.equal(pendingSignal.aborted, true);
  }, { openSource: ({ signal }) => { pendingSignal = signal; return new Promise(() => {}); } });

  await withService(async h => {
    await startAndReady(h);
    assert.equal(h.src.opened[0].signal.aborted, false);
    h.advance(20001);
    h.service.tick();
    assert.equal(h.src.opened[0].signal.aborted, true);
    assert.equal(h.src.opened[1].signal.aborted, false);
  });

  await withService(async h => {
    await post(h);
    h.advance(75001);
    h.service.tick();
    assert.equal(h.src.opened[0].signal.aborted, true);
  });
});

test('DELETE returns even when a handle close() never resolves', { timeout: 10000 }, () => withService(async h => {
  const r = await post(h);
  assert.equal(r.status, 202);
  const t0 = Date.now();
  const d = await h.api('DELETE', '/streams/current');
  assert.equal(d.status, 200);
  assert.deepEqual(d.body, { state: 'idle', error: null });
  assert.ok(Date.now() - t0 < 5800);
}, { openSource: () => Promise.resolve({ close: () => new Promise(() => {}) }) }));

test('close() refuses new POSTs and closes the active handle', async () => {
  const h = await setup();
  await post(h);
  const handle = h.src.opened[0];
  const closing = h.service.close();
  const outcome = await h.api('POST', '/streams', { json: { url: OK } }).then(
    r => (r.status === 503 ? r.body : 'other_status:' + r.status),
    () => 'connection_error',
  );
  assert.ok(outcome === 'connection_error' || (outcome && outcome.error === 'shutting_down'), String(outcome));
  await closing;
  assert.equal(handle.closed, true);
});

test('close() closes the active handle and stops listening', async () => {
  const h = await setup();
  const r = await post(h);
  assert.equal(r.status, 202);
  const handle = h.src.opened[0];
  await h.service.close();
  assert.equal(handle.closed, true);
  await assert.rejects(fetch(`${h.base}/streams/current`));
});

test('streamId is present while live, stable through recovery, absent when idle, new per stream', () => withService(async h => {
  const r = await post(h);
  const id = r.body.streamId;
  assert.match(id, /^[0-9a-f]{24}$/);
  assert.equal((await h.api('GET', '/streams/current')).body.streamId, id);
  for (let i = 1; i <= 3; i++) {
    h.advance(1000);
    h.src.opened[0].onSegment(seg(i));
  }
  let cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'ready');
  assert.equal(cur.body.streamId, id);
  h.advance(20001);
  h.service.tick();
  cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'recovering');
  assert.equal(cur.body.streamId, id);
  h.src.opened.at(-1).onError('source_error');
  cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'failed');
  assert.equal(cur.body.streamId, id);
  const r2 = await post(h);
  assert.notEqual(r2.body.streamId, id);
  await h.api('DELETE', '/streams/current');
  assert.deepEqual((await h.api('GET', '/streams/current')).body, { state: 'idle', error: null });
}));

test('streamId is independent of the HLS secret and cannot be used as a media token', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const cur = await h.api('GET', '/streams/current');
  const id = cur.body.streamId;
  assert.notEqual(id, playlistPath.split('/')[1]);
  assert.ok(!cur.body.playlistUrl.includes(id));
  assert.equal((await h.api('GET', `/${id}/live.m3u8`, { auth: false })).status, 401);
  assert.equal((await h.api('GET', `/${id}/1.ts`, { auth: false })).status, 401);
  assert.equal((await h.api('GET', `/${id}/live.m3u8`)).status, 404);
  assert.equal((await h.api('GET', `/${id}/1.ts`)).status, 404);
}));

test('conditional DELETE stops only the matching stream', () => withService(async h => {
  const { s } = await startAndReady(h);
  const id = (await h.api('GET', '/streams/current')).body.streamId;
  let d = await h.api('DELETE', '/streams/current?streamId=wrong');
  assert.equal(d.status, 409);
  assert.equal(d.body.state, 'ready');
  assert.equal(d.body.streamId, id);
  assert.equal(s.closed, false);
  d = await h.api('DELETE', '/streams/current?streamId=');
  assert.equal(d.status, 409);
  d = await h.api('DELETE', `/streams/current?streamId=${'a'.repeat(65)}`);
  assert.equal(d.status, 409);
  assert.equal(s.closed, false);
  d = await h.api('DELETE', `/streams/current?streamId=${id}`);
  assert.equal(d.status, 200);
  assert.deepEqual(d.body, { state: 'idle', error: null });
  assert.equal(s.closed, true);
}));

test('conditional DELETE when idle returns idle', () => withService(async h => {
  const d = await h.api('DELETE', '/streams/current?streamId=anything');
  assert.equal(d.status, 200);
  assert.deepEqual(d.body, { state: 'idle', error: null });
}));

test('two concurrent POSTs give exactly one 202 and one 409', () => withService(async h => {
  const [a, b] = await Promise.all([post(h), post(h)]);
  assert.deepEqual([a.status, b.status].sort(), [202, 409]);
  assert.equal(h.src.opened.length, 1);
}));

test('a restarted stream ignores the old handle and the old playlist is gone', () => withService(async h => {
  const { s: a, playlistPath: pathA } = await startAndReady(h);
  const idA = (await h.api('GET', '/streams/current')).body.streamId;
  await h.api('DELETE', '/streams/current');
  assert.equal((await post(h)).status, 202);
  const b = h.src.opened.at(-1);
  const cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.state, 'starting');
  assert.notEqual(cur.body.streamId, idA);
  for (let i = 1; i <= 3; i++) {
    h.advance(1000);
    a.onSegment(seg(i));
  }
  assert.equal((await h.api('GET', '/streams/current')).body.state, 'starting');
  for (let i = 1; i <= 3; i++) {
    h.advance(1000);
    b.onSegment(seg(i));
  }
  const ready = await h.api('GET', '/streams/current');
  assert.equal(ready.body.state, 'ready');
  assert.equal(ready.body.streamId, cur.body.streamId);
  assert.equal((await h.api('GET', pathA, { auth: false })).status, 404);
}));

test('GET /clients needs auth and defaults to null; PUT echoes, GET returns, null resets', () => withService(async h => {
  let r = await h.api('GET', '/clients', { auth: false });
  assert.equal(r.status, 401);
  r = await h.api('GET', '/clients');
  assert.deepEqual(r.body, { clients: null });
  const list = ['10.20.30.125', '10.20.30.0/24'];
  r = await h.api('PUT', '/clients', { json: { clients: list } });
  assert.equal(r.status, 200);
  assert.deepEqual(r.body, { clients: list });
  assert.deepEqual((await h.api('GET', '/clients')).body, { clients: list });
  r = await h.api('PUT', '/clients', { json: { clients: null } });
  assert.deepEqual(r.body, { clients: null });
  assert.deepEqual((await h.api('GET', '/clients')).body, { clients: null });
}));

test('PUT /clients rejects malformed bodies with invalid_request', () => withService(async h => {
  const bad = [
    [], {}, null, { clients: '10.0.0.1' }, { clients: {} }, { clients: ['10.0.0.256'] }, { clients: ['10.0.0.0/33'] },
    { clients: ['abc'] }, { clients: [5] }, { clients: ['+1.0.0.1'] }, { clients: [' 10.0.0.1'] }, { clients: ['10.0.0.1/'] },
    { clients: Array(65).fill('10.0.0.1') }, { clients: [], extra: 1 }, { clients: undefined, other: 1 }, { other: [] },
  ];
  for (const json of bad) {
    const r = await h.api('PUT', '/clients', { json });
    assert.equal(r.status, 400, JSON.stringify(json));
    assert.deepEqual(r.body, { error: 'invalid_request' });
  }
  assert.equal((await h.api('PUT', '/clients', { json: { clients: Array(64).fill('10.0.0.1') } })).status, 200);
  assert.equal((await h.api('GET', '/clients')).body.clients.length, 64);
}));

test('PUT /clients checks media type, size, method and auth', () => withService(async h => {
  let r = await h.api('PUT', '/clients', { headers: { 'content-type': 'text/plain' }, body: '{"clients":null}' });
  assert.equal(r.status, 415);
  assert.deepEqual(r.body, { error: 'unsupported_media_type' });
  r = await h.api('PUT', '/clients', { json: { clients: null, pad: 'a'.repeat(4200) } });
  assert.equal(r.status, 413);
  r = await h.api('DELETE', '/clients');
  assert.equal(r.status, 405);
  assert.equal(r.headers.get('allow'), 'GET, PUT');
  assert.deepEqual(r.body, { error: 'method_not_allowed' });
  r = await h.api('PUT', '/clients', { auth: false, json: { clients: null } });
  assert.equal(r.status, 401);
}));

test('HLS is served to a listed client and refused with 403 to others', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const segPath = playlistPath.replace('live.m3u8', '1.ts');
  assert.equal((await h.api('PUT', '/clients', { json: { clients: ['127.0.0.1'] } })).status, 200);
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 200);
  assert.equal((await h.api('GET', segPath, { auth: false })).status, 200);
  assert.equal((await h.api('PUT', '/clients', { json: { clients: ['10.9.9.9'] } })).status, 200);
  for (const p of [playlistPath, segPath]) {
    const r = await h.api('GET', p, { auth: false });
    assert.equal(r.status, 403);
    assert.equal(r.headers.get('content-type'), 'application/json; charset=utf-8');
    assert.equal(r.headers.get('access-control-allow-origin'), null);
    assert.deepEqual(r.body, { error: 'forbidden' });
  }
  assert.equal((await h.api('GET', `/${'0'.repeat(64)}/live.m3u8`, { auth: false })).status, 403);
  assert.equal((await h.api('PUT', '/clients', { json: { clients: null } })).status, 200);
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 200);
}));

test('CIDR entries match by prefix, /0 matches every IPv4 address', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  await h.api('PUT', '/clients', { json: { clients: ['127.0.0.0/8'] } });
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 200);
  await h.api('PUT', '/clients', { json: { clients: ['10.0.0.0/8', '127.0.0.2/31'] } });
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 403);
  await h.api('PUT', '/clients', { json: { clients: ['0.0.0.0/0'] } });
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 200);
  await h.api('PUT', '/clients', { json: { clients: ['127.0.0.1/32'] } });
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 200);
  await h.api('PUT', '/clients', { json: { clients: ['127.0.0.2/32'] } });
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 403);
}));

test('the allow list never restricts authenticated API routes', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  await h.api('PUT', '/clients', { json: { clients: ['10.9.9.9'] } });
  let r = await h.api('GET', '/streams/current');
  assert.equal(r.status, 200);
  assert.equal(r.body.state, 'ready');
  assert.equal((await h.api('GET', '/clients')).status, 200);
  assert.equal((await h.api('DELETE', '/streams/current')).status, 200);
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 403);
}));

test('a 403 is logged without the path or playlist token', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  await h.api('PUT', '/clients', { json: { clients: ['10.9.9.9'] } });
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 403);
  assert.deepEqual(h.logLines.filter(line => line.event === 'hls_forbidden'), [{ event: 'hls_forbidden', peer: '127.0.0.1' }]);
  const logged = JSON.stringify(h.logLines);
  assert.ok(!logged.includes(playlistPath.split('/')[1]));
  assert.ok(!logged.includes('live.m3u8'));
}));

test('hls_request logging is off by default', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  assert.equal((await h.api('GET', playlistPath, { auth: false })).status, 200);
  assert.deepEqual(h.logLines.filter(line => line.event === 'hls_request'), []);
}));

test('hls_request logging records each outcome without the token or path', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const tok = playlistPath.split('/')[1];
  const last = () => h.logLines.filter(line => line.event === 'hls_request').at(-1);
  const get = (path, opts) => h.api(opts?.method || 'GET', path, { auth: false, ...opts });

  const pl = await get(playlistPath);
  assert.equal(pl.status, 200);
  assert.deepEqual(last(), { event: 'hls_request', peer: '127.0.0.1', method: 'GET', kind: 'playlist', status: 200, range: false, ua: last().ua });
  const seq = /(\d+)\.ts/.exec(pl.text)?.[1];
  assert.ok(seq !== undefined);
  assert.equal((await get(`/${tok}/${seq}.ts`)).status, 200);
  assert.deepEqual([last().kind, last().seq, last().status], ['segment', Number(seq), 200]);
  assert.equal((await get(`/${tok}/999999.ts`)).status, 404);
  assert.deepEqual([last().kind, last().seq, last().status], ['segment', 999999, 404]);
  assert.equal((await get(`/${'0'.repeat(64)}/live.m3u8`)).status, 404);
  assert.equal(last().status, 404);
  assert.equal((await get(playlistPath, { method: 'POST' })).status, 405);
  assert.deepEqual([last().method, last().status], ['POST', 405]);

  assert.equal((await get(playlistPath, { headers: { range: 'bytes=0-9' } })).status, 200);
  assert.equal(last().range, true);
  await get(playlistPath, { headers: { 'user-agent': 'A'.repeat(100) } });
  assert.equal(last().ua, 'A'.repeat(80));
  // fetch rejects non-ASCII header values; node:http sends them as latin1 bytes.
  await new Promise((resolve, reject) => {
    const req = require('node:http').request(`${h.base}${playlistPath}`, { headers: { 'user-agent': 'Roku\u00e9\t/9.4 \u00ffx' } }, r => { r.resume(); r.on('end', resolve); });
    req.on('error', reject).end();
  });
  assert.equal(last().ua, 'Roku/9.4 x');

  await h.api('PUT', '/clients', { json: { clients: ['10.9.9.9'] } });
  assert.equal((await get(playlistPath)).status, 403);
  assert.deepEqual([last().kind, last().status], ['playlist', 403]);

  const logged = JSON.stringify(h.logLines);
  assert.ok(!logged.includes(tok));
  assert.ok(!logged.includes('live.m3u8'));
}, { hlsLog: true }));

test('readConfig enables hlsLog only for exactly 1', () => {
  const env = { BEAMOS_HOST: '192.168.1.20', BEAMOS_BASE_URL: 'http://192.168.1.20:18763', BEAMOS_TOKEN: 'x'.repeat(40) };
  assert.equal(readConfig({ ...env, BEAMOS_HLS_LOG: '1' }).hlsLog, true);
  for (const v of [undefined, '', '0', 'true', '11']) assert.equal('hlsLog' in readConfig({ ...env, BEAMOS_HLS_LOG: v }), false);
});

const REPORT = { page: 100, state: 'playing', position: 1.5, muted: true, visible: true, fullscreen: false, recoveries: 0 };
const report = (over = {}) => ({ ...REPORT, ...over });
const tokenOf = playlistPath => playlistPath.split('/')[1];
const pagePath = (playlistPath, name = 'player') => `/${tokenOf(playlistPath)}/${name}`;
const statusPath = playlistPath => pagePath(playlistPath, 'player/status');
const rawBody = (h, method, path, body, type = 'application/json') => h.api(method, path, { auth: false, headers: { 'content-type': type }, body });
const sendStatus = (h, path, json) => h.api('POST', path, { auth: false, json });

// A body with no content-length, so the server must count bytes while reading.
function streamedPost(base, path, body) {
  return new Promise((resolve, reject) => {
    const req = http.request(`${base}${path}`, { method: 'POST', headers: { 'content-type': 'application/json', 'transfer-encoding': 'chunked' } }, res => {
      res.resume();
      res.on('end', () => resolve(res.statusCode));
    });
    req.on('error', reject);
    req.write(body.slice(0, 300));
    req.end(body.slice(300));
  });
}

test('player routes need a live stream and its token, refuse forbidden clients, and check methods', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const wrong = `/${'0'.repeat(64)}`;
  const names = ['player', 'player.js', 'hls.js', 'player/status'];
  for (const name of names) {
    const method = name === 'player/status' ? 'POST' : 'GET';
    assert.equal((await h.api(method, `${wrong}/${name}`, { auth: false, ...(method === 'POST' && { json: report() }) })).status, 404, name);
  }
  assert.equal((await h.api('PUT', '/clients', { json: { clients: ['10.9.9.9'] } })).status, 200);
  for (const name of names) {
    const method = name === 'player/status' ? 'POST' : 'GET';
    const r = await h.api(method, pagePath(playlistPath, name), { auth: false, ...(method === 'POST' && { json: report() }) });
    assert.equal(r.status, 403, name);
    assert.deepEqual(r.body, { error: 'forbidden' });
    assert.equal(r.headers.get('access-control-allow-origin'), null);
  }
  assert.equal((await h.api('PUT', '/clients', { json: { clients: null } })).status, 200);
  for (const name of ['player', 'player.js', 'hls.js']) {
    const r = await h.api('POST', pagePath(playlistPath, name), { auth: false, json: report() });
    assert.equal(r.status, 405, name);
    assert.equal(r.headers.get('allow'), null);
  }
  const get = await h.api('GET', statusPath(playlistPath), { auth: false });
  assert.equal(get.status, 405);
  assert.equal(get.headers.get('allow'), 'POST');
  assert.equal((await h.api('HEAD', statusPath(playlistPath), { auth: false })).status, 405);
  assert.equal((await h.api('DELETE', pagePath(playlistPath), { auth: false })).status, 405);
  assert.equal((await h.api('GET', pagePath(playlistPath, 'player'), { auth: false })).status, 200);
}));

test('player routes are 404 once the stream is idle or replaced', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  assert.equal((await sendStatus(h, statusPath(playlistPath), report())).status, 204);
  assert.equal((await h.api('DELETE', '/streams/current')).status, 200);
  for (const [method, name] of [['GET', 'player'], ['GET', 'player.js'], ['GET', 'hls.js'], ['POST', 'player/status']]) {
    const r = await h.api(method, pagePath(playlistPath, name), { auth: false, ...(method === 'POST' && { json: report() }) });
    assert.equal(r.status, 404, name);
  }
}));

test('player status: media type, size, JSON, fields and extra keys are checked, a valid report gets 204', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const sp = statusPath(playlistPath);
  const text = JSON.stringify(REPORT);
  assert.equal((await rawBody(h, 'POST', sp, text, 'text/plain')).status, 415);
  assert.equal((await rawBody(h, 'POST', sp, JSON.stringify(report({ pad: 'a'.repeat(600) })))).status, 413);
  assert.equal(await streamedPost(h.base, sp, JSON.stringify(report({ pad: 'a'.repeat(600) }))), 413);
  const bad = [
    '{bad', '[]', 'null', '"x"', '{}',
    text.replace('"page":100', '"page":0'), text.replace('"page":100', '"page":-1'), text.replace('"page":100', '"page":"1"'), text.replace('"page":100', '"page":1e999'),
    text.replace('"position":1.5', '"position":-1'), text.replace('"position":1.5', '"position":"1"'), text.replace('"position":1.5', '"position":1e999'),
    text.replace('"state":"playing"', '"state":"Playing"'), text.replace('"state":"playing"', '"state":"unknown"'),
    text.replace('"muted":true', '"muted":"true"'), text.replace('"visible":true', '"visible":1'), text.replace('"fullscreen":false', '"fullscreen":null'),
    text.replace('"recoveries":0', '"recoveries":1.5'), text.replace('"recoveries":0', '"recoveries":-1'), text.replace('"recoveries":0', '"recoveries":1000001'),
    text.replace('"recoveries":0', '"recoveries":"0"'),
    text.replace('"page":100,', ''), text.replace(',"recoveries":0', ''),
    text.replace('{', '{"extra":1,'), text.replace('{', '{"__proto__":1,'),
  ];
  for (const b of bad) {
    const r = await rawBody(h, 'POST', sp, b);
    assert.equal(r.status, 400, b);
    assert.deepEqual(r.body, { error: 'invalid_request' }, b);
  }
  assert.equal((await h.api('GET', '/streams/current')).body.player, undefined);
  const ok = await rawBody(h, 'POST', sp, text);
  assert.equal(ok.status, 204);
  assert.equal(ok.text, '');
}));

test('player report is shown with its age, replaced by newer pages and held against older ones for 15 s', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const sp = statusPath(playlistPath);
  let cur = await h.api('GET', '/streams/current');
  assert.equal('player' in cur.body, false);
  assert.equal((await sendStatus(h, sp, report({ page: 200 }))).status, 204);
  cur = await h.api('GET', '/streams/current');
  assert.deepEqual(cur.body.player, { peer: '127.0.0.1', ...report({ page: 200 }), ageMs: 0 });
  h.advance(5000);
  assert.equal((await h.api('GET', '/streams/current')).body.player.ageMs, 5000);
  assert.equal((await sendStatus(h, sp, report({ page: 300, state: 'paused' }))).status, 204);
  assert.equal((await h.api('GET', '/streams/current')).body.player.page, 300);
  assert.equal((await sendStatus(h, sp, report({ page: 250, state: 'error' }))).status, 204);
  cur = await h.api('GET', '/streams/current');
  assert.deepEqual([cur.body.player.page, cur.body.player.state], [300, 'paused']);
  h.advance(15000);
  assert.equal((await sendStatus(h, sp, report({ page: 250, state: 'error' }))).status, 204);
  cur = await h.api('GET', '/streams/current');
  assert.deepEqual([cur.body.player.page, cur.body.player.state, cur.body.player.ageMs], [250, 'error', 0]);
}));

test('player report is cleared by DELETE, by a new stream and by a failed stream', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  assert.equal((await sendStatus(h, statusPath(playlistPath), report())).status, 204);
  await h.api('DELETE', '/streams/current');
  assert.equal('player' in (await h.api('GET', '/streams/current')).body, false);

  await post(h);
  const starting = h.service.playlistPath();
  assert.equal((await sendStatus(h, statusPath(starting), report())).status, 204);
  assert.equal((await h.api('GET', '/streams/current')).body.player.page, 100);
  await h.api('DELETE', '/streams/current');
  await post(h);
  assert.equal('player' in (await h.api('GET', '/streams/current')).body, false);

  // A starting stream accepts reports (it is live); failing it drops the report with it.
  assert.equal((await sendStatus(h, statusPath(h.service.playlistPath()), report())).status, 204);
  h.advance(75001);
  h.service.tick();
  const failed = await h.api('GET', '/streams/current');
  assert.deepEqual(noId(failed.body), { state: 'failed', error: 'startup_timeout' });
  assert.equal((await sendStatus(h, statusPath(starting), report())).status, 404);
}));

test('player report never extends the idle timeout', () => withService(async h => {
  const { s, playlistPath } = await startAndReady(h);
  const sp = statusPath(playlistPath);
  let accepted = 0;
  for (let i = 0; i < 181; i++) {
    h.advance(1000);
    s.onSegment(seg(i));
    h.service.tick();
    if (h.service.snapshot().state !== 'ready') break;
    if ((await sendStatus(h, sp, report())).status === 204) accepted++;
  }
  assert.ok(accepted > 170);
  assert.deepEqual((await h.api('GET', '/streams/current')).body, { state: 'idle', error: null });
  assert.equal(s.closed, true);
}));

test('a thousand player posts keep one report, the newest', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const sp = statusPath(playlistPath);
  for (let i = 1; i <= 1000; i++) assert.equal((await sendStatus(h, sp, report({ page: i }))).status, 204);
  const cur = await h.api('GET', '/streams/current');
  assert.equal(cur.body.player.page, 1000);
  assert.equal(Object.keys(cur.body.player).length, 9);
}));

test('player routes send the four security headers, an exact CSP and the served style hash', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const page = await h.api('GET', pagePath(playlistPath), { auth: false });
  assert.equal(page.status, 200);
  assert.equal(page.headers.get('content-type'), 'text/html; charset=utf-8');
  const style = /<style>([\s\S]*?)<\/style>/.exec(page.text)[1];
  const hash = crypto.createHash('sha256').update(style).digest('base64');
  assert.equal(page.headers.get('content-security-policy'), `default-src 'none'; script-src 'self'; style-src 'sha256-${hash}'; connect-src 'self'; media-src blob:; worker-src blob:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`);
  assert.equal(page.text.includes(tokenOf(playlistPath)), false);
  const js = await h.api('GET', pagePath(playlistPath, 'hls.js'), { auth: false });
  assert.equal(js.status, 200);
  assert.equal(js.headers.get('content-type'), 'text/javascript; charset=utf-8');
  assert.ok(js.buffer.equals(fs.readFileSync(require.resolve('hls.js/dist/hls.min.js'))));
  const script = await h.api('GET', pagePath(playlistPath, 'player.js'), { auth: false });
  assert.equal(script.status, 200);
  assert.equal(script.headers.get('content-type'), 'text/javascript; charset=utf-8');
  assert.ok(script.buffer.equals(fs.readFileSync(require.resolve('./relay-tvpage.cjs'))));
  const status = await sendStatus(h, statusPath(playlistPath), report());
  for (const r of [page, js, script, status]) {
    assert.equal(r.headers.get('cache-control'), 'no-store');
    assert.equal(r.headers.get('x-content-type-options'), 'nosniff');
    assert.equal(r.headers.get('referrer-policy'), 'no-referrer');
    assert.equal(r.headers.get('access-control-allow-origin'), null);
  }
  const head = await h.api('HEAD', pagePath(playlistPath), { auth: false });
  assert.equal(head.status, 200);
  assert.equal(head.buffer.length, 0);
  assert.equal(head.headers.get('content-security-policy'), page.headers.get('content-security-policy'));
  assert.equal(relayTvPlayer.CSP, page.headers.get('content-security-policy'));
}));

test('player routes never count as a viewer for a status post, and log nothing with the token', () => withService(async h => {
  const { playlistPath } = await startAndReady(h);
  const tok = tokenOf(playlistPath);
  await h.api('GET', pagePath(playlistPath), { auth: false });
  await sendStatus(h, statusPath(playlistPath), report());
  await h.api('GET', pagePath(playlistPath, 'player.js'), { auth: false });
  await h.api('GET', pagePath(playlistPath, 'hls.js'), { auth: false });
  await sendStatus(h, statusPath(playlistPath), report({ page: 101 }));
  await h.api('GET', '/streams/current');
  await h.api('PUT', '/clients', { json: { clients: ['10.9.9.9'] } });
  await h.api('GET', pagePath(playlistPath), { auth: false });
  await sendStatus(h, statusPath(playlistPath), report());
  assert.equal(JSON.stringify(h.logLines).includes(tok), false);
  assert.equal(JSON.stringify(h.logLines).includes('player'), false);
  const requests = h.logLines.filter(line => line.event === 'hls_request');
  assert.deepEqual(requests.map(line => [line.kind, line.status]), [['page', 200], ['page', 200], ['page', 200], ['page', 403]]);
  // The status POST is refused by the same client check, so it is logged like any HLS 403; a served status is not.
  assert.deepEqual(h.logLines.filter(line => line.event === 'hls_forbidden'), [{ event: 'hls_forbidden', peer: '127.0.0.1' }, { event: 'hls_forbidden', peer: '127.0.0.1' }]);
}, { hlsLog: true }));

const SECRET_LINK = 'https://ok.example/watch/1?token=hunter2';
const failingSource = reach => ({ diag, signal }) => new Promise((resolve, reject) => {
  Object.assign(diag, reach);
  if (reach.code) reject(Object.assign(new Error('https://cdn.example/x.m3u8'), { code: reach.code }));
  signal.addEventListener('abort', () => reject(new Error('aborted')));
});
const REACHED = { stage: 'media', playlists: { 200: 2 }, media: { 403: 1 }, backlog: 3, fresh: 0, video: { paused: true, readyState: 0, currentTime: 0 } };
const failedLines = h => h.logLines.filter(line => line.event === 'start_failed');

test('a failed browser-captured start logs one start_failed line without any URL or host', async () => {
  const openSource = ({ diag }) => { Object.assign(diag, REACHED); return Promise.reject(Object.assign(new Error('https://cdn.example/x.m3u8'), { code: 'no_stream_found' })); };
  await withService(async h => {
    await post(h, SECRET_LINK);
    await new Promise(r => setImmediate(r));
    assert.deepEqual(failedLines(h), [{ event: 'start_failed', error: 'no_stream_found', elapsedMs: 0, ...REACHED }]);
    assert.deepEqual(h.logLines.find(line => line.event === 'stream_requested'), { event: 'stream_requested', kind: 'public' });
    assert.ok(!/:\/\/|ok\.example|cdn\.example|hunter2|m3u8/.test(JSON.stringify(h.logLines)));
  }, { openSource });
});

test('a start that hits startup_timeout logs start_failed', () => withService(async h => {
  await post(h);
  h.advance(75001);
  h.service.tick();
  assert.deepEqual(failedLines(h), [{ event: 'start_failed', error: 'startup_timeout', elapsedMs: 75001, ...REACHED }]);
}, { openSource: failingSource(REACHED) }));

test('no start_failed line without a browser capture, on stop, or after ready', async () => {
  await withService(async h => {
    await post(h);
    h.advance(75001);
    h.service.tick();
    assert.deepEqual(failedLines(h), []);
  });
  await withService(async h => {
    await post(h);
    await h.api('DELETE', '/streams/current');
    assert.deepEqual(failedLines(h), []);
  }, { openSource: failingSource(REACHED) });
  const src = fakeSources();
  await withService(async h => {
    await post(h);
    Object.assign(src.opened[0].diag, REACHED);
    for (const n of [1, 2, 3]) src.opened[0].onSegment(seg(n));
    assert.equal(h.service.snapshot().state, 'ready');
    src.opened[0].onError('source_error'); // recovery is not a start
    h.advance(45001);
    h.service.tick();
    assert.equal(h.service.snapshot().state, 'failed');
    assert.deepEqual(failedLines(h), []);
  }, { openSource: arg => src.openSource(arg).then(rec => Object.assign(rec, { diag: arg.diag })) });
});

const timingLines = h => h.logLines.filter(line => line.event === 'start_timing');

test('a start logs once when each step was first reached, whatever its result, and no text a source could smuggle in', async () => {
  const src = fakeSources();
  let diag;
  await withService(async h => {
    await post(h, SECRET_LINK);
    h.advance(100);
    diag.mark('browser');
    for (const name of ['https://cdn.example/x', 'Evening News', '', undefined, {}, 'x'.repeat(21)]) diag.mark(name);
    h.advance(400);
    diag.mark('browser'); // only the first time counts
    src.opened[0].onSegment(seg(1, { backlog: true }));
    h.advance(1000);
    for (const n of [2, 3]) src.opened[0].onSegment(seg(n));
    assert.equal(h.service.snapshot().state, 'ready');
    const line = { event: 'start_timing', result: 'ready', kind: 'public', ms: { browser: 100, segment: 500, total: 1500 } };
    assert.deepEqual(timingLines(h), [line]);
    src.opened[0].onError('source_error'); // recovery is not a start
    diag.mark('late');
    h.advance(45001);
    h.service.tick();
    assert.equal(h.service.snapshot().state, 'failed');
    assert.deepEqual(timingLines(h), [line]);
  }, { openSource: arg => { diag = arg.diag; return src.openSource(arg); } });
  await withService(async h => {
    await post(h, SECRET_LINK);
    await new Promise(r => setImmediate(r));
    for (let i = 0; i < 40; i++) diag.mark(`step_${'abcdefghijklmnopqrstuvwxyz'[i % 26]}`);
    assert.deepEqual(timingLines(h), [{ event: 'start_timing', result: 'no_stream_found', kind: 'public', ms: { total: 0 } }]);
  }, { openSource: arg => { diag = arg.diag; return Promise.reject(Object.assign(new Error('x'), { code: 'no_stream_found' })); } });
  await withService(async h => {
    await post(h);
    for (const c of 'abcdefghijklmnopqrstuvwxyz') diag.mark(c);
    h.advance(75001);
    h.service.tick();
    assert.equal(Object.keys(timingLines(h)[0].ms).length, 17); // 16 marks and the total
  }, { openSource: arg => { diag = arg.diag; return new Promise(() => {}); } });
});

test("a plugin's choice logs its provider, eventName and server on both lines, cut and cleaned", async () => {
  const source = { kind: 'public', url: 'https://ok.example/c', provider: 'Example TV', event: `A\u0007 to\u2028 B ${'x'.repeat(100)}`, server: 'HD https://cdn.example/k' };
  const logged = { provider: 'Example TV', eventName: `A to B ${'x'.repeat(73)}`, server: 'HD ' };
  await withService(async h => {
    await h.api('POST', '/streams', { json: { choiceId: 'a'.repeat(32) } });
    assert.deepEqual(h.logLines.find(line => line.event === 'stream_requested'),
      { event: 'stream_requested', kind: 'public', ...logged });
    h.advance(75001);
    h.service.tick();
    assert.deepEqual(failedLines(h), [{ event: 'start_failed', error: 'startup_timeout', elapsedMs: 75001, ...logged, ...REACHED }]);
  }, { publicHttps: true, plugins: [{ name: 'site', instance: { resolveChoice: () => source, open: failingSource(REACHED) } }] });
});

test('hosts written without a scheme are dropped from listing names, ordinary names are kept', async () => {
  const source = { kind: 'public', url: 'https://ok.example/c', provider: 'Example TV', event: 'St.Ives and N.Y. news 24/7 cdn.example.net/hls/x.m3u8?token=abc //track.example.org/p 10.0.0.1', server: 'HD (site.example/live/x)' };
  await withService(async h => {
    await h.api('POST', '/streams', { json: { choiceId: 'a'.repeat(32) } });
    const line = h.logLines.find(l => l.event === 'stream_requested');
    assert.equal(line.eventName.trim().replace(/ +/g, ' '), 'St.Ives and N.Y. news 24/7');
    assert.equal(line.server, 'HD ');
  }, { publicHttps: true, plugins: [{ name: 'site', instance: { resolveChoice: () => source, open: () => Promise.resolve({ close() {} }) } }] });
});

test('a plugin is asked first with publicHttps, a null answer falls through to the core rule', async () => {
  const asked = [];
  const plugin = { name: 'site', instance: {
    parseSource: (url, opts) => { asked.push([url, opts]); return url === 'https://site.example/live/x' ? { kind: 'public', url } : null; },
    open: () => Promise.resolve({ close() {} }),
  } };
  await withService(async h => {
    assert.equal((await post(h, 'https://site.example/live/x')).status, 202);
    assert.deepEqual(asked, [['https://site.example/live/x', { publicHttps: true }]]);
    assert.equal(h.src.opened.length, 0);
    await h.api('DELETE', '/streams/current');
    assert.equal((await post(h, OK)).status, 202);
    assert.equal(asked.length, 2);
    assert.equal(h.src.opened.length, 1);
  }, { publicHttps: true, plugins: [plugin] });
});

test('a http, credentialed or port URL never reaches a plugin and gets 400', async () => {
  const asked = [];
  const plugin = { name: 'site', instance: { parseSource: url => { asked.push(url); return { kind: 'public', url }; }, open: () => Promise.resolve({ close() {} }) } };
  await withService(async h => {
    for (const url of ['http://site.example/live/x', 'https://user:pw@site.example/live/x', 'https://site.example:8443/live/x']) {
      const r = await post(h, url);
      assert.equal(r.status, 400);
      assert.deepEqual(r.body, { error: 'unsupported_url' });
    }
    assert.deepEqual(asked, []);
  }, { plugins: [plugin] });
});

test('a stream a plugin claimed recovers through the same plugin and never the core opener', async () => {
  const opens = [];
  const plugin = { name: 'site', instance: {
    parseSource: url => (url === 'https://site.example/live/x' ? { kind: 'public', url } : null),
    open: arg => { opens.push(arg); return Promise.resolve({ close() {} }); },
  } };
  await withService(async h => {
    await post(h, 'https://site.example/live/x');
    for (const n of [1, 2, 3]) { h.advance(1000); opens[0].onSegment(seg(n)); }
    assert.equal(h.service.snapshot().state, 'ready');
    opens[0].onError('source_error');
    assert.equal(h.service.snapshot().state, 'recovering');
    assert.equal(opens.length, 2);
    assert.equal(opens[1].source, opens[0].source);
    for (const n of [4, 5, 6]) { h.advance(1000); opens[1].onSegment(seg(n)); }
    assert.equal(h.service.snapshot().state, 'ready');
    assert.equal(h.src.opened.length, 0);
  }, { plugins: [plugin] });
});

test('when two plugins can answer, the first in the list owns the source', async () => {
  const claimed = [];
  const make = name => ({ name, instance: {
    parseSource: url => { claimed.push(name); return { kind: 'public', url }; },
    open: () => Promise.resolve({ close() {} }),
  } });
  await withService(async h => {
    await post(h, 'https://site.example/live/x');
    assert.deepEqual(claimed, ['a']);
  }, { plugins: [make('a'), make('b')] });
});

test('plugin routes: auth, GET json, RegExp match, Buffer body, 405 with allow, POST body checks, unknown 404', async () => {
  let seen = null;
  const plugins = [{ name: 'site', instance: { routes: [
    { method: 'GET', path: '/site/list', handler: () => ({ json: { items: [1] }, headers: { 'x-site': '1' } }) },
    { method: 'GET', path: /^\/site\/image\/([a-z]+)$/, handler: ({ match }) => ({ body: Buffer.from(match[1]), headers: { 'content-type': 'image/png' } }) },
    { method: 'POST', path: '/site/echo', handler: ({ payload }) => { seen = payload; return { status: 201, json: { ok: true } }; } },
  ] } }];
  await withService(async h => {
    let r = await h.api('GET', '/site/list', { auth: false });
    assert.equal(r.status, 401);
    r = await h.api('GET', '/site/list');
    assert.equal(r.status, 200);
    assert.deepEqual(r.body, { items: [1] });
    assert.equal(r.headers.get('x-site'), '1');
    r = await h.api('GET', '/site/image/abc');
    assert.equal(r.status, 200);
    assert.deepEqual(r.buffer, Buffer.from('abc'));
    assert.equal(r.headers.get('content-type'), 'image/png');
    assert.equal(r.headers.get('content-length'), '3');
    r = await h.api('PUT', '/site/list');
    assert.equal(r.status, 405);
    assert.equal(r.headers.get('allow'), 'GET');
    r = await h.api('POST', '/site/echo', { headers: { 'content-type': 'text/plain' }, body: '{}' });
    assert.equal(r.status, 415);
    r = await h.api('POST', '/site/echo', { json: { pad: 'x'.repeat(4200) } });
    assert.equal(r.status, 413);
    r = await h.api('POST', '/site/echo', { headers: { 'content-type': 'application/json' }, body: '{bad' });
    assert.equal(r.status, 201);
    assert.equal(seen, null);
    r = await h.api('POST', '/site/echo', { json: { a: 1 } });
    assert.equal(r.status, 201);
    assert.deepEqual(seen, { a: 1 });
    assert.equal((await h.api('GET', '/site/nothing')).status, 404);
  }, { plugins });
});

test('with no plugins an unknown path is a plain 404', () => withService(async h => {
  assert.equal((await h.api('GET', '/hello')).status, 404);
  assert.equal((await h.api('POST', '/hello/refresh', { json: {} })).status, 404);
}));

test('reload replaces the installed set: a new plugin answers, a removed one is 404', () => {
  let installed = [];
  const hello = { name: 'hello', instance: { routes: [{ method: 'GET', path: '/hello', handler: () => ({ json: { hi: 1 } }) }] } };
  return withService(async h => {
    let r = await h.api('GET', '/plugins');
    assert.deepEqual(r.body, { plugins: [] });
    installed = [hello];
    r = await h.api('POST', '/plugins/reload');
    assert.equal(r.status, 200);
    assert.deepEqual(r.body, { plugins: [{ name: 'hello', source: 'installed', loaded: true, error: null }] });
    assert.deepEqual((await h.api('GET', '/hello')).body, { hi: 1 });
    installed = [];
    assert.equal((await h.api('POST', '/plugins/reload')).status, 200);
    assert.equal((await h.api('GET', '/hello')).status, 404);
  }, { loadInstalled: () => installed.map(p => ({ ...p })) });
});

test('close() closes plugin instances, and a plugin close that throws does not stop the others', async () => {
  const closed = [];
  const plugins = [
    { name: 'a', instance: { close: () => { closed.push('a'); throw new Error('boom'); } } },
    { name: 'b', instance: { close: () => { closed.push('b'); return Promise.resolve(); } } },
  ];
  const h = await setup({ plugins });
  await h.service.close();
  assert.deepEqual(closed, ['a', 'b']);
});

test('readConfig takes the port from BEAMOS_PORT and refuses anything that is not one', () => {
  const env = { BEAMOS_HOST: '127.0.0.1', BEAMOS_BASE_URL: 'http://127.0.0.1:18763', BEAMOS_TOKEN: TOKEN };
  assert.equal('port' in readConfig(env), false);
  assert.equal(readConfig({ ...env, BEAMOS_PORT: '20000' }).port, 20000);
  for (const bad of ['', '0', '65536', '1e3', ' 80', '-1', 'x']) assert.throws(() => readConfig({ ...env, BEAMOS_PORT: bad }), /BEAMOS_PORT must be a port number/);
});

test('readConfig refuses a relative or empty BEAMOS_PLUGINS_DIR and returns an absolute one as pluginsDir', () => {
  const good = { BEAMOS_HOST: '192.168.1.20', BEAMOS_BASE_URL: 'http://192.168.1.20:18763', BEAMOS_TOKEN: TOKEN };
  assert.throws(() => readConfig({ ...good, BEAMOS_PLUGINS_DIR: 'plugins' }), /BEAMOS_PLUGINS_DIR must be an absolute path/);
  assert.throws(() => readConfig({ ...good, BEAMOS_PLUGINS_DIR: '' }), /BEAMOS_PLUGINS_DIR must be an absolute path/);
  assert.equal(readConfig({ ...good, BEAMOS_PLUGINS_DIR: '/opt/beamos/plugins' }).pluginsDir, '/opt/beamos/plugins');
  assert.equal('pluginsDir' in readConfig(good), false);
});

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const CLAIM_URL = 'https://site.example/live/x';

test('GET /plugins needs auth and lists built-in and installed plugins sorted by name, built-in first on a clash', () => withService(async h => {
  assert.equal((await h.api('GET', '/plugins', { auth: false })).status, 401);
  const r = await h.api('GET', '/plugins');
  assert.deepEqual(r.body, { plugins: [
    { name: 'alpha', source: 'installed', loaded: true, error: null },
    { name: 'beta', source: 'built-in', loaded: true, error: null },
    { name: 'beta', source: 'installed', loaded: false, error: 'a built-in plugin has this name' },
  ] });
}, {
  plugins: [{ name: 'beta', instance: {} }],
  loadInstalled: () => [{ name: 'beta', error: 'a built-in plugin has this name' }, { name: 'alpha', instance: {} }],
}));

test('an installed plugin that claims a URL after a reload opens it', () => {
  const opened = [];
  let current = [];
  const claim = { name: 'hello', instance: {
    parseSource: url => (url === CLAIM_URL ? { kind: 'public', url } : null),
    open: arg => { opened.push(arg); return Promise.resolve({ close() {} }); },
  } };
  return withService(async h => {
    current = [claim];
    assert.equal((await h.api('POST', '/plugins/reload')).status, 200);
    assert.equal((await post(h, CLAIM_URL)).status, 202);
    assert.equal(opened.length, 1);
    assert.equal(h.src.opened.length, 0);
  }, { loadInstalled: () => current });
});

test('a reload answers 409 busy while a stream is starting, ready or recovering, and 200 when idle or failed', () => withService(async h => {
  assert.equal((await post(h)).status, 202);
  assert.deepEqual((await h.api('POST', '/plugins/reload')).body, { error: 'busy' });
  await h.api('DELETE', '/streams/current');
  assert.equal((await h.api('POST', '/plugins/reload')).status, 200);
  await startAndReady(h);
  assert.equal((await h.api('POST', '/plugins/reload')).status, 409);
  h.advance(20001);
  h.service.tick();
  assert.equal(h.service.snapshot().state, 'recovering');
  assert.equal((await h.api('POST', '/plugins/reload')).status, 409);
  await h.api('DELETE', '/streams/current');
  await post(h);
  h.src.opened.at(-1).onError('encrypted_media');
  assert.equal(h.service.snapshot().state, 'failed');
  assert.equal((await h.api('POST', '/plugins/reload')).status, 200);
}));

test('two reloads at once never overlap and both answer 200', () => {
  const calls = [];
  const slowClose = { name: 'hello', instance: { close: () => { calls.push('close'); return pause(20); } } };
  return withService(async h => {
    const [a, b] = await Promise.all([h.api('POST', '/plugins/reload'), h.api('POST', '/plugins/reload')]);
    assert.deepEqual([a.status, b.status], [200, 200]);
    assert.deepEqual(calls, ['load', 'close', 'load', 'close', 'load']);
  }, { loadInstalled: () => { calls.push('load'); return [slowClose]; } });
});

test('a close that throws or never settles does not block a reload', { timeout: 15000 }, t => {
  // The service's close timer is unref'd, so without this Node 20 ends the file early and cancels the tests after it.
  const hold = setInterval(() => {}, 1000);
  t.after(() => clearInterval(hold));
  const current = [
    { name: 'a-throws', instance: { close: () => { throw new Error('boom'); } } },
    { name: 'b-hangs', instance: { close: () => new Promise(() => {}) } },
  ];
  return withService(async h => {
    const t0 = Date.now();
    const r = await h.api('POST', '/plugins/reload');
    assert.equal(r.status, 200);
    assert.ok(Date.now() - t0 < 8000);
    assert.equal(r.body.plugins.length, 2);
  }, { loadInstalled: () => current });
});

test('a stream posted while a reload waits on a close is handled by the new plugin set', () => {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const counts = { oldAsked: 0, oldOpened: 0, newOpened: 0 };
  const claim = (onAsk, onOpen) => ({
    parseSource: url => { onAsk(); return { kind: 'public', url }; },
    open: () => { onOpen(); return Promise.resolve({ close() {} }); },
  });
  const old = { name: 'old', instance: { ...claim(() => counts.oldAsked++, () => counts.oldOpened++), close: () => gate } };
  const fresh = { name: 'fresh', instance: claim(() => {}, () => counts.newOpened++) };
  let current = [old];
  return withService(async h => {
    current = [fresh];
    const reloading = h.api('POST', '/plugins/reload');
    await pause(20);
    const posted = post(h, CLAIM_URL);
    await pause(20);
    release();
    assert.equal((await reloading).status, 200);
    assert.equal((await posted).status, 202);
    assert.deepEqual(counts, { oldAsked: 0, oldOpened: 0, newOpened: 1 });
  }, { loadInstalled: () => current });
});

test('an installed plugin whose route clashes with a core path, a built-in or an earlier installed one is skipped, closed and reported', () => {
  const closed = [];
  const handler = () => ({ json: { ok: 1 } });
  const plug = (name, path) => ({ name, instance: { routes: [{ method: 'GET', path, handler }], close: () => { closed.push(name); } } });
  return withService(async h => {
    assert.deepEqual((await h.api('GET', '/hello')).body, { ok: 1 });
    assert.deepEqual((await h.api('GET', '/site')).body, { ok: 1 });
    assert.equal((await h.api('GET', '/plugins')).status, 200);
    const r = await h.api('GET', '/plugins');
    assert.deepEqual(r.body.plugins.filter(p => p.source === 'installed').map(p => [p.name, p.loaded, p.error]), [
      ['a-core', false, 'route GET /plugins clashes with a core route'],
      ['b-built', false, 'route GET /site clashes with plugin "site"'],
      ['c-first', true, null],
      ['d-second', false, 'route GET /hello clashes with plugin "c-first"'],
    ]);
    assert.deepEqual(closed.sort(), ['a-core', 'b-built', 'd-second']);
  }, {
    plugins: [{ name: 'site', instance: { routes: [{ method: 'GET', path: '/site', handler }] } }],
    loadInstalled: () => [plug('a-core', '/plugins'), plug('b-built', '/site'), plug('c-first', '/hello'), plug('d-second', '/hello')],
  });
});

test('a token that appears in a reported plugin error is redacted from the response and the log', () => {
  const handler = () => ({});
  const route = `/${TOKEN}`;
  const plug = name => ({ name, instance: { routes: [{ method: 'GET', path: route, handler }] } });
  return withService(async h => {
    const r = await h.api('GET', '/plugins');
    assert.equal(r.text.includes(TOKEN), false);
    assert.ok(r.text.includes('[redacted]'));
    assert.equal(JSON.stringify(h.logLines).includes(TOKEN), false);
    assert.ok(h.logLines.some(line => line.event === 'plugin_skipped' && line.plugin === 'second'));
  }, { loadInstalled: () => [plug('first'), plug('second')] });
});

test('a store that cannot be read is logged and the service stays up with no installed plugins', () => withService(async h => {
  assert.deepEqual((await h.api('GET', '/plugins')).body, { plugins: [] });
  assert.deepEqual(h.logLines.filter(line => line.event === 'plugins_unreadable'), [{ event: 'plugins_unreadable', error: 'EACCES' }]);
  assert.equal((await h.api('GET', '/streams/current')).status, 200);
}, {
  loadInstalled: () => { throw Object.assign(new Error('denied'), { code: 'EACCES' }); },
}));

test('without an installed store GET /plugins lists the built-ins and a reload answers 200', () => withService(async h => {
  const expected = { plugins: [{ name: 'site', source: 'built-in', loaded: true, error: null }] };
  assert.deepEqual((await h.api('GET', '/plugins')).body, expected);
  const r = await h.api('POST', '/plugins/reload');
  assert.equal(r.status, 200);
  assert.deepEqual(r.body, expected);
}, { plugins: [{ name: 'site', instance: {} }] }));

test('service.close() during a reload closes an installed instance exactly once', async () => {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  let closes = 0;
  const h = await setup({ loadInstalled: () => [{ name: 'hello', instance: { close: () => { closes++; return gate; } } }] });
  const reloading = h.api('POST', '/plugins/reload');
  await pause(20);
  const closing = h.service.close();
  release();
  await closing;
  await reloading.catch(() => {});
  assert.equal(closes, 1);
});

test('/plugins and /plugins/reload refuse the wrong method with 405 and an allow header', () => withService(async h => {
  let r = await h.api('POST', '/plugins');
  assert.equal(r.status, 405);
  assert.equal(r.headers.get('allow'), 'GET');
  r = await h.api('GET', '/plugins/reload');
  assert.equal(r.status, 405);
  assert.equal(r.headers.get('allow'), 'POST');
  assert.equal((await h.api('GET', '/plugins', { auth: false })).status, 401);
}));

test('readConfig takes BEAMOS_PLUGIN_STORE only as an absolute path and returns it as pluginStore', () => {
  const good = { BEAMOS_HOST: '192.168.1.20', BEAMOS_BASE_URL: 'http://192.168.1.20:18763', BEAMOS_TOKEN: TOKEN };
  assert.throws(() => readConfig({ ...good, BEAMOS_PLUGIN_STORE: 'store' }), /BEAMOS_PLUGIN_STORE must be an absolute path/);
  assert.throws(() => readConfig({ ...good, BEAMOS_PLUGIN_STORE: '' }), /BEAMOS_PLUGIN_STORE must be an absolute path/);
  assert.equal(readConfig({ ...good, BEAMOS_PLUGIN_STORE: '/var/beamos' }).pluginStore, '/var/beamos');
  assert.equal('pluginStore' in readConfig(good), false);
});

function socketRequest(socketPath, method, urlPath) {
  return new Promise((resolve, reject) => {
    const req = http.request({ agent: false, socketPath, method, path: urlPath, headers: { authorization: `Bearer ${TOKEN}` } }, res => {
      const chunks = [];
      res.on('data', chunk => chunks.push(chunk));
      res.on('end', () => resolve({ status: res.statusCode, body: JSON.parse(Buffer.concat(chunks).toString()) }));
    });
    req.on('error', reject);
    req.end();
  });
}

test('over the socket, reload reads the installed files: changed code answers, and a removed plugin is 404', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-e2e-'));
  fs.chmodSync(dir, 0o700);
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const store = path.join(dir, 'store');
  const socketPath = process.platform === 'win32' ? `\\\\.\\pipe\\beamos-test-${crypto.randomUUID()}` : path.join(dir, 'api.sock');
  const relay = v => `module.exports = { apiVersion: 1, create: () => ({ routes: [{ method: 'GET', path: '/hello', handler: () => ({ json: { v: ${v} } }) }] }) };\n`;
  const pluginDir = path.join(store, 'installed', 'hello');
  fs.mkdirSync(pluginDir, { recursive: true });
  fs.writeFileSync(path.join(pluginDir, 'relay.cjs'), relay(1));
  const service = createService({
    host: '127.0.0.1', port: 0, baseUrl: 'http://192.168.1.20:18763', token: TOKEN, socketPath, tickMs: 0, log: () => {},
    loadInstalled: () => loadInstalled(store, createCore(), path.join(dir, 'plugins')),
  });
  t.after(() => service.close());
  await service.listen();
  assert.deepEqual(await socketRequest(socketPath, 'GET', '/hello'), { status: 200, body: { v: 1 } });
  fs.writeFileSync(path.join(pluginDir, 'relay.cjs'), relay(2));
  assert.equal((await socketRequest(socketPath, 'POST', '/plugins/reload')).status, 200);
  assert.deepEqual(await socketRequest(socketPath, 'GET', '/hello'), { status: 200, body: { v: 2 } });
  fs.rmSync(pluginDir, { recursive: true });
  assert.equal((await socketRequest(socketPath, 'POST', '/plugins/reload')).status, 200);
  assert.equal((await socketRequest(socketPath, 'GET', '/hello')).status, 404);
});

// Starts the browser's stream and returns its source and paths, ready after `segments` of them.
async function startDevice(h, segments = 3) {
  const r = await h.api('POST', '/streams/device', { json: { url: 'https://ok.example/device' } });
  assert.equal(r.status, 202);
  const s = h.src.opened.at(-1);
  for (let i = 1; i <= segments; i++) {
    h.advance(1000);
    s.onSegment(seg(100 + i));
  }
  const get = (name, options) => h.api('GET', `/streams/device/${r.body.streamId}/${name}`, options);
  return { s, id: r.body.streamId, get, state: async () => (await h.api('GET', '/streams/device')).body.state };
}

test('a browser gets a second stream at the same time, with its own source, state, segments and end', () => withService(async h => {
  const { s: tvSource, playlistPath } = await startAndReady(h);
  const d = await startDevice(h);
  assert.notEqual(d.s, tvSource);
  assert.deepEqual((await h.api('GET', '/streams/device')).body, { state: 'ready', error: null, streamId: d.id }, 'no address that works without the token');
  const playlist = await d.get('live.m3u8');
  assert.equal(playlist.headers.get('content-type'), 'application/vnd.apple.mpegurl');
  assert.equal(playlist.headers.get('access-control-allow-origin'), null);
  assert.match(playlist.text, /\n3\.ts\n$/);
  const segment = await d.get('1.ts');
  assert.deepEqual(segment.buffer, ts(101));
  assert.equal(segment.headers.get('access-control-allow-origin'), null);
  assert.deepEqual((await h.api('GET', playlistPath.replace('live.m3u8', '1.ts'), { auth: false })).buffer, ts(1));

  d.s.onError('source_error');
  assert.equal(await d.state(), 'recovering');
  assert.equal(h.service.snapshot().state, 'ready');
  assert.equal((await h.api('DELETE', '/streams/device?streamId=wrong')).status, 409);
  assert.deepEqual((await h.api('DELETE', `/streams/device?streamId=${d.id}`)).body, { state: 'idle', error: null });
  assert.equal((await d.get('live.m3u8')).status, 404);
  assert.equal(tvSource.closed, false);

  const again = await startDevice(h);
  assert.equal((await d.get('live.m3u8')).status, 404, 'the id of the last stream');
  await h.api('DELETE', '/streams/current');
  assert.equal(await again.state(), 'ready');
  const mine = h.logLines.filter(line => line.for === 'device').map(line => line.event);
  assert.ok(mine.includes('stream_requested') && mine.includes('state') && mine.includes('start_timing'));
  assert.deepEqual(h.logLines.filter(line => line.event === 'stream_requested').map(line => line.for), [undefined, 'device', 'device']);
}));

test('the stream for a browser needs the token, a current id and the right method, and a second start gets 409', () => withService(async h => {
  assert.deepEqual((await h.api('GET', '/streams/device')).body, { state: 'idle', error: null });
  const d = await startDevice(h);
  assert.equal((await d.get('live.m3u8', { auth: false })).status, 401);
  assert.equal((await d.get('1.ts', { auth: false })).status, 401);
  assert.equal((await d.get('9.ts')).status, 404);
  assert.equal((await h.api('GET', `/streams/device/${'0'.repeat(24)}/live.m3u8`)).status, 404);
  assert.equal((await h.api('POST', `/streams/device/${d.id}/live.m3u8`)).status, 405);
  const wrong = await h.api('PUT', '/streams/device');
  assert.deepEqual([wrong.status, wrong.headers.get('allow')], [405, 'GET, POST, DELETE']);
  const second = await h.api('POST', '/streams/device', { json: { url: OK } });
  assert.deepEqual([second.status, second.body.streamId], [409, d.id]);
  assert.equal((await h.api('PUT', '/clients', { json: { clients: ['10.9.9.9'] } })).status, 200);
  assert.equal((await d.get('live.m3u8')).status, 200, 'the list of TVs is not about this one');
}));

test('the stream for a browser ends 45 s after the last request, also during a start, and the TV stream keeps its 3 minutes', () => withService(async h => {
  const later = ms => { h.advance(ms); h.service.tick(); };
  let d = await startDevice(h, 0);
  later(20000);
  assert.match((await d.get('live.m3u8')).text, /\.ts\n$/, 'the starting screen');
  later(45000);
  assert.equal(await d.state(), 'starting');
  later(1);
  assert.equal(await d.state(), 'idle');
  assert.equal(d.s.closed, true);

  d = await startDevice(h, 0); // nobody ever asks, and it becomes ready shortly before the end
  later(44000);
  for (let i = 1; i <= 3; i++) d.s.onSegment(seg(100 + i));
  assert.equal(await d.state(), 'ready');
  later(1001);
  assert.equal(await d.state(), 'idle');

  const tv = await startAndReady(h);
  d = await startDevice(h);
  let n = 10;
  const feed = () => { n++; tv.s.onSegment(seg(n)); d.s.onSegment(seg(100 + n)); };
  for (let i = 0; i < 9; i++) { // a paused player asks for the playlist and takes no video
    later(10000);
    feed();
    await d.get('live.m3u8');
  }
  assert.equal(await d.state(), 'ready');
  for (let i = 0; i < 5; i++) { later(10000); feed(); }
  assert.equal(await d.state(), 'idle');
  assert.equal(h.service.snapshot().state, 'ready');
}));

test('the stream for a browser holds at most 128 MB or the chosen size, in 2 minutes; GET /buffer stays about the TV stream', () => withService(async h => {
  const d = await startDevice(h, 0);
  const pool = crypto.randomBytes(10 * MIB + 200);
  const feed = (from, to, size, duration) => { for (let i = from; i <= to; i++) d.s.onSegment({ bytes: pool.subarray(i, i + size), duration, discontinuity: false }); };
  const held = async () => {
    const seqs = (await d.get('live.m3u8')).text.match(/^\d+(?=\.ts$)/gm).map(Number);
    let oldest = seqs[0];
    while (oldest > 1 && (await d.get(`${oldest - 1}.ts`)).status === 200) oldest--;
    return { listed: seqs.length, stored: seqs.at(-1) - oldest + 1 };
  };
  feed(1, 30, 10 * MIB, 4);
  assert.equal((await held()).stored, 12);
  await setBuffer(h, 64);
  assert.equal((await held()).stored, 6, 'a smaller size drops the oldest at once');
  await setBuffer(h, 512);
  feed(31, 60, 10 * MIB, 4);
  assert.equal((await held()).stored, 12);
  feed(61, 160, 1000, 4);
  assert.equal((await held()).listed, 30);
  const { bitsPerSecond, megabytes } = (await h.api('GET', '/buffer')).body;
  assert.deepEqual([bitsPerSecond, megabytes], [null, 512]);
}));

test('a stream for a browser blocks a reload, and shutdown ends both streams', async () => {
  const h = await setup();
  const { s } = await startAndReady(h);
  const d = await startDevice(h);
  await h.api('DELETE', '/streams/current');
  assert.deepEqual((await h.api('POST', '/plugins/reload')).body, { error: 'busy' });
  const tv = await startAndReady(h);
  await h.service.close();
  assert.deepEqual([s.closed, d.s.closed, tv.s.closed], [true, true, true]);
});

test('a plugin route may not cover the paths of the stream for a browser', () => {
  const plug = (name, path) => ({ name, instance: { routes: [{ method: 'GET', path, handler: () => ({ json: {} }) }] } });
  return withService(async h => {
    const { plugins } = (await h.api('GET', '/plugins')).body;
    assert.deepEqual(plugins.map(p => [p.name, p.loaded]), [['a', false], ['b', false], ['c', false], ['d', false]]);
  }, { loadInstalled: () => [plug('a', '/streams/device'), plug('b', /^\/streams\/device\/[0-9a-f]+\/live\.m3u8$/), plug('c', /\/[0-9a-f]{24}\/\d+\.ts$/), plug('d', `/streams/device/${'a'.repeat(24)}/7.ts`)] });
});

test('request logging covers the stream for a browser, without its path or the token', () => withService(async h => {
  const d = await startDevice(h);
  await d.get('live.m3u8');
  await d.get('2.ts');
  const lines = h.logLines.filter(line => line.event === 'hls_request');
  assert.deepEqual(lines.map(line => [line.kind, line.seq, line.status, line.for]), [['playlist', undefined, 200, 'device'], ['segment', 2, 200, 'device']]);
  assert.ok(!JSON.stringify(lines).includes(d.id) && !JSON.stringify(lines).includes(TOKEN));
}, { hlsLog: true }));

test('a start that waits for a browser says so, and the time does not count', async () => {
  let given;
  await withService(async ({ service, api, advance, logLines }) => {
    const started = (await api('POST', '/streams', { json: { url: OK } })).body;
    assert.ok(started.earlyPlaylistUrl);
    advance(70000);
    given.diag.wait('https://ok.example/secret'); // only what core knows
    assert.equal((await api('GET', '/streams/current')).body.waitingFor, undefined);
    const over = given.diag.wait('browser');
    advance(500000);
    service.tick();
    const waiting = (await api('GET', '/streams/current')).body;
    assert.deepEqual(noId(waiting), { state: 'starting', error: null, waitingFor: 'browser' });
    assert.equal(waiting.earlyPlaylistUrl, undefined);
    over();
    over();
    service.tick();
    const after = (await api('GET', '/streams/current')).body;
    assert.deepEqual(noId(after), { state: 'starting', error: null });
    assert.equal(after.earlyPlaylistUrl, started.earlyPlaylistUrl);
    advance(6000);
    service.tick();
    assert.equal((await api('GET', '/streams/current')).body.error, 'startup_timeout');
    assert.equal(logLines.find(line => line.event === 'start_timing').ms.total, 76000);
    given.diag.wait('browser')(); // of a stream that is over
  }, { openSource: arg => { given = arg; return new Promise(() => {}); } });
});

test('a browser that could not be downloaded ends the start with its own code', async () => {
  await withService(async ({ api }) => {
    await api('POST', '/streams', { json: { url: OK } });
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(noId((await api('GET', '/streams/current')).body), { state: 'failed', error: 'browser_missing' });
  }, { openSource: () => Promise.reject(Object.assign(new Error('x'), { code: 'browser_missing' })) });
});

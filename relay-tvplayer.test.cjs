const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const { PAGE_PATH, SECURITY_HEADERS, HTML, CSS, CSP, asset, parseReport } = require('./relay-tvplayer.cjs');

const TOKEN = 'a'.repeat(64);
const GOOD = { page: 1700000000000, state: 'playing', position: 12.5, muted: false, visible: true, fullscreen: true, recoveries: 3 };
const buf = json => Buffer.from(typeof json === 'string' ? json : JSON.stringify(json));

test('PAGE_PATH matches the four player routes with a 64-hex token only', () => {
  for (const name of ['player', 'player.js', 'hls.js', 'player/status']) assert.equal(PAGE_PATH.exec(`/${TOKEN}/${name}`)[2], name);
  for (const bad of [`/${'A'.repeat(64)}/player`, `/${'a'.repeat(63)}/player`, `/${TOKEN}/player/`, `/${TOKEN}/player.json`, `/${TOKEN}/live.m3u8`, `/x/${TOKEN}/player`]) {
    assert.equal(PAGE_PATH.test(bad), false, bad);
  }
});

test('parseReport returns exactly the contract fields for a valid report', () => {
  assert.deepEqual(parseReport(buf(GOOD)), GOOD);
  assert.deepEqual(parseReport(buf({ ...GOOD, state: 'left', position: 0, recoveries: 1000000, page: 0.5 })), { ...GOOD, state: 'left', position: 0, recoveries: 1000000, page: 0.5 });
  for (const state of ['loading', 'playing', 'buffering', 'paused', 'error', 'left']) assert.equal(parseReport(buf({ ...GOOD, state })).state, state);
});

test('parseReport rejects anything outside the contract', () => {
  const text = JSON.stringify(GOOD);
  const bad = [
    '', '{', 'null', '[]', '"x"', '1', '{}', JSON.stringify([GOOD]),
    text.replace('"page":1700000000000', '"page":0'), text.replace('"page":1700000000000', '"page":-5'), text.replace('"page":1700000000000', '"page":"1"'),
    text.replace('"page":1700000000000', '"page":1e999'), text.replace('"page":1700000000000', '"page":null'),
    text.replace('"position":12.5', '"position":-0.1'), text.replace('"position":12.5', '"position":1e999'), text.replace('"position":12.5', '"position":"0"'),
    text.replace('"state":"playing"', '"state":"PLAYING"'), text.replace('"state":"playing"', '"state":""'), text.replace('"state":"playing"', '"state":1'),
    text.replace('"muted":false', '"muted":0'), text.replace('"visible":true', '"visible":"yes"'), text.replace('"fullscreen":true', '"fullscreen":null'),
    text.replace('"recoveries":3', '"recoveries":3.5'), text.replace('"recoveries":3', '"recoveries":-1'), text.replace('"recoveries":3', '"recoveries":1000001'),
    text.replace('"recoveries":3', '"recoveries":"3"'), text.replace('"recoveries":3', '"recoveries":1e999'),
    text.replace(',"recoveries":3', ''), text.replace('{', '{"extra":true,'), text.replace('{', '{"__proto__":{},'),
  ];
  for (const b of bad) assert.equal(parseReport(buf(b)), null, b);
});

test('HTML has the contract structure and no URL or token', () => {
  assert.ok(HTML.startsWith('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Beamos</title>'));
  assert.ok(HTML.includes('<video id="video" muted playsinline></video><p id="note" role="status"></p>'));
  assert.ok(HTML.endsWith('<script src="hls.js"></script><script src="player.js"></script></body></html>'));
  assert.equal(/https?:|\/[0-9a-f]{64}/.test(HTML), false);
  assert.equal(HTML.includes(`<style>${CSS}</style>`), true);
});

test('CSP is exact and its style hash matches the inline style', () => {
  const hash = crypto.createHash('sha256').update(CSS).digest('base64');
  assert.equal(CSP, `default-src 'none'; script-src 'self'; style-src 'sha256-${hash}'; connect-src 'self'; media-src blob:; worker-src blob:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`);
  assert.equal(asset('player').headers['content-security-policy'], CSP);
  assert.equal(asset('player.js').headers['content-security-policy'], undefined);
});

test('assets carry type, the security headers and the vendored or page bodies', () => {
  for (const name of ['player', 'player.js', 'hls.js']) {
    const a = asset(name);
    for (const [k, v] of Object.entries(SECURITY_HEADERS)) assert.equal(a.headers[k], v);
    assert.ok(Buffer.isBuffer(a.body));
  }
  assert.equal(asset('player').type, 'text/html; charset=utf-8');
  assert.equal(asset('player.js').type, 'text/javascript; charset=utf-8');
  assert.equal(asset('hls.js').type, 'text/javascript; charset=utf-8');
  assert.equal(asset('player').body.toString(), HTML);
  assert.ok(asset('hls.js').body.equals(fs.readFileSync(require.resolve('hls.js/dist/hls.min.js'))));
  assert.equal(asset('hls.js'), asset('hls.js'));
});

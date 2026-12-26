const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const { createService } = require('./service.cjs');

const TOKEN = 'x'.repeat(40);
const OK = 'https://ok.example/watch/1';
const FIXTURES = path.join(__dirname, 'fixtures', 'tvplayer');
const FIXTURE_BYTES = Array.from({ length: 20 }, (_, i) => fs.readFileSync(path.join(FIXTURES, `${String(i).padStart(2, '0')}.ts`)));
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

let browser;
before(async () => {
  browser = await chromium.launch({ headless: true, args: ['--autoplay-policy=user-gesture-required'] });
});
after(async () => {
  await browser?.close();
});

// Starts the real service on 127.0.0.1 and feeds it fixture media, one second of it every `every` ms.
async function startRelay({ garbage = false, prefill = 6, megabytes, every = 1000 } = {}) {
  const sink = {};
  let idx = -1;
  let feeding = true;
  let timer = null;
  const openSource = ({ onSegment, onError }) => {
    Object.assign(sink, { onSegment, onError });
    return Promise.resolve({ close() {} });
  };
  const parseSource = u => {
    if (!u.startsWith('https://ok.example/')) throw Object.assign(new Error('x'), { code: 'unsupported_url' });
    return { kind: 'public', url: u };
  };
  const service = createService({
    host: '127.0.0.1', port: 0, token: TOKEN, baseUrl: 'http://192.0.2.10:18763', parseSource, openSource, log: () => {},
  });
  await service.listen();
  const base = `http://127.0.0.1:${service.server.address().port}`;
  const api = async (method, p, json) => {
    const res = await fetch(base + p, { method, headers: { authorization: `Bearer ${TOKEN}`, 'content-type': 'application/json' }, body: method === 'POST' ? JSON.stringify({ url: OK }) : JSON.stringify(json) });
    return res;
  };
  const feedOne = () => {
    if (!sink.onSegment) return;
    if (garbage) return sink.onSegment({ bytes: crypto.randomBytes(188 * 4), duration: 1, discontinuity: false });
    const next = (idx + 1) % FIXTURE_BYTES.length;
    const discontinuity = idx >= 0 && next === 0;
    idx = next;
    sink.onSegment({ bytes: FIXTURE_BYTES[next], duration: 1, discontinuity });
  };
  const relay = {
    service, base,
    async start() {
      if (megabytes) assert.equal((await api('PUT', '/buffer', { megabytes })).status, 200);
      assert.equal((await api('POST', '/streams')).status, 202);
      await until(() => sink.onSegment, 5000, 'source opened');
      for (let i = 0; i < prefill; i++) feedOne();
      timer = setInterval(() => { if (feeding) feedOne(); }, every);
      await until(async () => (await relay.snapshot()).state === 'ready', 10000, 'ready');
      return relay;
    },
    pause() { feeding = false; },
    resume() { feeding = true; },
    playerPath() { return service.playlistPath().replace(/live\.m3u8$/, 'player'); },
    async snapshot() { return (await fetch(`${base}/streams/current`, { headers: { authorization: `Bearer ${TOKEN}` } })).json(); },
    async current() { return (await relay.snapshot()).player; },
    async delete() { return (await api('DELETE', '/streams/current')).status; },
    async stop() {
      clearInterval(timer);
      await service.close();
    },
  };
  return relay;
}

async function until(fn, ms, label) {
  const end = Date.now() + ms;
  let last;
  while (Date.now() < end) {
    last = await fn();
    if (last) return last;
    await sleep(100);
  }
  assert.fail(`timed out after ${ms} ms waiting for ${label}; last ${JSON.stringify(last)}`);
}

// Advances the page clock one second at a time until check() is true, at most maxS seconds.
async function fastUntil(tv, check, maxS, label) {
  for (let i = 0; i < maxS; i++) {
    if (await check()) return i;
    await tv.page.clock.fastForward(1000);
    await sleep(100);
  }
  assert.fail(`${label}: not reached within ${maxS} s of page time`);
}

// Opens the TV page in a fresh context and records console problems and status POST times.
// Wraps getVideoPlaybackQuality so a test can freeze the count (__fqFixed) or restart it (__fqOff).
const QUALITY_WRAP = `(() => {
  const real = HTMLVideoElement.prototype.getVideoPlaybackQuality;
  if (!real) return;
  HTMLVideoElement.prototype.getVideoPlaybackQuality = function () {
    const q = real.call(this);
    const n = window.__fqFixed ?? Math.max(0, q.totalVideoFrames - (window.__fqOff || 0));
    return { totalVideoFrames: n };
  };
})();`;
// Notes in window.__segmentFatal when hls.js gives the page each fatal segment error, the event the page counts from.
const NOTE_FATAL = `(() => {
  window.__segmentFatal = [];
  let Hls;
  Object.defineProperty(window, 'Hls', { get: () => Hls, set(value) {
    Hls = value;
    const on = Hls.prototype.on;
    Hls.prototype.on = function (name, listener, context) {
      if (name === Hls.Events.ERROR) on.call(this, name, (_, data) => { if (data.fatal && /^frag/.test(data.details)) window.__segmentFatal.push(Date.now()); });
      return on.call(this, name, listener, context);
    };
  } });
})();`;
const NO_QUALITY = 'delete HTMLVideoElement.prototype.getVideoPlaybackQuality;';

async function openTv(relay, { url, clock = false, init, touch = false } = {}) {
  const context = await browser.newContext(touch ? { hasTouch: true, isMobile: true } : {});
  const page = await context.newPage();
  const errors = [];
  const posts = [];
  page.on('pageerror', e => errors.push(`pageerror: ${e.message}`));
  page.on('console', m => { if (m.type() === 'error') errors.push(`console: ${m.text()}`); });
  page.on('request', r => { if (r.url().endsWith('/player/status')) posts.push(Date.now()); });
  const lists = { ok: 0, seg: 0 };
  page.on('response', r => {
    if (r.status() !== 200) return;
    if (r.url().endsWith('live.m3u8')) lists.ok++;
    else if (/\.ts(\?|$)/.test(r.url())) lists.seg++;
  });
  if (init) await page.addInitScript(init);
  if (clock) {
    // The fake clock reports timeOrigin -1, which the page would send as an invalid report.
    await page.clock.install();
    await page.addInitScript(() => {
      const origin = Math.round(Date.now() - performance.now());
      Object.defineProperty(Performance.prototype, 'timeOrigin', { get: () => origin, configurable: true });
    });
  }
  await page.goto(url ?? relay.base + relay.playerPath());
  return { context, page, errors, posts, lists, close: () => context.close() };
}

const playing = async relay => (await relay.current())?.state === 'playing' && (await relay.current()).position > 0;

describe('relay-tvpage', { concurrency: 5 }, () => {
  for (const [seconds, options] of [[120, { prefill: 130 }], [1800, { prefill: 1830, megabytes: 128 }]]) test(`0 with a full ${seconds} s window the page starts near the live edge, not at its start`, async t => {
    const relay = await (await startRelay(options)).start();
    t.after(() => relay.stop());
    const text = await (await fetch(relay.base + relay.service.playlistPath())).text();
    assert.ok(text.match(/\.ts/g).length >= seconds);
    const oldest = Number(text.match(/(\d+)\.ts/)[1]);
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    const at = await tv.page.evaluate(() => {
      const v = document.querySelector('video');
      return { behind: v.seekable.end(0) - v.currentTime, window: v.seekable.end(0) - v.seekable.start(0) };
    });
    assert.ok(at.window > seconds - 20, `window ${at.window}`);
    assert.ok(at.behind < 12, `behind ${at.behind}`);
    const asked = await tv.page.evaluate(() => performance.getEntriesByType('resource').flatMap(e => e.name.match(/(\d+)\.ts$/)?.[1] ?? []).map(Number));
    assert.ok(asked.length > 0 && Math.min(...asked) > oldest + seconds - 20, `oldest listed ${oldest}, asked ${asked}`);
  });

  test('1 starts muted, reports playing, position advances, video decodes, no CSP or page errors', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    const first = await until(async () => ((await playing(relay)) ? relay.current() : null), 20000, 'playing');
    assert.equal(first.muted, true);
    const a = first.position;
    await until(async () => (await relay.current()).position > a + 1, 10000, 'position advances');
    assert.ok(await tv.page.evaluate(() => document.querySelector('video').videoWidth) > 0);
    const frames = () => tv.page.evaluate(() => document.querySelector('video').getVideoPlaybackQuality().totalVideoFrames);
    const f0 = await frames();
    await sleep(2000);
    assert.ok(await frames() > f0, 'decoded frames did not rise');
    assert.deepEqual(tv.errors.filter(e => /Content Security Policy|Refused/.test(e)), []);
    assert.deepEqual(tv.errors, []);
  });

  test('2 keyboard Enter turns sound and full screen on; Enter during the guard does not pause; Enter after it pauses and resumes', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await tv.page.keyboard.press('Enter');
    await until(async () => { const p = await relay.current(); return !p.muted && p.fullscreen; }, 10000, 'sound and full screen');
    await tv.page.keyboard.press('Enter');
    await sleep(800);
    assert.equal(await tv.page.evaluate(() => document.querySelector('video').paused), false);
    await sleep(2000);
    await tv.page.keyboard.press('Enter');
    await until(async () => (await relay.current()).state === 'paused', 5000, 'paused');
    await tv.page.keyboard.press('Enter');
    await until(() => playing(relay), 10000, 'resumed');
  });

  test('3 reports arrive at least every 3 s', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    const from = tv.posts.length;
    await until(() => tv.posts.length - from >= 4, 12000, 'four new reports');
    const times = tv.posts.slice(from);
    for (let i = 1; i < times.length; i++) assert.ok(times[i] - times[i - 1] < 3000, `gap ${times[i] - times[i - 1]} ms`);
    assert.ok((await relay.current()).ageMs < 3000);
  });

  test('4 stall shows buffering, and feeding again brings playback back', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    relay.pause();
    await until(async () => (await relay.current()).state === 'buffering', 15000, 'buffering');
    const at = (await relay.current()).position;
    relay.resume();
    await until(async () => { const p = await relay.current(); return p.state === 'playing' && p.position > at + 1; }, 30000, 'playing again past the stall');
  });

  test('5 a network break in the browser is recovered without a reload', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await tv.page.route(/live\.m3u8|\.ts(\?|$)/, route => route.abort());
    await sleep(12000);
    await tv.page.unroute(/live\.m3u8|\.ts(\?|$)/);
    const p = await until(async () => { const c = await relay.current(); return c.state === 'playing' && c.position > 0 ? c : null; }, 30000, 'playing after the break');
    assert.ok(p.recoveries > 0, 'no recovery counted');
  });

  test('6 garbage media ends in error and keeps reporting', async t => {
    const relay = await (await startRelay({ garbage: true })).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(async () => (await relay.current())?.state === 'error', 60000, 'error');
    const from = tv.posts.length;
    await sleep(4000);
    assert.ok(tv.posts.length > from, 'no reports after error');
  });

  test('7 a hidden page sends one last report as left and then stops', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await tv.page.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { get: () => 'hidden', configurable: true });
      Object.defineProperty(document, 'hidden', { get: () => true, configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
    });
    const p = await until(async () => { const c = await relay.current(); return c.state === 'left' ? c : null; }, 5000, 'left');
    assert.equal(p.visible, false);
    assert.equal(await tv.page.textContent('#note'), 'Stopped.');
    const from = tv.posts.length;
    await sleep(5000);
    assert.equal(tv.posts.length, from);
  });

  test('8 leaving full screen counts as left', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await tv.page.keyboard.press('Enter');
    await until(async () => (await relay.current()).fullscreen === true, 10000, 'full screen');
    await tv.page.evaluate(() => document.exitFullscreen());
    await until(async () => (await relay.current()).state === 'left', 5000, 'left');
  });

  test('9 a deleted stream shows the end and stops reporting', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    assert.equal(await relay.delete(), 200);
    await until(async () => (await tv.page.textContent('#note')) === 'The stream has ended.', 15000, 'end note');
    await sleep(500);
    const from = tv.posts.length;
    await sleep(5000);
    assert.equal(tv.posts.length, from);
  });

  test('10 a newer page load replaces an older one that is still open', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const older = await openTv(relay);
    t.after(() => older.close());
    await until(() => playing(relay), 20000, 'older playing');
    const olderPage = (await relay.current()).page;
    await sleep(1100);
    const newer = await openTv(relay, { url: relay.base + relay.playerPath() });
    t.after(() => newer.close());
    const p = await until(async () => { const c = await relay.current(); return c.page !== olderPage ? c : null; }, 20000, 'newer page reports');
    await sleep(4000);
    assert.equal((await relay.current()).page, p.page);
    assert.ok(p.page > olderPage);
  });

  test('11 the Press Play/Pause hint appears only after HINT_MS of muted playback, and goes once sound is on', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    const hint = 'Press Play/Pause on the remote for sound and full screen.';
    assert.notEqual(await tv.page.textContent('#note'), hint, 'hint shown before HINT_MS');
    await until(async () => (await tv.page.textContent('#note')) === hint, 12000, 'hint after HINT_MS');
    await tv.page.keyboard.press('Enter');
    await until(async () => (await tv.page.textContent('#note')) !== hint, 5000, 'hint gone with sound');
  });

  test('12 pagehide sends left at once, even while an earlier POST is still in flight', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    let held = null;
    await tv.page.route('**/player/status', route => { if (!held) held = route; else route.continue(); });
    await until(() => held, 10000, 'a held report');
    const sentAt = Date.now();
    await tv.page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
    await until(async () => (await relay.current()).state === 'left', 2000, 'left at once after pagehide');
    assert.ok(Date.now() - sentAt < 2000);
  });


  test('13 a held segment stall stays buffering while nudges fire, and plays again once segments return', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    const held = [];
    const hold = /\.ts(\?|$)/;
    await tv.page.route(hold, route => { held.push(route); });
    await until(async () => (await relay.current()).state === 'buffering', 15000, 'buffering');
    const before = (await relay.current()).recoveries;
    const seen = [];
    for (let i = 0; i < 24; i++) {
      await sleep(500);
      seen.push((await relay.current()).state);
    }
    assert.ok(seen.every(s => s === 'buffering'), `states while segments held: ${seen.join(',')}`);
    const after = (await relay.current()).recoveries;
    assert.ok(after > before, `no nudge while held: recoveries ${before} -> ${after}`);
    await tv.page.unroute(hold);
    for (const route of held) route.abort().catch(() => {});
    const at = (await relay.current()).position;
    await until(async () => { const c = await relay.current(); return c.state === 'playing' && c.position > at + 1; }, 30000, 'playing again after release');
  });

  test('14 a recovered network error does not carry over: 60 s of play-free time, then a new break is retried', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay, { clock: true });
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    const hold = /\.ts(\?|$)|live\.m3u8/;
    const breakFor = async (ms, check) => {
      await tv.page.route(hold, route => route.abort());
      for (let i = 0; i < ms / 1000; i++) {
        await tv.page.clock.fastForward(1000);
        await sleep(100);
        if (check && (await check())) return true;
      }
      return false;
    };
    // first break: fatal network errors make the page retry; network comes back
    await breakFor(120000, async () => (await relay.current()).recoveries > 0);
    await tv.page.unroute(hold);
    await until(async () => { await tv.page.clock.fastForward(1000); return (await relay.current()).state === 'playing'; }, 60000, 'playing after first break');
    await tv.page.evaluate(() => document.querySelector('video').pause());
    await tv.page.clock.fastForward(61000);
    await tv.page.evaluate(() => document.querySelector('video').play());
    await until(async () => { await tv.page.clock.fastForward(1000); await sleep(100); return (await relay.current()).state === 'playing'; }, 30000, 'playing after pause');
    // second break: must retry, not give up at once
    const errored = await breakFor(20000, async () => (await relay.current()).state === 'error');
    assert.equal(errored, false, 'second break reported error without a retry');
    await tv.page.unroute(hold);
    await until(async () => { await tv.page.clock.fastForward(1000); return (await relay.current()).state === 'playing'; }, 60000, 'playing after second break');
  });

  test('15 a continuous break longer than 60 s ends in error', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay, { clock: true });
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    const hold = /\.ts(\?|$)|live\.m3u8/;
    await tv.page.route(hold, route => route.abort());
    let ms = 0;
    while (ms < 300000 && (await relay.current()).state !== 'error') {
      await tv.page.clock.fastForward(1000);
      await sleep(100);
      ms += 1000;
    }
    assert.equal((await relay.current()).state, 'error', `no error after ${ms} ms`);
    assert.ok(ms >= 60000, `error after only ${ms} ms`);
    await tv.page.unroute(hold);
  });

  test('16 two playlist blips more than 60 s apart, with no segment in between, both recover', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay, { clock: true });
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    relay.pause();
    await tv.page.evaluate(() => document.querySelector('video').pause());
    const lists = /live\.m3u8/;
    const blip = async () => {
      const before = (await relay.current()).recoveries;
      await tv.page.route(lists, route => route.abort());
      await fastUntil(tv, async () => {
        const c = await relay.current();
        if (c.state === 'error') assert.fail('a playlist blip ended in error without a retry');
        return c.recoveries > before;
      }, 120, 'a fatal playlist error');
      await tv.page.unroute(lists);
      const ok = tv.lists.ok;
      await fastUntil(tv, () => tv.lists.ok > ok, 120, 'a playlist loads again');
    };
    await blip();
    await tv.page.clock.fastForward(61000);
    await blip();
    assert.notEqual((await relay.current()).state, 'error');
    relay.resume();
    await tv.page.evaluate(() => document.querySelector('video').play());
    await fastUntil(tv, async () => (await relay.current()).state === 'playing', 120, 'playing again');
  });

  test('17 playlists work but every segment fails: error no earlier than 60 s and no later than 130 s after the outage starts', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay, { clock: true, init: NOTE_FATAL });
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await tv.page.route(/\.ts(\?|$)/, route => route.abort());
    let started = false;
    let lists0 = 0;
    let segs0 = 0;
    await fastUntil(tv, async () => {
      if (!started && await tv.page.evaluate(() => window.__segmentFatal.length > 0)) {
        started = true;
        lists0 = tv.lists.ok;
        segs0 = tv.lists.seg;
      }
      return (await relay.current()).state === 'error';
    }, 300, 'error');
    assert.ok(started, 'no segment failed');
    // Both ends are the events themselves: a poll sees the first one up to a report later, which measures too little.
    const fatal = await tv.page.evaluate(() => window.__segmentFatal);
    const secs = (fatal.at(-1) - fatal[0]) / 1000;
    assert.ok(secs >= 60, `error only ${secs} s after the first segment failure`);
    assert.ok(secs <= 130, `error ${secs} s after the first segment failure, more than 130 s`);
    assert.equal(tv.lists.seg, segs0, 'a segment loaded during the outage');
    assert.ok(tv.lists.ok > lists0, 'playlists did not keep loading');
  });

  test('18 a frozen picture that is nudged never reads playing, and started stays false at launch', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay, { init: "window.__fqFixed = 0;" + QUALITY_WRAP });
    t.after(() => tv.close());
    // wait for real media, so a passing result cannot come from a video that never loaded
    await until(() => tv.page.evaluate(() => document.querySelector('video').readyState >= 3), 20000, 'readyState >= 3');
    const start = await tv.page.evaluate(() => document.querySelector('video').currentTime);
    await tv.page.evaluate(() => { const v = document.querySelector('video'); setInterval(() => { v.currentTime += 0.2; }, 700); });
    const seen = [];
    for (let i = 0; i < 16; i++) { await sleep(500); seen.push((await relay.current()).state); }
    assert.ok(seen.every(s => s === 'loading'), `states with a frozen picture from launch: ${seen.join(',')}`);
    assert.ok(await tv.page.evaluate(() => document.querySelector('video').currentTime) > start, 'currentTime did not move');
  });

  test('19 a picture that freezes mid-play and is nudged stops reading playing', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay, { init: QUALITY_WRAP });
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await tv.page.evaluate(() => {
      const v = document.querySelector('video');
      window.__fqFixed = v.getVideoPlaybackQuality().totalVideoFrames;
      setInterval(() => { v.currentTime += 0.2; }, 700);
    });
    await sleep(2000);
    const seen = [];
    for (let i = 0; i < 16; i++) { await sleep(500); seen.push((await relay.current()).state); }
    assert.ok(seen.every(s => s !== 'playing'), `states after the freeze: ${seen.join(',')}`);
  });

  test('20 without a frame counter, playback still reads playing', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay, { init: NO_QUALITY });
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
  });

  test('21 a frame counter that restarts lower reads playing again within 2 s, with no nudge', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay, { init: QUALITY_WRAP });
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await sleep(8000); // enough frames counted before the restart
    const recoveries = (await relay.current()).recoveries;
    await tv.page.evaluate(() => { window.__fqOff = document.querySelector('video').getVideoPlaybackQuality().totalVideoFrames; });
    const seen = [];
    for (let i = 0; i < 24; i++) {
      await sleep(250);
      seen.push((await relay.current()).state);
    }
    assert.ok(seen.every(s => s === 'playing'), `states after the counter restarts: ${seen.join(',')}`);
    assert.equal((await relay.current()).recoveries, recoveries, 'a nudge fired on the counter restart');
  });

  test('22 nudges inside buffered data on a frozen picture: buffering is reached, and playing is never reported again', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await sleep(4000);
    await tv.page.evaluate(() => {
      const v = document.querySelector('video');
      v.playbackRate = 0;
      const steps = [0.1, 0.2, 0.3, 0.1, 0.2, 0.3, 0.1, 0.2, 0.3, 0.1];
      let k = 0;
      const id = setInterval(() => { if (k < steps.length) v.currentTime += steps[k++]; else clearInterval(id); }, 700);
    });
    const seen = [];
    for (let i = 0; i < 24; i++) {
      await sleep(500);
      seen.push((await relay.current()).state);
    }
    const first = seen.indexOf('buffering');
    assert.ok(first >= 0, `never reached buffering: ${seen.join(',')}`);
    assert.ok(seen.slice(first).every(x => x !== 'playing'), `playing again during the nudges: ${seen.join(',')}`);
  });

  const paused = tv => tv.page.evaluate(() => document.querySelector('video').paused);
  const soundAndFull = async relay => { const p = await relay.current(); return !p.muted && p.fullscreen; };

  test('23 a click anywhere acts like Select: sound and full screen, nothing during the guard, then pause and resume', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await tv.page.mouse.click(640, 360);
    await until(() => soundAndFull(relay), 10000, 'sound and full screen');
    await tv.page.mouse.click(640, 360);
    await sleep(800);
    assert.equal(await paused(tv), false);
    await sleep(2000);
    await tv.page.mouse.click(5, 5);
    await until(async () => (await relay.current()).state === 'paused', 5000, 'paused');
    await tv.page.mouse.click(640, 360);
    await until(() => playing(relay), 10000, 'resumed');
  });

  test('24 the MediaPlayPause key turns sound and full screen on, then pauses and resumes', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await tv.page.keyboard.press('MediaPlayPause');
    await until(() => soundAndFull(relay), 10000, 'sound and full screen');
    await sleep(2500);
    await tv.page.keyboard.press('MediaPlayPause');
    await until(async () => (await relay.current()).state === 'paused', 5000, 'paused');
    await tv.page.keyboard.press('MediaPlayPause');
    await until(() => playing(relay), 10000, 'resumed');
  });

  test('25 one press that arrives as a key and a click acts once, in either order', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await tv.page.keyboard.press('Enter');
    await until(() => soundAndFull(relay), 10000, 'sound and full screen');
    await sleep(2500);
    await tv.page.keyboard.press('Enter');
    await tv.page.mouse.click(640, 360);
    await sleep(500);
    assert.equal(await paused(tv), true, 'key then click did not leave the video paused');
    await sleep(1500);
    await tv.page.mouse.click(640, 360);
    await tv.page.keyboard.press('Enter');
    await sleep(500);
    assert.equal(await paused(tv), false, 'click then key did not leave the video playing');
  });

  test('26 Back out of full screen reports left while visible and says it is returning, then falls back to Stopped.', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    await tv.page.keyboard.press('Enter');
    await until(async () => (await relay.current()).fullscreen === true, 10000, 'full screen');
    await tv.page.evaluate(() => document.exitFullscreen());
    const p = await until(async () => { const c = await relay.current(); return c.state === 'left' ? c : null; }, 5000, 'left');
    assert.equal(p.visible, true);
    const note = () => tv.page.textContent('#note');
    assert.equal(await note(), 'Returning to the home screen…');
    await sleep(7000);
    assert.equal(await note(), 'Returning to the home screen…');
    await until(async () => (await note()) === 'Stopped.', 6000, 'the fallback note');
  });

  test('27 a touch tap in full screen acts once: it pauses, and the next one resumes', async t => {
    const relay = await (await startRelay()).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay, { touch: true });
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    const { x, y } = await tv.page.evaluate(() => ({ x: innerWidth / 2, y: innerHeight / 2 }));
    await tv.page.touchscreen.tap(x, y);
    await until(() => soundAndFull(relay), 10000, 'sound and full screen');
    await sleep(2500);
    await tv.page.touchscreen.tap(x, y);
    await sleep(500);
    assert.equal(await paused(tv), true);
    await tv.page.touchscreen.tap(x, y);
    await until(() => playing(relay), 10000, 'resumed');
  });

  test('28 a pause longer than the whole playlist keeps the picture still and loads no more; Play then goes to live', async t => {
    const relay = await (await startRelay({ every: 200 })).start();
    t.after(() => relay.stop());
    const tv = await openTv(relay);
    t.after(() => tv.close());
    await until(() => playing(relay), 20000, 'playing');
    const key = name => tv.page.evaluate(name => document.dispatchEvent(new KeyboardEvent('keydown', { key: name })), name);
    const look = () => tv.page.evaluate(() => {
      const v = document.querySelector('video');
      return { at: v.currentTime, end: v.seekable.end(0), seeks: window.__seeks };
    });
    await key('MediaPause');
    await until(async () => (await relay.current()).state === 'paused', 5000, 'paused');
    await tv.page.evaluate(() => { window.__seeks = 0; document.querySelector('video').addEventListener('seeking', () => { window.__seeks++; }); });
    const first = await look();
    await until(async () => (await look()).end > first.at + 60, 20000, 'the pause passes the limit');
    const segments = tv.lists.seg;
    const lists = tv.lists.ok;
    await until(async () => {
      assert.equal((await relay.current()).state, 'paused');
      const v = await look();
      assert.equal(v.at, first.at, 'the position moved during the pause');
      return v.end > first.at + 140; // the playlist lists 120 s
    }, 40000, 'the paused place leaves the playlist');
    await sleep(2000);
    assert.equal((await look()).at, first.at);
    assert.equal((await look()).seeks, 0);
    assert.equal(tv.lists.seg, segments, 'segments were loaded during the pause');
    assert.ok(tv.lists.ok > lists, 'the playlist did not keep loading');
    relay.pause(); // so that live stands still
    await key('MediaPlay');
    await until(async () => { const v = await look(); return v.end - v.at < 12; }, 5000, 'at live');
    await until(() => playing(relay), 10000, 'playing again');
  });
});

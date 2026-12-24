const test = require('node:test');
const assert = require('node:assert/strict');
const { parseSource, checkInput, openSource, findCandidates, relayCandidates, looksLikeHls, VALIDATE } = require('./relay-source.cjs');

const coded = code => Object.assign(new Error(code), { code });
const ts = seed => { const b = Buffer.alloc(188 * 2, seed); b[0] = 0x47; b[188] = 0x47; return b; };
const MEDIA = '#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:10\n#EXTINF:4.0,\na.ts\n#EXTINF:4.0,\nb.ts\n#EXTINF:3.5,\nc.ts\n';
const FAKE_CHROMIUM = { name: 'fake-chromium' };

// Map of URL -> Buffer | Error, then each live source's serve(url). Unknown URLs reject with http_status. Records every call.
function fakeFetch(entries, ...sources) {
  const map = new Map(Object.entries(entries));
  const calls = [];
  const fetch = async (url, opts) => {
    calls.push({ url, opts });
    const live = sources.map(src => src.serve(url)).find(Boolean);
    if (live) return { url, status: 200, contentType: '', body: live };
    if (!map.has(url)) throw coded('http_status');
    const v = map.get(url);
    if (v instanceof Error) throw v;
    return { url, status: 200, contentType: '', body: v };
  };
  return Object.assign(fetch, { calls });
}

function sinks() {
  const segs = [], errors = [];
  return { segs, errors, onSegment: s => segs.push(s), onError: c => errors.push(c) };
}

async function waitFor(pred, ms = 2000) {
  const end = Date.now() + ms;
  while (!pred() && Date.now() < end) await new Promise(r => setTimeout(r, 10));
}

// A synthetic live playlist under `dir` that gains one segment per fetch (1 s target, so relayHls refreshes every second).
// mode: live | frozen (sequence never moves) | repeat (sequence moves, bytes repeat) | ended (ENDLIST) | encrypted (AES-128 key).
function liveSource(dir, { mode = 'live', seed = 0 } = {}) {
  let fetches = 0;
  const playlist = dir + 'index.m3u8';
  const body = () => {
    const first = mode === 'frozen' ? 10 : 10 + fetches++;
    const key = mode === 'encrypted' ? '#EXT-X-KEY:METHOD=AES-128,URI="k"\n' : '';
    const end = mode === 'ended' ? '#EXT-X-ENDLIST\n' : '';
    return `#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:${first}\n${key}` + [0, 1, 2].map(i => `#EXTINF:1.0,\nseg${first + i}.ts\n`).join('') + end;
  };
  return {
    playlist,
    bytes: seq => ts(mode === 'repeat' ? seed : seed + seq),
    serve(url) {
      if (url === playlist) return Buffer.from(body());
      const m = url.startsWith(dir) && url.slice(dir.length).match(/^seg(\d+)\.ts$/);
      return m ? ts(mode === 'repeat' ? seed : seed + Number(m[1])) : null;
    },
  };
}

const throwing = name => () => { throw new Error(`${name} must not be called`); };

test('parseSource accepts nothing unless publicHttps is on', () => {
  const rejected = [
    'https://example.com/live.m3u8', 'http://site.example/watch/x', 'https://u:p@site.example/watch/x',
    'https://site.example:8443/watch/x', 'https://site.example/watch/x?y=1', 'https://site.example/other/x',
    'https://evil.site.example/watch/x', 5, 'x'.repeat(3000), 'not a url', 'https://site.example/watch/x',
  ];
  for (const input of rejected) {
    assert.throws(() => parseSource(input), e => e.code === 'unsupported_url' && e.message === 'unsupported_url');
  }
});

test('parseSource publicHttps accepts public https', () => {
  assert.deepEqual(parseSource('https://cdn.example/live/index.m3u8?token=a', { publicHttps: true }), { kind: 'public', url: 'https://cdn.example/live/index.m3u8?token=a' });
  assert.deepEqual(parseSource('https://news.example/live#player', { publicHttps: true }), { kind: 'public', url: 'https://news.example/live' });
  const rejected = [
    'http://cdn.example/', 'https://127.0.0.1/', 'https://192.168.1.10/x.m3u8', 'https://localhost/',
    'https://nas.local/', 'https://cdn.example:8443/', 'https://u:p@cdn.example/',
  ];
  for (const input of rejected) {
    assert.throws(() => parseSource(input, { publicHttps: true }), e => e.code === 'unsupported_url' && e.message === 'unsupported_url');
  }
});

test('looksLikeHls detects the playlist header after an optional BOM and whitespace', () => {
  assert.equal(looksLikeHls(Buffer.from('#EXTM3U\n')), true);
  assert.equal(looksLikeHls(Buffer.from('\uFEFF  #EXTM3U\n', 'utf8')), true);
  assert.equal(looksLikeHls(Buffer.from('<!doctype html>')), false);
});

test('direct HLS relays segments relative to the probe URL and reuses the probe body', async () => {
  const PROBE = 'https://cdn.example/live/index.m3u8';
  const fetch = fakeFetch({
    [PROBE]: Buffer.from(MEDIA),
    'https://cdn.example/live/a.ts': ts(1), 'https://cdn.example/live/b.ts': ts(2), 'https://cdn.example/live/c.ts': ts(3),
  });
  const s = sinks();
  const h = await openSource({ source: parseSource(PROBE, { publicHttps: true }), ...s, fetch, chromium: undefined, discover: throwing('discover') });
  try {
    await waitFor(() => s.segs.length >= 3);
    assert.deepEqual(s.segs.map(x => x.duration), [4, 4, 3.5]);
    assert.deepEqual(s.segs.map(x => x.bytes), [ts(1), ts(2), ts(3)]);
    assert.equal(fetch.calls.filter(c => c.url === PROBE).length, 1);
    assert.deepEqual(s.errors, []);
  } finally {
    await h.close();
  }
});

test('master playlist with relative variants plays the highest bandwidth variant', async () => {
  const PROBE = 'https://cdn.example/live/master.m3u8';
  const MASTER = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlo/index.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=5000000\nhi/index.m3u8\n';
  const fetch = fakeFetch({
    [PROBE]: Buffer.from(MASTER),
    'https://cdn.example/live/hi/index.m3u8': Buffer.from(MEDIA),
    'https://cdn.example/live/hi/a.ts': ts(1), 'https://cdn.example/live/hi/b.ts': ts(2), 'https://cdn.example/live/hi/c.ts': ts(3),
  });
  const s = sinks();
  const h = await openSource({ source: { kind: 'public', url: PROBE }, ...s, fetch, chromium: undefined, discover: throwing('discover') });
  try {
    await waitFor(() => s.segs.length >= 3);
    assert.equal(s.segs.length, 3);
    const segUrls = fetch.calls.map(c => c.url).filter(u => u.endsWith('.ts'));
    assert.deepEqual(segUrls, ['https://cdn.example/live/hi/a.ts', 'https://cdn.example/live/hi/b.ts', 'https://cdn.example/live/hi/c.ts']);
  } finally {
    await h.close();
  }
});

test('webpage without HLS is discovered and the playlist and segments are fetched by Node', async () => {
  const PAGE = 'https://news.example/live';
  const src = liveSource('https://cdn2.example/x/');
  const fetch = fakeFetch({ [PAGE]: Buffer.from('<!doctype html><video>') }, src);
  const discoverCalls = [];
  const discover = async args => { discoverCalls.push(args); return src.playlist; };
  const s = sinks();
  // A single candidate has no alternative, so it is handed on at its first fresh segment.
  const h = await openSource({ source: { kind: 'public', url: PAGE }, ...s, fetch, chromium: FAKE_CHROMIUM, discover });
  try {
    assert.equal(discoverCalls.length, 1);
    assert.equal(discoverCalls[0].url, PAGE);
    assert.strictEqual(discoverCalls[0].chromium, FAKE_CHROMIUM);
    assert.deepEqual(s.segs.map(x => x.backlog), [true, true, true, false]);
    assert.deepEqual(s.segs.map(x => x.bytes), [10, 11, 12, 13].map(src.bytes));
    assert.ok(fetch.calls.some(c => c.url === 'https://cdn2.example/x/seg13.ts'));
  } finally {
    await h.close();
  }
});

test('probe too_large falls through to webpage discovery', async () => {
  const PAGE = 'https://news.example/big';
  const src = liveSource('https://cdn2.example/x/');
  const fetch = fakeFetch({ [PAGE]: coded('too_large') }, src);
  const discoverCalls = [];
  const s = sinks();
  const h = await openSource({ source: { kind: 'public', url: PAGE }, ...s, fetch, chromium: FAKE_CHROMIUM, discover: async a => { discoverCalls.push(a); return [src.playlist]; } });
  try {
    assert.deepEqual(discoverCalls.map(a => a.url), [PAGE]);
    assert.equal(s.segs.length, 4);
  } finally {
    await h.close();
  }
});

test('frozen and repeated-bytes candidates are rejected and the advancing one is committed after three fresh segments', async () => {
  const PAGE = 'https://news.example/multi';
  const frozen = liveSource('https://b.example/', { mode: 'frozen', seed: 100 });
  const repeat = liveSource('https://c.example/', { mode: 'repeat', seed: 150 });
  const live = liveSource('https://d.example/', { seed: 200 });
  const spare = liveSource('https://e.example/', { seed: 30 });
  const fetch = fakeFetch({ [PAGE]: Buffer.from('<html></html>') }, frozen, repeat, live, spare);
  const s = sinks();
  const h = await openSource({ source: { kind: 'public', url: PAGE }, ...s, fetch, chromium: FAKE_CHROMIUM, stallMs: 2500, discover: async () => [frozen.playlist, repeat.playlist, live.playlist, spare.playlist] });
  try {
    // Nothing from a rejected candidate reaches the sink: three backlog and three fresh segments, all from the live one.
    assert.deepEqual(s.segs.map(x => x.backlog), [true, true, true, false, false, false]);
    assert.deepEqual(s.segs.map(x => x.bytes), [10, 11, 12, 13, 14, 15].map(live.bytes));
    assert.deepEqual(s.errors, []);
    assert.equal(fetch.calls.some(c => c.url.startsWith('https://e.example/')), false);
    const rejected = ['https://b.example/', 'https://c.example/'];
    const before = fetch.calls.filter(c => rejected.some(d => c.url.startsWith(d))).length;
    await new Promise(r => setTimeout(r, 1500));
    assert.equal(fetch.calls.filter(c => rejected.some(d => c.url.startsWith(d))).length, before);
    assert.ok(s.segs.length > 6);
  } finally {
    await h.close();
  }
});

test('when every candidate fails, the top-ranked candidate\'s error is reported and nothing is relayed', async () => {
  const PAGE = 'https://news.example/none-live';
  const enc = liveSource('https://a.example/', { mode: 'encrypted' });
  const ended = liveSource('https://b.example/', { mode: 'ended' });
  const fetch = fakeFetch({ [PAGE]: Buffer.from('<html></html>') }, enc, ended);
  const s = sinks();
  await assert.rejects(
    openSource({ source: { kind: 'public', url: PAGE }, ...s, fetch, chromium: FAKE_CHROMIUM, stallMs: 1500, discover: async () => [enc.playlist, ended.playlist] }),
    e => e.code === 'encrypted_media',
  );
  assert.deepEqual(s.segs, []);
  assert.deepEqual(s.errors, []);
});

test('candidates are deduped, unsafe ones dropped, at most VALIDATE.candidates tried, and late callbacks of a rejected one are ignored', async () => {
  const PAGE = 'https://news.example/fake';
  const fetch = fakeFetch({ [PAGE]: Buffer.from('<html></html>') });
  const seg = (n, backlog) => ({ bytes: ts(n), duration: 1, discontinuity: false, backlog });
  const tried = [];
  let late;
  const relay = ({ url, onSegment, onError }) => {
    tried.push(url);
    const handle = { closed: false, async close() { handle.closed = true; } };
    setImmediate(() => {
      if (url.endsWith('/bad.m3u8')) {
        onSegment(seg(1, true));
        onError('unsupported_media');
        late = () => { onSegment(seg(2, false)); onSegment(seg(3, false)); onSegment(seg(4, false)); onError('source_unavailable'); };
      } else {
        for (const n of [10, 10, 11, 12, 13]) onSegment(seg(n, n === 10));
      }
    });
    return handle;
  };
  const s = sinks();
  const list = ['https://cdn.example/bad.m3u8', 'https://cdn.example/bad.m3u8', 'http://cdn.example/x.m3u8', 'https://10.0.0.1/x.m3u8', 42, 'https://cdn.example/good.m3u8', 'https://cdn.example/3.m3u8', 'https://cdn.example/4.m3u8', 'https://cdn.example/5.m3u8'];
  const h = await openSource({ source: { kind: 'public', url: PAGE }, ...s, fetch, chromium: FAKE_CHROMIUM, discover: async () => list, relay });
  late();
  assert.deepEqual(tried, ['https://cdn.example/bad.m3u8', 'https://cdn.example/good.m3u8']);
  assert.deepEqual(s.segs.map(x => x.bytes), [10, 11, 12, 13].map(ts));
  assert.deepEqual(s.errors, []);
  await h.close();

  // Only the first VALIDATE.candidates are tried; the last one tried is handed on at its first fresh segment.
  const t2 = [];
  const failing = ({ url, onError }) => { t2.push(url); setImmediate(() => onError('not_live')); return { async close() {} }; };
  await assert.rejects(
    openSource({ source: { kind: 'public', url: PAGE }, ...sinks(), fetch, chromium: FAKE_CHROMIUM, discover: async () => [...Array(VALIDATE.candidates + 2)].map((_, i) => `https://cdn.example/${i}.m3u8`), relay: failing }),
    e => e.code === 'not_live',
  );
  assert.equal(t2.length, VALIDATE.candidates);
});

test('abort while validating a candidate rejects with source_error and stops its relay', async () => {
  const PAGE = 'https://news.example/abort-validate';
  const frozen = liveSource('https://b.example/', { mode: 'frozen' });
  const fetch = fakeFetch({ [PAGE]: Buffer.from('<html></html>') }, frozen);
  const ac = new AbortController();
  const s = sinks();
  const p = openSource({ source: { kind: 'public', url: PAGE }, ...s, fetch, chromium: FAKE_CHROMIUM, signal: ac.signal, discover: async () => [frozen.playlist] });
  await waitFor(() => fetch.calls.some(c => c.url.endsWith('.ts')));
  ac.abort();
  await assert.rejects(p, e => e.code === 'source_error');
  const calls = fetch.calls.length;
  await new Promise(r => setTimeout(r, 1200));
  assert.ok(fetch.calls.length <= calls + 1);
  assert.deepEqual(s.segs, []);
});

test('discovery finding nothing rejects with no_stream_found', async () => {
  const PAGE = 'https://news.example/none';
  const fetch = fakeFetch({ [PAGE]: Buffer.from('<html></html>') });
  await assert.rejects(
    openSource({ source: { kind: 'public', url: PAGE }, ...sinks(), fetch, chromium: FAKE_CHROMIUM, discover: async () => null }),
    e => e.code === 'no_stream_found' && e.message === 'no_stream_found',
  );
});

test('probe failures map to blocked_address or source_unavailable', async () => {
  const cases = [
    [coded('blocked_address'), 'blocked_address'],
    [coded('too_many_redirects'), 'blocked_address'],
    [coded('timeout'), 'source_unavailable'],
  ];
  for (const [probeErr, expected] of cases) {
    const PROBE = 'https://cdn.example/live/index.m3u8';
    const fetch = fakeFetch({ [PROBE]: probeErr });
    await assert.rejects(
      openSource({ source: { kind: 'public', url: PROBE }, ...sinks(), fetch, chromium: FAKE_CHROMIUM, discover: throwing('discover') }),
      e => e.code === expected && e.message === expected,
    );
  }
});

test('encrypted playlist reports encrypted_media and relays nothing', async () => {
  const PROBE = 'https://cdn.example/live/enc.m3u8';
  const ENC = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k"\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\na.ts\n';
  const fetch = fakeFetch({ [PROBE]: Buffer.from(ENC), 'https://cdn.example/live/a.ts': ts(1) });
  const s = sinks();
  const h = await openSource({ source: { kind: 'public', url: PROBE }, ...s, fetch, chromium: undefined, discover: throwing('discover') });
  try {
    await waitFor(() => s.errors.length > 0);
    assert.deepEqual(s.errors, ['encrypted_media']);
    assert.equal(s.segs.length, 0);
  } finally {
    await h.close();
  }
});

test('no request carries credentials and fetch only receives maxBytes', async () => {
  const PROBE = 'https://cdn.example/live/index.m3u8?token=a';
  const fetch = fakeFetch({
    [PROBE]: Buffer.from(MEDIA),
    'https://cdn.example/live/a.ts': ts(1), 'https://cdn.example/live/b.ts': ts(2), 'https://cdn.example/live/c.ts': ts(3),
  });
  const s = sinks();
  const h = await openSource({ source: parseSource(PROBE, { publicHttps: true }), ...s, fetch, chromium: undefined, discover: throwing('discover') });
  try {
    await waitFor(() => s.segs.length >= 3);
    assert.ok(fetch.calls.length >= 4);
    for (const c of fetch.calls) {
      const u = new URL(c.url);
      assert.equal(u.username, '');
      assert.equal(u.password, '');
      assert.deepEqual(Object.keys(c.opts), ['maxBytes']);
    }
  } finally {
    await h.close();
  }
});

test('signal is passed through to discover', async () => {
  const ac = new AbortController();
  const discoverSignals = [];

  const PAGE = 'https://news.example/sig';
  const fetch = fakeFetch({ [PAGE]: Buffer.from('<html></html>') });
  await assert.rejects(
    openSource({ source: { kind: 'public', url: PAGE }, ...sinks(), fetch, chromium: FAKE_CHROMIUM, signal: ac.signal, discover: async args => { discoverSignals.push(args.signal); return null; } }),
    e => e.code === 'no_stream_found',
  );
  assert.strictEqual(discoverSignals[0], ac.signal);
});

test('abort during discovery rejects with source_error and fetches no discovered URL', async () => {
  const PAGE = 'https://news.example/slow';
  const PLAYLIST = 'https://cdn2.example/x/playlist.m3u8';
  const fetch = fakeFetch({ [PAGE]: Buffer.from('<html></html>'), [PLAYLIST]: Buffer.from(MEDIA) });
  const ac = new AbortController();
  // Resolves with a playlist only after abort, so the post-discover check is what must stop the relay.
  const discover = ({ signal }) => new Promise(resolve => signal.addEventListener('abort', () => resolve(PLAYLIST), { once: true }));
  const p = openSource({ source: { kind: 'public', url: PAGE }, ...sinks(), fetch, chromium: FAKE_CHROMIUM, discover, signal: ac.signal });
  await waitFor(() => fetch.calls.some(c => c.url === PAGE));
  ac.abort();
  await assert.rejects(p, e => e.code === 'source_error');
  assert.equal(fetch.calls.some(c => c.url === PLAYLIST), false);
});

test('abort after a direct HLS source resolves closes the relay', async () => {
  const PROBE = 'https://cdn.example/live/index.m3u8';
  const fetch = fakeFetch({
    [PROBE]: Buffer.from(MEDIA),
    'https://cdn.example/live/a.ts': ts(1), 'https://cdn.example/live/b.ts': ts(2), 'https://cdn.example/live/c.ts': ts(3),
  });
  const ac = new AbortController();
  const s = sinks();
  const h = await openSource({ source: parseSource(PROBE, { publicHttps: true }), ...s, fetch, chromium: undefined, discover: throwing('discover'), signal: ac.signal });
  await waitFor(() => s.segs.length >= 3);
  assert.ok(fetch.calls.length >= 4);
  ac.abort();
  const callsAtAbort = fetch.calls.length;
  await new Promise(r => setTimeout(r, 1200));
  assert.equal(fetch.calls.length, callsAtAbort);
  await h.close();
});

test('unknown source kind is rejected with source_error', async () => {
  await assert.rejects(openSource({ source: { kind: 'other', url: 'https://cdn.example/' }, ...sinks() }), e => e.code === 'source_error');
});

test('checkInput returns the URL for a good link and rejects basic failures', () => {
  assert.equal(checkInput('https://cdn.example/x.m3u8?a=1#f').href, 'https://cdn.example/x.m3u8?a=1#f');
  for (const input of ['http://cdn.example/', 'https://u:p@cdn.example/', 'https://cdn.example:8443/', 5, 'x'.repeat(3000), 'not a url']) {
    assert.throws(() => checkInput(input), e => e.code === 'unsupported_url');
  }
});

test('findCandidates forwards timeoutMs only when given, dedupes, drops unsafe URLs and caps at VALIDATE.candidates', async () => {
  const seen = [];
  const discover = async args => { seen.push(args); return ['https://a.example/1.m3u8', 'https://a.example/1.m3u8', 'http://a.example/x.m3u8', 'https://10.0.0.1/x.m3u8', 42, 'https://a.example/2.m3u8', 'https://a.example/3.m3u8', 'https://a.example/4.m3u8', 'https://a.example/5.m3u8']; };
  const out = await findCandidates({ url: 'https://news.example/p', chromium: FAKE_CHROMIUM, discover });
  assert.deepEqual(out, ['https://a.example/1.m3u8', 'https://a.example/2.m3u8', 'https://a.example/3.m3u8', 'https://a.example/4.m3u8']);
  assert.equal('timeoutMs' in seen[0], false);
  await findCandidates({ url: 'https://news.example/p', chromium: FAKE_CHROMIUM, discover, timeoutMs: 5000 });
  assert.equal(seen[1].timeoutMs, 5000);
});

test('findCandidates throws source_error when aborted during discovery', async () => {
  const ac = new AbortController();
  await assert.rejects(
    findCandidates({ url: 'https://news.example/p', chromium: FAKE_CHROMIUM, signal: ac.signal, discover: async () => { ac.abort(); return ['https://a.example/1.m3u8']; } }),
    e => e.code === 'source_error',
  );
});

test('relayCandidates with no candidates rejects with no_stream_found', async () => {
  await assert.rejects(relayCandidates({ candidates: [], onSegment: () => {}, onError: () => {} }), e => e.code === 'no_stream_found');
});

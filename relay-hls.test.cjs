const test = require('node:test');
const assert = require('node:assert/strict');
const { parsePlaylist, relayHls, isMpegTs } = require('./relay-hls.cjs');

const BASE = 'https://cdn.example/live/index.m3u8';
const HIGH = 'https://cdn.example/live/high.m3u8';
const MASTER = 'https://cdn.example/live/master.m3u8';
const seg = n => `https://cdn.example/live/s${n}.ts`;
const err = code => Object.assign(new Error(code), { code });
const ts = seed => { const b = Buffer.alloc(188 * 2, seed % 256); b[0] = 0x47; b[188] = 0x47; return b; };
const SEGS = Object.fromEntries(Array.from({ length: 20 }, (_, n) => [seg(n), ts(n)]));
// media playlist with segments seq..seq+count-1, duration = seq + 0.5
const media = (seq, count, tail = []) => ['#EXTM3U', '#EXT-X-TARGETDURATION:1', `#EXT-X-MEDIA-SEQUENCE:${seq}`,
  ...Array.from({ length: count }, (_, i) => [`#EXTINF:${seq + i + 0.5},`, `s${seq + i}.ts`]).flat(), ...tail].join('\n');

function fakeFetch(map) {
  const calls = [];
  const fetch = async url => {
    calls.push(url);
    const v = typeof map[url] === 'function' ? map[url]() : map[url];
    if (v === undefined) throw err('http_status');
    if (v instanceof Error) throw v;
    return { url, status: 200, contentType: '', body: v };
  };
  return Object.assign(fetch, { calls });
}

function harness() {
  const segs = [], errs = [];
  return { segs, errs, onSegment: s => segs.push(s), onError: e => errs.push(e) };
}

async function waitFor(fn, ms = 3000) {
  const end = Date.now() + ms;
  while (!fn()) {
    if (Date.now() > end) throw new Error('timed out waiting');
    await new Promise(r => setTimeout(r, 10));
  }
}

test('isMpegTs checks length and sync bytes', () => {
  assert.equal(isMpegTs(ts(1)), true);
  assert.equal(isMpegTs(Buffer.alloc(0)), false);
  assert.equal(isMpegTs(Buffer.alloc(188)), false);
  assert.equal(isMpegTs(Buffer.concat([ts(1), Buffer.from([0x47])])), false);
  assert.equal(isMpegTs('x'), false);
});

test('parsePlaylist media resolves URLs, durations, sequence, discontinuity, endList', () => {
  const p = parsePlaylist(['#EXTM3U', '#EXT-X-TARGETDURATION:4', '#EXT-X-MEDIA-SEQUENCE:7', '#EXT-X-DISCONTINUITY',
    '#EXTINF:2.5,', 'seg1.ts', '#EXTINF:3,title', '/abs/seg.ts', '#EXTINF:1,', 'https://other.example/x.ts',
    '#EXT-X-ENDLIST'].join('\n'), BASE);
  assert.equal(p.type, 'media');
  assert.equal(p.targetDuration, 4);
  assert.equal(p.mediaSequence, 7);
  assert.equal(p.endList, true);
  assert.deepEqual(p.segments, [
    { url: 'https://cdn.example/live/seg1.ts', duration: 2.5, discontinuity: true },
    { url: 'https://cdn.example/abs/seg.ts', duration: 3, discontinuity: false },
    { url: 'https://other.example/x.ts', duration: 1, discontinuity: false }]);
  assert.equal(parsePlaylist('#EXTM3U\n#EXT-X-TARGETDURATION:1\n', BASE).mediaSequence, 0);
});

test('parsePlaylist master sorts variants, resolves URLs, drops external-audio variants', () => {
  const p = parsePlaylist(['#EXTM3U', '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="ext",NAME="x",URI="ext.m3u8"',
    '#EXT-X-STREAM-INF:BANDWIDTH=1000,AUDIO="ext"', 'a/index.m3u8', '#EXT-X-STREAM-INF:BANDWIDTH=3000', '/abs/b.m3u8',
    '#EXT-X-STREAM-INF:BANDWIDTH=2000,AUDIO="main"', 'c.m3u8',
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="main",NAME="m",DEFAULT=YES'].join('\n'), BASE);
  assert.equal(p.type, 'master');
  assert.deepEqual(p.variants.map(v => [v.url, v.bandwidth, v.audio]), [
    ['https://cdn.example/abs/b.m3u8', 3000, null],
    ['https://cdn.example/live/c.m3u8', 2000, 'main']]);
});

test('parsePlaylist master with only external-audio variants is unsupported', () => {
  assert.throws(() => parsePlaylist(['#EXTM3U', '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="ext",NAME="x",URI="ext.m3u8"',
    '#EXT-X-STREAM-INF:BANDWIDTH=1000,AUDIO="ext"', 'a.m3u8'].join('\n'), BASE), { code: 'unsupported_media' });
});

test('parsePlaylist encryption, unsupported tags and malformed input', () => {
  const media2 = tag => `#EXTM3U\n#EXT-X-TARGETDURATION:1\n${tag}\n#EXTINF:1,\na.ts`;
  assert.throws(() => parsePlaylist(media2('#EXT-X-KEY:METHOD=AES-128,URI="k.key"'), BASE), { code: 'encrypted_media' });
  assert.throws(() => parsePlaylist(media2('#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k.key"'), BASE), { code: 'encrypted_media' });
  assert.doesNotThrow(() => parsePlaylist(media2('#EXT-X-KEY:METHOD=NONE,URI="a,b.key"'), BASE));
  assert.throws(() => parsePlaylist(['#EXTM3U', '#EXT-X-SESSION-KEY:METHOD=AES-128,URI="k"',
    '#EXT-X-STREAM-INF:BANDWIDTH=1', 'v.m3u8'].join('\n'), BASE), { code: 'encrypted_media' });
  assert.throws(() => parsePlaylist(media2('#EXT-X-MAP:URI="init.mp4"'), BASE), { code: 'unsupported_media' });
  assert.throws(() => parsePlaylist('#EXT-X-TARGETDURATION:1\n#EXTINF:1,\na.ts', BASE), { code: 'invalid_playlist' });
  assert.throws(() => parsePlaylist('#EXTM3U\n#EXT-X-TARGETDURATION:1\na.ts', BASE), { code: 'invalid_playlist' });
  // quoted comma: the variant's AUDIO="g,1" must match the external group GROUP-ID="g,1"
  assert.throws(() => parsePlaylist(['#EXTM3U', '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="g,1",NAME="x",URI="a,b.m3u8"',
    '#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="g,1"', 'v.m3u8'].join('\n'), BASE), { code: 'unsupported_media' });
});

test('relayHls from master picks best variant, emits last 3 first, then only new segments', async () => {
  let high = media(0, 5);
  const f = fakeFetch({ ...SEGS, [MASTER]: Buffer.from(['#EXTM3U', '#EXT-X-STREAM-INF:BANDWIDTH=500000', 'low.m3u8',
    '#EXT-X-STREAM-INF:BANDWIDTH=2000000', 'high.m3u8'].join('\n')), [HIGH]: () => Buffer.from(high) });
  const h = harness();
  const relay = relayHls({ url: MASTER, fetch: f, ...h });
  await waitFor(() => h.segs.length === 3);
  assert.deepEqual(h.segs.map(s => s.duration), [2.5, 3.5, 4.5]);
  high = media(1, 5);
  await waitFor(() => h.segs.length === 4);
  assert.equal(h.segs[3].duration, 5.5);
  assert.equal(h.segs[3].discontinuity, false);
  assert.deepEqual(h.segs.map(s => s.backlog), [true, true, true, false]);
  await new Promise(r => setTimeout(r, 1200));
  assert.equal(h.segs.length, 4);
  assert.deepEqual(h.errs, []);
  await relay.close();
});

test('relayHls marks a jump ahead as a discontinuity', async () => {
  let high = media(0, 4);
  const h = harness();
  const relay = relayHls({ url: HIGH, fetch: fakeFetch({ ...SEGS, [HIGH]: () => Buffer.from(high) }), ...h });
  await waitFor(() => h.segs.length === 3);
  high = media(10, 4);
  await waitFor(() => h.segs.length === 6);
  assert.deepEqual(h.segs.slice(3).map(s => s.discontinuity), [true, false, false]);
  assert.deepEqual(h.segs.map(s => s.backlog), [true, true, true, false, false, false]);
  assert.deepEqual(h.errs, []);
  await relay.close();
});

test('relayHls reports encrypted media without emitting', async () => {
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: fakeFetch({ [BASE]: Buffer.from(
    '#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-KEY:METHOD=AES-128,URI="k"\n#EXTINF:1,\na.ts') }), ...h });
  await waitFor(() => h.errs.length === 1);
  assert.deepEqual(h.errs, ['encrypted_media']);
  assert.equal(h.segs.length, 0);
  await relay.close();
});

test('relayHls reports a non-TS segment as unsupported_media', async () => {
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: fakeFetch({ ...SEGS, [BASE]: Buffer.from(media(0, 3)),
    [seg(2)]: Buffer.from('ID3\x04\x00\x00\x00\x00\x00\x00') }), ...h });
  await waitFor(() => h.errs.length === 1);
  assert.deepEqual(h.errs, ['unsupported_media']);
  assert.equal(h.segs.length, 2);
  await relay.close();
});

test('relayHls reports ENDLIST as not_live', async () => {
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: fakeFetch({ ...SEGS, [BASE]: Buffer.from(media(0, 3, ['#EXT-X-ENDLIST'])) }), ...h });
  await waitFor(() => h.errs.length === 1);
  assert.deepEqual(h.errs, ['not_live']);
  assert.equal(h.segs.length, 0);
  await relay.close();
});

test('relayHls maps a blocked segment fetch to blocked_address', async () => {
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: fakeFetch({ ...SEGS, [BASE]: Buffer.from(media(0, 3)), [seg(2)]: err('blocked_address') }), ...h });
  await waitFor(() => h.errs.length === 1);
  assert.deepEqual(h.errs, ['blocked_address']);
  await relay.close();
});

test('relayHls reports an initial timeout as source_unavailable', async () => {
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: fakeFetch({ [BASE]: err('timeout') }), ...h });
  await waitFor(() => h.errs.length === 1);
  assert.deepEqual(h.errs, ['source_unavailable']);
  await relay.close();
});

test('relayHls survives a transient playlist refetch failure', async () => {
  let high = media(0, 3), calls = 0;
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: fakeFetch({ ...SEGS, [BASE]: () => (++calls === 2 ? err('timeout') : Buffer.from(high)) }), ...h });
  await waitFor(() => h.segs.length === 3);
  high = media(1, 4);
  await waitFor(() => h.segs.length === 5);
  assert.deepEqual(h.segs.slice(3).map(s => s.duration), [3.5, 4.5]);
  assert.deepEqual(h.segs.map(s => s.backlog), [true, true, true, false, false]);
  assert.deepEqual(h.errs, []);
  await relay.close();
});

test('a playlist that goes backwards emits nothing and does not re-emit old segments', async () => {
  const versions = [media(5, 3), media(2, 3), media(5, 3)];
  let n = 0;
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: fakeFetch({ ...SEGS, [BASE]: () => Buffer.from(versions[Math.min(n++, versions.length - 1)]) }), ...h });
  await waitFor(() => n >= 4, 5000);
  await new Promise(r => setTimeout(r, 50));
  assert.deepEqual(h.segs.map(s => s.duration), [5.5, 6.5, 7.5]);
  assert.deepEqual(h.segs.map(s => s.backlog), [true, true, true]);
  assert.deepEqual(h.errs, []);
  await relay.close();
});

test('a frozen playlist emits only the backlog and nothing over two polls', async () => {
  const f = fakeFetch({ ...SEGS, [BASE]: () => Buffer.from(media(0, 3)) });
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: f, ...h });
  await waitFor(() => f.calls.filter(u => u === BASE).length >= 3, 5000);
  await new Promise(r => setTimeout(r, 50));
  assert.equal(h.segs.length, 3);
  assert.deepEqual(h.segs.map(s => s.backlog), [true, true, true]);
  assert.deepEqual(h.errs, []);
  await relay.close();
});

test('a frozen playlist stays backlog when a segment download fails and is retried', async () => {
  let fails = 1;
  const f = fakeFetch({ ...SEGS, [BASE]: () => Buffer.from(media(0, 3)), [seg(1)]: () => (fails-- > 0 ? err('timeout') : ts(1)) });
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: f, ...h });
  try {
    await waitFor(() => h.segs.length === 3);
    assert.deepEqual(h.segs.map(s => s.backlog), [true, true, true]);
  } finally { await relay.close(); }
});

test('a frozen playlist that follows an empty one is backlog', async () => {
  let n = 0;
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: fakeFetch({ ...SEGS, [BASE]: () => Buffer.from(media(0, n++ ? 3 : 0)) }), ...h });
  try {
    await waitFor(() => h.segs.length === 3);
    assert.deepEqual(h.segs.map(s => s.backlog), [true, true, true]);
  } finally { await relay.close(); }
});

test('a jump of 10 new segments emits only the last 3, the first marked as a discontinuity', async () => {
  let high = media(0, 3);
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: fakeFetch({ ...SEGS, [BASE]: () => Buffer.from(high) }), ...h });
  await waitFor(() => h.segs.length === 3);
  high = media(10, 10);
  await waitFor(() => h.segs.length === 6);
  await new Promise(r => setTimeout(r, 50));
  assert.equal(h.segs.length, 6);
  assert.deepEqual(h.segs.slice(3).map(s => s.duration), [17.5, 18.5, 19.5]);
  assert.deepEqual(h.segs.slice(3).map(s => s.discontinuity), [true, false, false]);
  assert.deepEqual(h.segs.slice(3).map(s => s.backlog), [false, false, false]);
  assert.deepEqual(h.errs, []);
  await relay.close();
});

test('close stops polling and emits nothing more', async () => {
  let high = media(0, 3);
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: fakeFetch({ ...SEGS, [BASE]: () => Buffer.from(high) }), ...h });
  await waitFor(() => h.segs.length === 3);
  await relay.close();
  await relay.close();
  high = media(1, 5);
  await new Promise(r => setTimeout(r, 1300));
  assert.equal(h.segs.length, 3);
  assert.deepEqual(h.errs, []);
});

test('firstBody is used instead of fetching the playlist URL', async () => {
  const h = harness();
  const f = fakeFetch({ ...SEGS });
  const relay = relayHls({ url: BASE, fetch: f, firstBody: Buffer.from(media(0, 3)), ...h });
  await waitFor(() => h.segs.length === 3);
  assert.equal(f.calls.includes(BASE), false);
  assert.deepEqual(f.calls, [seg(0), seg(1), seg(2)]);
  await relay.close();
});

test('the first segments load 3 at a time and leave in playlist order', async () => {
  const waiting = [];
  let most = 0;
  const fetch = url => (url === BASE ? Promise.resolve({ url, body: Buffer.from(media(200, 5)) })
    : new Promise(done => { waiting.push({ url, done: () => done({ url, body: ts(Number(url.match(/s(\d+)/)[1])) }) }); most = Math.max(most, waiting.length); }));
  const h = harness();
  const relay = relayHls({ url: BASE, fetch, history: 5, ...h });
  while (h.segs.length < 5) { // the newest request always answers first
    await new Promise(setImmediate);
    waiting.pop()?.done();
  }
  await relay.close();
  assert.equal(most, 3);
  assert.deepEqual(h.segs.map(s => s.duration), [200.5, 201.5, 202.5, 203.5, 204.5]);
  assert.deepEqual(h.segs.map(s => s.backlog), [true, true, true, true, true]);
});

test('after a failed download the segments load one at a time', async () => {
  let active = 0, most = 0, failed = false;
  const fetch = async url => {
    if (url === BASE) return { url, body: Buffer.from(media(0, 3)) };
    active++;
    if (failed) most = Math.max(most, active);
    await new Promise(r => setTimeout(r, 20));
    active--;
    if (!failed) { failed = true; throw err('timeout'); }
    return { url, body: ts(Number(url.match(/s(\d+)/)[1])) };
  };
  const h = harness();
  const relay = relayHls({ url: BASE, fetch, ...h });
  await waitFor(() => h.segs.length === 3);
  await relay.close();
  assert.equal(most, 1);
  assert.deepEqual(h.segs.map(s => s.duration), [0.5, 1.5, 2.5]);
});

test('a longer history is read only from a stream that had been running for 2 minutes', async () => {
  for (const [first, count] of [[0, 3], [119, 3], [120, 5]]) {
    const h = harness();
    const relay = relayHls({ url: BASE, fetch: async url => ({ url, body: url === BASE ? Buffer.from(media(first, 6)) : ts(Number(url.match(/s(\d+)/)[1])) }), history: 5, ...h });
    await waitFor(() => h.segs.length === count);
    await new Promise(r => setTimeout(r, 30));
    await relay.close();
    assert.equal(h.segs.length, count, `first listed ${first}`);
  }
});

test('until the first new segment the playlist is read every second, then at half its target duration', async () => {
  let at = [], first = 0;
  const f = fakeFetch({ ...SEGS, [BASE]: () => { at.push(Date.now()); return Buffer.from(media(first, 3).replace('TARGETDURATION:1', 'TARGETDURATION:6')); } });
  const h = harness();
  const relay = relayHls({ url: BASE, fetch: f, ...h });
  await waitFor(() => at.length === 3, 4000);
  first = 1;
  await waitFor(() => at.length === 5, 6000);
  await relay.close();
  const gaps = at.slice(1).map((t, i) => t - at[i]);
  assert.ok(gaps.slice(0, 2).every(g => g < 1500), String(gaps));
  assert.ok(gaps[3] >= 2900, String(gaps));
});

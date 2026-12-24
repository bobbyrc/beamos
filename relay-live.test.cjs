const test = require('node:test');
const assert = require('node:assert/strict');
const { passiveHls, PASSIVE } = require('./relay-live.cjs');

const PL = 'https://cdn.example/live/index.m3u8';
const ts = seed => { const b = Buffer.alloc(188 * 2, seed); b[0] = b[188] = 0x47; return b; };
const media = (seq, names, extra = []) => ['#EXTM3U', '#EXT-X-TARGETDURATION:4', `#EXT-X-MEDIA-SEQUENCE:${seq}`, ...extra, ...names.flatMap(n => ['#EXTINF:4.004,', `${n}.ts`])].join('\n');
const seg = n => `https://cdn.example/live/${n}.ts`;

function setup() {
  const out = [], errors = [];
  // Record plain values only: seed byte, duration and flags.
  const live = passiveHls({ onSegment: s => out.push([s.bytes[1], s.duration, s.discontinuity, s.backlog]), onError: e => errors.push(e) });
  return { live, out, errors };
}

test('first playlist is backlog, refreshes are fresh, duration from EXTINF, duplicates once', () => {
  const { live, out, errors } = setup();
  assert.equal(live.playlist(PL, 'f', media(10, ['a', 'b', 'c'])), true);
  for (const [n, s] of [['a', 1], ['b', 2], ['c', 3], ['c', 3]]) live.segment(seg(n), 'f', ts(s));
  live.playlist(PL, 'f', media(11, ['b', 'c', 'd']));
  live.segment(seg('d'), 'f', ts(4));
  assert.deepEqual(out, [[1, 4.004, false, true], [2, 4.004, false, true], [3, 4.004, false, true], [4, 4.004, false, false]]);
  assert.deepEqual(errors, []);
});

test('a first-playlist segment listed again under a new URL is still backlog', () => {
  const { live, out } = setup();
  live.playlist(PL, 'f', media(10, ['a', 'b']));
  live.playlist(PL, 'f', media(10, ['a2', 'b2', 'c2']));
  for (const [n, s] of [['a2', 1], ['b2', 2], ['c2', 3]]) live.segment(seg(n), 'f', ts(s));
  assert.deepEqual(out.map(o => o[3]), [true, true, false]);
});

test('an empty playlist never locks, so the first one with segments is still backlog', () => {
  const { live, out } = setup();
  assert.equal(live.playlist(PL, 'f', media(0, [])), false);
  live.playlist(PL, 'f', media(0, ['a']));
  live.segment(seg('a'), 'f', ts(1));
  assert.deepEqual(out.map(o => o[3]), [true]);
});

test('wrong frame, unlisted URL, other playlist and non-TS bodies are ignored', () => {
  const { live, out } = setup();
  assert.equal(live.segment(seg('a'), 'f', ts(1)), false); // nothing locked yet
  live.playlist(PL, 'f', media(0, ['a', 'b']));
  assert.equal(live.wantsPlaylist(PL, 'other'), false);
  assert.equal(live.playlist(PL, 'other', media(5, ['x'])), false);
  assert.equal(live.playlist('https://cdn.example/other.m3u8', 'f', media(5, ['x'])), false);
  assert.equal(live.segment(seg('a'), 'other', ts(1)), false);
  assert.equal(live.segment(seg('x'), 'f', ts(9)), false);
  assert.equal(live.segment(seg('a'), 'f', Buffer.from('not ts')), false);
  assert.equal(live.segment(seg('a'), 'f', ts(1)), true);
  assert.deepEqual(out.map(o => o[0]), [1]);
});

test('rejects encrypted, VOD, master and invalid playlists before lock; private URLs are never locked', () => {
  const { live, out, errors } = setup();
  assert.equal(live.playlist(PL, 'f', media(0, ['a'], ['#EXT-X-KEY:METHOD=AES-128,URI="k"'])), false);
  assert.equal(live.playlist(PL, 'f', media(0, ['a']) + '\n#EXT-X-ENDLIST'), false);
  assert.equal(live.playlist(PL, 'f', '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8'), false);
  assert.equal(live.playlist(PL, 'f', 'garbage'), false);
  assert.equal(live.playlist('https://127.0.0.1/x.m3u8', 'f', media(0, ['a'])), false);
  assert.equal(live.playlist('http://cdn.example/x.m3u8', 'f', media(0, ['a'])), false);
  // None of those locked: a valid one still can.
  assert.equal(live.playlist(PL, 'f', media(0, ['a'])), true);
  assert.equal(live.segment(seg('a'), 'f', ts(1)), true);
  assert.equal(out.length, 1);
  assert.deepEqual(errors, []);
});

test('a locked playlist that turns encrypted or VOD stops once with that code', () => {
  for (const [body, code] of [[media(1, ['b'], ['#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k"']), 'encrypted_media'], [media(1, ['b']) + '\n#EXT-X-ENDLIST', 'not_live']]) {
    const { live, out, errors } = setup();
    live.playlist(PL, 'f', media(0, ['a', 'b']));
    live.playlist(PL, 'f', body);
    live.playlist(PL, 'f', body);
    assert.equal(live.segment(seg('b'), 'f', ts(2)), false);
    assert.deepEqual(errors, [code]);
    assert.deepEqual(out, []);
  }
});

test('out-of-order arrivals leave in media-sequence order; late older segments are dropped', () => {
  const { live, out } = setup();
  live.playlist(PL, 'f', media(0, ['a', 'b', 'c', 'd']));
  live.segment(seg('a'), 'f', ts(1));
  live.segment(seg('c'), 'f', ts(3)); // held: b is still listed
  live.segment(seg('d'), 'f', ts(4));
  assert.deepEqual(out.map(o => o[0]), [1]);
  live.segment(seg('b'), 'f', ts(2));
  assert.deepEqual(out.map(o => o[0]), [1, 2, 3, 4]);
  assert.ok(out.every(o => o[2] === false));
  assert.equal(live.segment(seg('b'), 'f', ts(2)), false);
});

test('a gap is given up when the missing segment leaves the playlist, marking a discontinuity', () => {
  const { live, out } = setup();
  live.playlist(PL, 'f', media(0, ['a', 'b', 'c']));
  live.segment(seg('a'), 'f', ts(1));
  live.segment(seg('c'), 'f', ts(3));
  assert.deepEqual(out.map(o => o[0]), [1]);
  live.playlist(PL, 'f', media(2, ['c', 'd']));
  assert.deepEqual(out, [[1, 4.004, false, true], [3, 4.004, true, true]]);
  // b can no longer be emitted after c.
  assert.equal(live.segment(seg('b'), 'f', ts(2)), false);
});

test('a gap is given up once more than PASSIVE.pending segments wait behind it', () => {
  const { live, out } = setup();
  const names = [...Array(PASSIVE.pending + 3)].map((_, i) => `s${i}`);
  live.playlist(PL, 'f', media(0, names));
  live.segment(seg('s0'), 'f', ts(10));
  for (let i = 2; i < PASSIVE.pending + 2; i++) live.segment(seg(`s${i}`), 'f', ts(10 + i));
  assert.equal(out.length, 1);
  live.segment(seg(`s${PASSIVE.pending + 2}`), 'f', ts(99));
  assert.deepEqual(out.map(o => o[0]), [10, 12, 13, 14, 99]);
  assert.deepEqual(out.map(o => o[2]), [false, true, false, false, false]);
});

test('remembered segment URLs are bounded and a stale playlist copy changes nothing', () => {
  const { live, out } = setup();
  const names = [...Array(PASSIVE.known + 20)].map((_, i) => `s${i}`);
  live.playlist(PL, 'f', media(0, names));
  assert.equal(live.wantsSegment(seg('s0'), 'f'), false); // oldest forgotten
  assert.equal(live.wantsSegment(seg(`s${names.length - 1}`), 'f'), true);
  // The player starts near the live edge: once the skipped start has left the playlist, the held segment goes out without a discontinuity.
  live.segment(seg(`s${names.length - 1}`), 'f', ts(1));
  assert.equal(out.length, 0);
  live.playlist(PL, 'f', media(names.length - 1, [names.at(-1)]));
  live.playlist(PL, 'f', media(0, names));
  assert.deepEqual(out, [[1, 4.004, false, true]]);
  assert.equal(live.wantsSegment(seg('s30'), 'f'), false);
});

test('segments of the first playlist that finish out of order still leave in sequence', () => {
  const { live, out } = setup();
  live.playlist(PL, 'f', media(7, ['a', 'b', 'c']));
  live.segment(seg('c'), 'f', ts(3));
  live.segment(seg('a'), 'f', ts(1));
  assert.deepEqual(out.map(o => o[0]), [1]);
  live.segment(seg('b'), 'f', ts(2));
  assert.deepEqual(out.map(o => o[0]), [1, 2, 3]);
  assert.ok(out.every(o => o[2] === false && o[3] === true));
});

test('close stops everything and reports nothing', () => {
  const { live, out, errors } = setup();
  live.playlist(PL, 'f', media(0, ['a', 'b', 'c']));
  live.segment(seg('a'), 'f', ts(1));
  live.segment(seg('c'), 'f', ts(3)); // held, waiting for b
  live.close();
  assert.equal(live.segment(seg('b'), 'f', ts(2)), false);
  assert.equal(live.playlist(PL, 'f', media(0, ['a'], ['#EXT-X-KEY:METHOD=AES-128,URI="k"'])), false);
  assert.deepEqual(out.map(o => o[0]), [1]);
  assert.deepEqual(errors, []);
});

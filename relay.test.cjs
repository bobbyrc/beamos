const test = require('node:test');
const assert = require('node:assert/strict');
const { makePlaylist, playlistStart, bufferSizes, trim, MiB } = require('./relay.cjs');

const list = (durations, first = 1) => durations.map((duration, i) => ({ seq: first + i, duration }));
const listed = segments => makePlaylist(segments, 4.096).match(/\d+(?=\.ts)/g).map(Number);

test('the playlist lists the newest segments that cover at least 120 seconds', () => {
  const plain = Array.from({ length: 40 }, (_, i) => ({ seq: i + 1 })); // 30 of the default 4.096 s
  assert.deepEqual([listed(plain)[0], listed(plain).length], [11, 30]);
  assert.equal(listed(list(Array(200).fill(1))).length, 120);
  assert.equal(listed(list(Array(30).fill(10))).length, 12);
  // From the end: 5 of 2 s, 10 of 6 s and 5 of 10 s make 120 s; the 30 s one before them is not needed.
  const mixed = [30, ...Array(5).fill(10), ...Array(10).fill(6), ...Array(5).fill(2)];
  assert.deepEqual([listed(list(mixed))[0], listed(list(mixed)).length], [2, 20]);
  assert.equal(listed(list([30, 30, ...mixed.slice(2)]))[0], 2, 'a segment that crosses 120 s is listed whole');
});

test('the playlist lists all there is below 120 seconds, and at least 6 however long they are', () => {
  assert.deepEqual(listed(list([4, 4, 4])), [1, 2, 3]);
  assert.equal(listed(list(Array(29).fill(4))).length, 29);
  assert.deepEqual(listed(list(Array(9).fill(60))), [4, 5, 6, 7, 8, 9]);
});

test('once segments were dropped, the 6 oldest held are not listed, but 6 always are', () => {
  assert.deepEqual(listed(list(Array(15).fill(4), 8)), [14, 15, 16, 17, 18, 19, 20, 21, 22]);
  assert.deepEqual(listed(list(Array(12).fill(4), 8)), [14, 15, 16, 17, 18, 19]);
  assert.equal(listed(list(Array(8).fill(4), 8)).length, 6);
});

test('a longer window lists more, and with fewer than 12 held at least one is unlisted once segments were dropped', () => {
  const long = list(Array(1200).fill(2), 50);
  assert.equal(playlistStart(long, 4), 1140);
  assert.equal(playlistStart(long, 4, 1800), 300);
  assert.equal(playlistStart(long, 4, 5000), 6);
  assert.deepEqual([12, 11, 8, 7, 6].map(n => playlistStart(list(Array(n).fill(4), 8), 4)), [6, 5, 2, 1, 1]);
  assert.equal(playlistStart(list(Array(6).fill(4)), 4), 0, 'nothing was dropped yet');
});

test('the default size is an eighth of the memory from 128 to 1024 MB, and a chosen one may be a quarter', () => {
  const sizes = mb => { const s = bufferSizes(mb * MiB); return [s.automatic, s.min, s.max]; };
  assert.deepEqual(sizes(2048), [256, 64, 512]);
  assert.deepEqual(sizes(512), [128, 64, 128]);
  assert.deepEqual(sizes(1024), [128, 64, 256]);
  assert.deepEqual(sizes(4096), [512, 64, 1024]);
  assert.deepEqual(sizes(65536), [1024, 64, 16384]);
  assert.deepEqual(sizes(256), [128, 64, 128], 'never below the default');
});

test('trim drops by bytes and by seconds, and keeps the 6 newest', () => {
  const held = n => list(Array(n).fill(4)).map(s => ({ ...s, bytes: Buffer.alloc(10) }));
  let s = held(100);
  assert.deepEqual([trim(s, 1000, { bytes: 205, seconds: 1800 }, 4), s.length, s[0].seq], [200, 20, 81]);
  s = held(100);
  assert.deepEqual([trim(s, 1000, { bytes: 1e6, seconds: 120 }, 4), s.length], [360, 36]);
  s = held(100);
  assert.deepEqual([trim(s, 1000, { bytes: 1, seconds: 120 }, 4), s.length], [60, 6]);
});

test('per-segment durations drive EXTINF and TARGETDURATION rounds the max up', () => {
  const text = makePlaylist([{ seq: 1, duration: 5.1 }, { seq: 2, duration: 2 }], 4.096);
  assert.match(text, /#EXT-X-TARGETDURATION:6\n/);
  assert.match(text, /#EXTINF:5\.100,\n1\.ts\n#EXTINF:2\.000,\n2\.ts/);
  assert.match(makePlaylist([{ seq: 1, duration: 2 }], 4.096), /#EXT-X-TARGETDURATION:2\n/);
  assert.match(makePlaylist([], 4.096), /#EXT-X-TARGETDURATION:5\n#EXT-X-MEDIA-SEQUENCE:1\n/);
});

test('discontinuity tags and DISCONTINUITY-SEQUENCE follow the segment dsn', () => {
  const text = makePlaylist([
    { seq: 5, duration: 4, dsn: 2, discontinuity: true },
    { seq: 6, duration: 4, dsn: 2, discontinuity: false },
    { seq: 7, duration: 4, dsn: 3, discontinuity: true },
  ], 4.096);
  assert.match(text, /#EXT-X-MEDIA-SEQUENCE:5\n#EXT-X-DISCONTINUITY-SEQUENCE:1\n/);
  assert.match(text, /#EXT-X-DISCONTINUITY\n#EXTINF:4\.000,\n5\.ts\n#EXTINF:4\.000,\n6\.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:4\.000,\n7\.ts/);
  assert.equal(text.split('#EXT-X-DISCONTINUITY\n').length - 1, 2);
});

const test = require('node:test');
const assert = require('node:assert/strict');
const { makePlaylist } = require('./relay.cjs');

test('rolling window keeps the last six plain segments', () => {
  const segments = Array.from({ length: 13 }, (_, i) => ({ seq: i + 1 }));
  assert.match(makePlaylist(segments, 4.096), /#EXT-X-MEDIA-SEQUENCE:8\n/);
  segments.push({ seq: 14 });
  assert.match(makePlaylist(segments, 4.096), /#EXT-X-MEDIA-SEQUENCE:9\n/);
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

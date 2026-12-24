const test = require('node:test');
const assert = require('node:assert/strict');
const { playScreen, LOOP_SECONDS, readPts } = require('./relay-screens.cjs');

// Per PID: every PES start's timestamp and every packet's continuity counter.
function read(bytes) {
  const pids = new Map();
  for (let i = 0; i < bytes.length; i += 188) {
    assert.equal(bytes[i], 0x47);
    const pid = bytes.readUInt16BE(i + 1) & 0x1fff;
    if (!pids.has(pid)) pids.set(pid, { pts: [], counters: [] });
    const at = pids.get(pid), control = bytes[i + 3];
    if (!(control & 0x10)) continue;
    at.counters.push(control & 15);
    const o = i + 4 + (control & 0x20 ? 1 + bytes[i + 4] : 0);
    if (bytes[i + 1] & 0x40 && bytes.readUIntBE(o, 3) === 1) at.pts.push(readPts(bytes, o + 9));
  }
  return pids;
}

for (const name of ['starting', 'reconnecting']) test(`the ${name} screen is one unbroken video from its fade in to its fade out`, () => {
  const next = playScreen(name);
  const parts = Array.from({ length: 12 }, () => next());
  parts.push(next('out'));
  assert.deepEqual(parts.map(p => p.duration), [...Array(12).fill(LOOP_SECONDS), 0.64]);
  assert.ok(!parts[0].bytes.equals(playScreen(name)('loop').bytes), 'the first clip fades in');
  const pids = read(Buffer.concat(parts.map(p => p.bytes)));
  for (const { counters } of pids.values()) counters.forEach((c, i) => assert.equal(c, i ? (counters[i - 1] + 1) & 15 : 0));
  const video = [...pids.values()].find(p => p.pts.length === 12 * 48 + 16);
  assert.ok(video, 'every video frame has a timestamp');
  video.pts.forEach((t, i) => assert.equal(t - video.pts[0], i * 3600)); // 25 fps in 90 kHz ticks
  assert.equal([...pids.values()].filter(p => p.pts.length).length, 2, 'video and sound');
  for (const { pts } of pids.values()) assert.ok(pts.every((t, i) => !i || t > pts[i - 1]));
});

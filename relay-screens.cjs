const fs = require('node:fs');
const path = require('node:path');

// Plays the status clips made by screens/make.sh.
const LOOP_SECONDS = 1.92;
const PACKET = 188;
const CLOCK = 90000;
const WRAP = 2 ** 33; // MPEG-TS timestamps are 33-bit, more than JavaScript's bit operations hold

const readPts = (b, o) => ((b[o] >> 1) & 7) * 2 ** 30 + ((b[o + 1] << 22) | ((b[o + 2] >> 1) << 15) | (b[o + 3] << 7) | (b[o + 4] >> 1));
function shiftPts(b, o, by) {
  const v = (readPts(b, o) + by) % WRAP;
  b[o] = (b[o] & 0xf1) | (Math.floor(v / 2 ** 30) << 1);
  b[o + 1] = v >>> 22;
  b[o + 2] = (v >>> 14) | 1;
  b[o + 3] = v >>> 7;
  b[o + 4] = (v << 1) | 1;
}

const readPcr = (b, o) => b.readUInt32BE(o) * 2 + (b[o + 4] >> 7);
function shiftPcr(b, o, by) {
  const v = (readPcr(b, o) + by) % WRAP;
  b.writeUInt32BE(Math.floor(v / 2), o);
  b[o + 4] = (b[o + 4] & 0x7f) | ((v % 2) << 7);
}

function load(name) {
  const bytes = fs.readFileSync(path.join(__dirname, 'screens', `${name}.ts`));
  for (let i = 0; i < bytes.length; i += PACKET) if (bytes[i] !== 0x47) throw new Error(`${name}.ts is not MPEG-TS`);
  return bytes;
}

// All clips of make.sh start at the same timestamp, so a shift by the time already played joins any two of them.
const CLIPS = Object.fromEntries(['starting', 'reconnecting'].map(name => [name, {
  in: { bytes: load(`${name}-in`), duration: LOOP_SECONDS }, loop: { bytes: load(name), duration: LOOP_SECONDS }, out: { bytes: load(`${name}-out`), duration: 0.64 },
}]));

// One showing of a screen: next() gives the fade in, then the loop again and again; next('out') gives the fade out.
// Timestamps and packet counters run on from clip to clip, so a player sees one unbroken video and nothing is encoded.
function playScreen(name) {
  let ticks = 0;
  const counters = new Map(); // PID -> the last packet's continuity counter
  return function next(part = ticks ? 'loop' : 'in') {
    const { bytes, duration } = CLIPS[name][part];
    const b = Buffer.from(bytes);
    for (let i = 0; i < b.length; i += PACKET) {
      const pid = b.readUInt16BE(i + 1) & 0x1fff;
      const hasPayload = b[i + 3] & 0x10;
      const counter = ((counters.get(pid) ?? 15) + (hasPayload ? 1 : 0)) & 15; // a packet without payload repeats the last one
      counters.set(pid, counter);
      b[i + 3] = (b[i + 3] & 0xf0) | counter;
      let o = i + 4;
      if (b[i + 3] & 0x20) {
        if (b[o]) {
          b[o + 1] &= 0x7f; // no discontinuity mark: the counters do run on
          if (b[o + 1] & 0x10) shiftPcr(b, o + 2, ticks);
        }
        o += 1 + b[o];
      }
      if (hasPayload && b[i + 1] & 0x40 && b.readUIntBE(o, 3) === 1) { // a PES header starts here
        const flags = b[o + 7] >> 6;
        if (flags & 2) shiftPts(b, o + 9, ticks);
        if (flags === 3) shiftPts(b, o + 14, ticks);
      }
    }
    ticks += Math.round(duration * CLOCK);
    return { bytes: b, duration };
  };
}

module.exports = { playScreen, LOOP_SECONDS, readPts };

const { checkUrl } = require('./relay-net.cjs');
const { parsePlaylist, isMpegTs, LIMITS } = require('./relay-hls.cjs');

// pending: out-of-order segments held while waiting for a gap to fill; known: listed segment URLs remembered.
const PASSIVE = { pending: 3, known: 64 };
const FATAL = ['encrypted_media', 'unsupported_media'];

// Passive capture of a standard live HLS stream the page's own player is already loading: it never fetches anything itself.
// The first valid unencrypted live media playlist locks the source (exact URL and frame); later playlists from anywhere else,
// and segments not listed by that playlist or seen in another frame, are ignored. Segments leave in media-sequence order,
// at most once; those listed in the first playlist are marked backlog, by sequence because URLs can change between refreshes. `frame` is an opaque key compared by identity.
// shortcut: one locked media playlist, so a player that switches rendition stalls into stream_stale; follow renditions if that shows up.
function passiveHls({ onSegment, onError }) {
  let source = null, last, edge, emitted = false, stopped = false, windowStart = -Infinity;
  const known = new Map(); // segment URL -> { seq, duration, discontinuity, backlog }
  const pending = new Map(); // seq -> segment event
  const stop = code => { if (stopped) return; stopped = true; pending.clear(); known.clear(); onError(code); };

  function flush() {
    while (!stopped && pending.size) {
      const seq = Math.min(...pending.keys());
      const next = seq === last + 1;
      // A gap is given up once the missing segment has left the playlist or too much is waiting behind it.
      if (!next && last + 1 >= windowStart && pending.size <= PASSIVE.pending) return;
      const seg = pending.get(seq);
      pending.delete(seq);
      last = seq;
      // Skipping the start of the first playlist is not a break in delivered media, so only later gaps mark a discontinuity.
      onSegment({ ...seg, discontinuity: seg.discontinuity || (!next && emitted) });
      emitted = true;
    }
  }

  return {
    // True when the response could be this stream's playlist or one of its segments, so the caller reads only those bodies.
    wantsSegment(url, frame) {
      const e = !stopped && source && frame === source.frame && known.get(url);
      return !!e && e.seq > last && !pending.has(e.seq);
    },
    uniquePath(url, frame) {
      if (stopped || !source || frame !== source.frame) return null;
      let target;
      try { target = new URL(url); } catch { return null; }
      const matches = [...known.keys()].filter(key => {
        try { const u = new URL(key); return u.origin === target.origin && u.pathname === target.pathname; } catch { return false; }
      });
      return matches.length === 1 && this.wantsSegment(matches[0], frame) ? matches[0] : null;
    },
    wantsPlaylist(url, frame) {
      return !stopped && (source ? url === source.url && frame === source.frame : checkUrl(url) === null);
    },
    playlist(url, frame, text) {
      if (!this.wantsPlaylist(url, frame)) return false;
      let pl;
      try { pl = parsePlaylist(text, url); } catch (e) {
        if (source && FATAL.includes(e.code)) stop(e.code);
        return false;
      }
      if (pl.type !== 'media') return false;
      if (pl.endList) { if (source) stop('not_live'); return false; }
      if (!source && !pl.segments.length) return false; // it could not tell backlog from new media
      const first = !source;
      // Start before the first listed segment, so reads that finish out of order still leave in sequence.
      if (first) { source = { url, frame }; last = pl.mediaSequence - 1; edge = last + pl.segments.length; }
      windowStart = Math.max(windowStart, pl.mediaSequence);
      pl.segments.forEach((s, i) => {
        const seq = pl.mediaSequence + i;
        if (seq > last && !known.has(s.url) && checkUrl(s.url) === null) known.set(s.url, { seq, duration: s.duration, discontinuity: s.discontinuity, backlog: seq <= edge });
      });
      for (const [u, e] of known) if (e.seq <= last || known.size > PASSIVE.known) known.delete(u);
      flush();
      return true;
    },
    segment(url, frame, body) {
      if (!this.wantsSegment(url, frame) || !isMpegTs(body) || body.length > LIMITS.segmentBytes) return false;
      const { seq, duration, discontinuity, backlog } = known.get(url);
      known.delete(url);
      pending.set(seq, { bytes: body, duration, discontinuity, backlog });
      flush();
      return true;
    },
    close() { stopped = true; pending.clear(); known.clear(); },
  };
}

module.exports = { passiveHls, PASSIVE };

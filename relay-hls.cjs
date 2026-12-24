const LIMITS = { playlistBytes: 1024 * 1024, segmentBytes: 12 * 1024 * 1024, maxVariants: 50, maxSegments: 1000, startSegments: 3 };
const TOGETHER = 3; // segment downloads at once
const ESTABLISHED_S = 120; // a stream that had already run this long is no advert
const FATAL = ['encrypted_media', 'unsupported_media', 'invalid_playlist', 'not_live', 'blocked_url', 'blocked_address', 'too_large', 'too_many_redirects'];
const MAPPED = { invalid_playlist: 'unsupported_media', blocked_url: 'blocked_address', too_many_redirects: 'blocked_address', too_large: 'unsupported_media' };

const fail = code => Object.assign(new Error(code), { code });
const value = line => line.slice(line.indexOf(':') + 1);
const mapCode = code => MAPPED[code] || code;

function isMpegTs(buf) {
  if (!Buffer.isBuffer(buf) || buf.length === 0 || buf.length % 188) return false;
  for (let i = 0; i < buf.length; i += 188) if (buf[i] !== 0x47) return false;
  return true;
}

function attrs(str) {
  const out = {};
  for (const [, key, raw] of str.matchAll(/([A-Z0-9-]+)=("[^"]*"|[^,]*)/g)) out[key] = raw.startsWith('"') ? raw.slice(1, -1) : raw;
  return out;
}

function resolve(uri, baseUrl) {
  try { return new URL(uri, baseUrl).href; } catch { throw fail('invalid_playlist'); }
}

function parseMaster(body, baseUrl) {
  const streams = [], external = new Set();
  let info = null, count = 0;
  for (const line of body) {
    if (line.startsWith('#EXT-X-STREAM-INF:')) {
      if (info || ++count > LIMITS.maxVariants) throw fail('invalid_playlist');
      info = attrs(value(line));
    } else if (line.startsWith('#EXT-X-MEDIA:')) {
      const a = attrs(value(line));
      if (a.TYPE === 'AUDIO' && a.URI) external.add(a['GROUP-ID']);
    } else if (info && line[0] !== '#') {
      streams.push({ url: resolve(line, baseUrl), bandwidth: Number(info.BANDWIDTH) || 0, audio: info.AUDIO ?? null });
      info = null;
    }
  }
  if (info) throw fail('invalid_playlist');
  // shortcut: variants with external audio are dropped, not muxed, upgrade if such streams must play
  const variants = streams.filter(v => v.audio === null || !external.has(v.audio));
  if (!variants.length) throw fail('unsupported_media');
  return { type: 'master', variants: variants.sort((a, b) => b.bandwidth - a.bandwidth) };
}

function parseMedia(body, baseUrl) {
  const segments = [];
  let targetDuration, mediaSequence = 0, endList = false, discontinuity = false, duration = null;
  for (const line of body) {
    if (line.startsWith('#EXT-X-TARGETDURATION:')) targetDuration = Number(value(line));
    else if (line.startsWith('#EXT-X-MEDIA-SEQUENCE:')) mediaSequence = Number(value(line)) || 0;
    else if (line === '#EXT-X-ENDLIST') endList = true;
    else if (line === '#EXT-X-DISCONTINUITY') discontinuity = true;
    else if (line.startsWith('#EXTINF:')) {
      duration = Number(value(line).split(',')[0]);
      if (!Number.isFinite(duration) || duration < 0) throw fail('invalid_playlist');
    } else if (line[0] !== '#') {
      if (duration === null || segments.length >= LIMITS.maxSegments) throw fail('invalid_playlist');
      segments.push({ url: resolve(line, baseUrl), duration, discontinuity });
      duration = null; discontinuity = false;
    }
  }
  if (!Number.isFinite(targetDuration) || targetDuration <= 0) throw fail('invalid_playlist');
  return { type: 'media', targetDuration, mediaSequence, endList, segments };
}

function parsePlaylist(text, baseUrl) {
  const body = text.replace(/^\uFEFF/, '').split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  if (body[0] !== '#EXTM3U') throw fail('invalid_playlist');
  for (const line of body) {
    if (/^#EXT-X-(SESSION-)?KEY:/.test(line) && attrs(value(line)).METHOD !== 'NONE') throw fail('encrypted_media');
    if (/^#EXT-X-(MAP|BYTERANGE|PART|PRELOAD-HINT)/.test(line)) throw fail('unsupported_media');
  }
  return body.some(line => line.startsWith('#EXT-X-STREAM-INF:')) ? parseMaster(body, baseUrl) : parseMedia(body, baseUrl);
}

// history: how many listed segments to start from when the playlist shows that the stream has been running for a while.
function relayHls({ url, fetch, onSegment, onError, firstBody, history = LIMITS.startSegments }) {
  let closed = false, together = TOGETHER, last, edge, timer, wake = () => {};
  const halt = () => { closed = true; clearTimeout(timer); wake(); };
  const stop = code => { if (closed) return; halt(); onError(mapCode(code)); };
  const sleep = ms => new Promise(resolve => { wake = resolve; timer = setTimeout(resolve, ms); });
  const fetchPlaylist = async u => {
    const res = await fetch(u, { maxBytes: LIMITS.playlistBytes });
    return { url: res.url, pl: parsePlaylist(res.body.toString('utf8'), res.url) };
  };

  async function pass(pl) {
    if (!pl.segments.length) return;
    // stale or frozen playlist: nothing newer than what we already relayed, and last never moves backwards
    const newest = pl.mediaSequence + pl.segments.length - 1;
    if (last !== undefined && newest <= last) return;
    const first = last === undefined;
    edge ??= newest; // the first playlist's end: anything up to here, even retried later, is backlog
    const entries = pl.segments.map((s, i) => ({ ...s, seq: pl.mediaSequence + i }));
    const established = first && pl.mediaSequence * pl.targetDuration >= ESTABLISHED_S;
    const take = (first ? entries : entries.filter(e => e.seq > last)).slice(established ? -history : -LIMITS.startSegments);
    let mark = !first && take.length > 0 && take[0].seq > last + 1;
    const loads = [];
    for (const [i, seg] of take.entries()) {
      if (closed) return;
      while (loads.length < Math.min(take.length, i + together)) {
        const load = fetch(take[loads.length].url, { maxBytes: LIMITS.segmentBytes });
        load.catch(() => {}); // judged below, in playlist order
        loads.push(load);
      }
      const res = await loads[i];
      if (closed) return;
      if (!isMpegTs(res.body)) throw fail('unsupported_media');
      onSegment({ bytes: res.body, duration: seg.duration, discontinuity: seg.discontinuity || mark, backlog: seg.seq <= edge, ...(established && { established }) });
      mark = false; last = seg.seq;
    }
  }

  async function start() {
    if (closed) return;
    let media;
    try {
      media = firstBody ? { url, pl: parsePlaylist(firstBody.toString('utf8'), url) } : await fetchPlaylist(url);
      if (media.pl.type === 'master') media = await fetchPlaylist(media.pl.variants[0].url);
      if (media.pl.type === 'master') throw fail('invalid_playlist');
      if (media.pl.endList) throw fail('not_live');
    } catch (e) { return stop(FATAL.includes(e.code) ? e.code : 'source_unavailable'); }
    let pl = media.pl;
    for (;;) {
      try { await pass(pl); } catch (e) {
        if (FATAL.includes(e.code)) return stop(e.code);
        together = 1; // a slow link may not carry several downloads within the time limit
      }
      if (closed) return;
      // A start waits for the first new segment, so until then the playlist is read every second.
      await sleep(last > edge ? Math.min(10000, Math.max(1000, pl.targetDuration * 500)) : 1000);
      if (closed) return;
      try {
        const next = await fetchPlaylist(media.url);
        if (next.pl.type === 'master') throw fail('invalid_playlist');
        if (next.pl.endList) throw fail('not_live');
        pl = next.pl;
      } catch (e) { if (FATAL.includes(e.code)) return stop(e.code); }
    }
  }

  Promise.resolve().then(start);
  return { async close() { halt(); } };
}

module.exports = { parsePlaylist, relayHls, isMpegTs, LIMITS };

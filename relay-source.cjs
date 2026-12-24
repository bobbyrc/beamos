const crypto = require('node:crypto');
const { checkUrl, createFetcher } = require('./relay-net.cjs');
const { relayHls, parsePlaylist, LIMITS } = require('./relay-hls.cjs');
const { SEGMENT_LIMIT } = require('./relay.cjs');
const { discoverCandidates } = require('./relay-browser.cjs');

const coded = code => Object.assign(new Error(code), { code });
const DIRECT_BLOCKED = ['blocked_address', 'blocked_url', 'too_many_redirects'];
// Discovered candidates are compared at the same time; each must show fresh media within stallMs (the service's segment gap).
// history: listed segments an established stream starts from, so with one new segment it has shown as many as 3 + 3.
// Up to four are held at once, so their bytes together stay within what the service later stores for one stream.
const HELD_BYTES = 64 * 1024 * 1024;
const VALIDATE = { candidates: 4, freshSegments: 3, history: 5, stallMs: 20000 };

// The checks every link passes before a plugin or the public rule sees it.
function checkInput(input) {
  if (typeof input !== 'string' || input.length > 2048) throw coded('unsupported_url');
  let u;
  try { u = new URL(input); } catch { throw coded('unsupported_url'); }
  if (u.protocol !== 'https:' || u.username || u.password || u.port !== '') throw coded('unsupported_url');
  return u;
}

function parseSource(input, { publicHttps = false } = {}) {
  const u = checkInput(input);
  if (publicHttps) {
    u.hash = '';
    if (checkUrl(u.href) === null) return { kind: 'public', url: u.href };
  }
  throw coded('unsupported_url');
}

function looksLikeHls(buf) {
  return buf.toString('utf8', 0, 64).replace(/^\uFEFF/, '').trimStart().startsWith('#EXTM3U');
}

// Returns the handle only if the abort has not already happened; otherwise closes it and fails.
function cancellable(handle, signal) {
  if (signal?.aborted) {
    handle.close();
    throw coded('source_error');
  }
  signal?.addEventListener('abort', () => handle.close(), { once: true });
  return handle;
}

// Relays the candidates privately and at the same time until the best-ranked one proves live, then hands on its held segments
// and closes the rest. None of a losing candidate's media is forwarded, and a lower-ranked one is used only once every
// better one has failed: by an error, or by showing no new segment for stallMs.
// Candidates may enter while the page is still being searched; nothing is decided before settle() gives the ranking.
function contest({ fetch, onSegment, onError, signal, stallMs, relay, diag }) {
  let runs = [], winner = null, over = false, settled = false, resolve, reject;
  const result = new Promise((yes, no) => { resolve = yes; reject = no; });
  result.catch(() => {}); // it may fail before settle() is called
  const onAbort = () => finish(() => reject(coded('source_error')));
  signal?.addEventListener('abort', onAbort, { once: true });

  function finish(done) {
    if (over) return;
    over = true;
    signal?.removeEventListener('abort', onAbort);
    for (const run of runs) if (run !== winner) halt(run);
    done();
  }

  function halt(run) {
    clearTimeout(run.timer);
    run.attempt = null; // its late callbacks are ignored
    run.handle?.close();
    Object.assign(run, { handle: null, held: [], hashes: new Set(), fresh: 0, established: false });
  }

  function start(run) {
    const attempt = run.attempt = {};
    const current = () => run.attempt === attempt && !run.failed && (!over || run === winner);
    const arm = () => { clearTimeout(run.timer); run.timer = setTimeout(() => fail(run, 'stream_stale'), stallMs); };
    arm();
    const open = res => {
      if (!current()) return;
      const handle = relay({ url: res?.url ?? run.url, fetch, history: VALIDATE.history, ...(res && { firstBody: res.body }),
        onSegment: seg => {
          if (!current()) return;
          if (run === winner) return onSegment(seg);
          const id = crypto.createHash('sha1').update(seg.bytes).digest('hex');
          if (run.hashes.has(id)) return; // a new sequence number with repeated bytes is not fresh media
          run.hashes.add(id);
          run.established ||= !!seg.established;
          arm(); // listed media counts here too: on a slow link it takes a while, and it is finite
          run.held.push(seg);
          while (run.held.length > SEGMENT_LIMIT || run.held.reduce((sum, s) => sum + s.bytes.length, 0) > HELD_BYTES) run.held.shift();
          diag?.mark?.('segment');
          if (seg.backlog) return;
          run.fresh++;
          decide();
        },
        onError: code => { if (current()) { if (run === winner) onError(code); else fail(run, code); } },
      });
      if (!current()) return handle.close();
      run.handle = handle;
      decide(); // a relay may have delivered segments before it returned
    };
    // Read here first, because a master playlist tells which other candidates are only its own quality levels.
    fetch(run.url, { maxBytes: LIMITS.playlistBytes }).then(res => { if (current()) absorb(run, res); return res; }).catch(() => null).then(open)
      .catch(() => { if (current()) fail(run, 'source_error'); });
  }

  // The page's player loads a master playlist and then one of its levels: one stream, not two to choose from.
  // The level waits, and is tried on its own only if the master fails.
  function absorb(master, res) {
    let playlist;
    try { playlist = parsePlaylist(res.body.toString('utf8'), res.url); } catch { return; }
    if (playlist.type !== 'master') return;
    master.levels = new Set(playlist.variants.map(v => v.url));
    group();
  }

  function group() {
    for (const master of runs) {
      for (const level of runs) {
        if (master === level || !master.levels?.has(level.url) || [master, level].some(r => r.failed || r.master)) continue;
        halt(level);
        level.master = master;
      }
    }
    decide();
  }

  function fail(run, code) {
    if (over || run.failed) return;
    halt(run);
    run.failed = code;
    for (const level of runs.filter(r => r.master === run)) { level.master = null; start(level); }
    decide();
  }

  function decide() {
    if (over || !settled) return;
    const left = [...new Set(runs.filter(r => !r.failed).map(r => r.master ?? r))]; // a master takes its level's place when that is better
    if (!left.length) return finish(() => reject(coded(runs[0]?.failed ?? 'no_stream_found')));
    const [best] = left;
    // Without an alternative one new segment is enough, and the service judges readiness. With one, it takes 3 new segments,
    // or as many different segments in all when the stream had been running before (see relayHls), at least one of them new.
    const { freshSegments, history } = VALIDATE;
    if (!best.handle || !best.fresh) return;
    if (left.length > 1 && best.fresh < freshSegments && !(best.established && best.hashes.size > history)) return;
    winner = best;
    clearTimeout(best.timer);
    finish(() => {
      diag?.mark?.('accepted');
      for (const seg of best.held.splice(0)) onSegment(seg);
      resolve(best.handle);
    });
  }

  const enter = url => {
    let run = runs.find(r => r.url === url);
    if (!run) {
      run = { url, attempt: null, handle: null, timer: null, held: [], hashes: new Set(), fresh: 0, established: false, failed: null, levels: null, master: null };
      runs.push(run);
      if (!over) start(run);
      group();
    }
    return run;
  };
  return {
    enter: url => { if (!settled && runs.length < VALIDATE.candidates) enter(url); },
    settle(ranking) {
      const ranked = ranking.map(enter);
      if (!over) for (const run of runs) if (!ranked.includes(run)) halt(run);
      runs = ranked;
      // An early request can come before the site is ready to serve it, so one that could not be loaded is asked for again.
      if (!over) for (const run of runs) if (run.failed === 'source_unavailable') { run.failed = null; start(run); }
      for (const run of runs) if (run.master && !runs.includes(run.master)) { run.master = null; if (!over) start(run); }
      settled = true;
      group();
      return result;
    },
    close: onAbort,
  };
}

// Loads one page in the guarded browser and returns its playlist URLs that pass the static check, best first.
async function findCandidates({ url, chromium, discover = discoverCandidates, signal, timeoutMs, diag, onCandidate }) {
  chromium ??= require('playwright').chromium;
  const found = await discover({ url, chromium, signal, diag, onCandidate, ...(timeoutMs !== undefined && { timeoutMs }) });
  if (signal?.aborted) throw coded('source_error');
  diag?.mark?.('candidates');
  return [...new Set([].concat(found ?? []))].filter(u => typeof u === 'string' && checkUrl(u) === null).slice(0, VALIDATE.candidates);
}

async function relayCandidates({ candidates, fetch = createFetcher(), onSegment, onError, signal, stallMs = VALIDATE.stallMs, relay = relayHls, diag }) {
  if (!candidates.length) throw coded('no_stream_found');
  if (signal?.aborted) throw coded('source_error');
  return cancellable(await contest({ fetch, onSegment, onError, signal, stallMs, relay, diag }).settle([...new Set(candidates)]), signal);
}

async function openSource({ source, onSegment, onError, fetch = createFetcher(), chromium, discover, signal, stallMs = VALIDATE.stallMs, relay = relayHls, diag }) {
  if (source.kind !== 'public') throw coded('source_error');
  if (signal?.aborted) throw coded('source_error');
  let res = null;
  try {
    res = await fetch(source.url, { maxBytes: LIMITS.playlistBytes });
  } catch (e) {
    if (DIRECT_BLOCKED.includes(e.code)) throw coded('blocked_address');
    if (e.code !== 'too_large') throw coded('source_unavailable');
  }
  if (signal?.aborted) throw coded('source_error');
  diag?.mark?.('fetched');
  if (res && looksLikeHls(res.body)) {
    diag?.mark?.('playlist');
    return cancellable(relay({ url: res.url, fetch, onSegment, onError, firstBody: res.body }), signal);
  }
  const race = contest({ fetch, onSegment, onError, signal, stallMs, relay, diag });
  try {
    const candidates = await findCandidates({ url: source.url, chromium, discover, signal, diag, onCandidate: race.enter });
    if (!candidates.length) throw coded('no_stream_found');
    return cancellable(await race.settle(candidates), signal);
  } catch (e) {
    race.close();
    throw e;
  }
}

module.exports = { parseSource, checkInput, openSource, findCandidates, relayCandidates, cancellable, looksLikeHls, VALIDATE };

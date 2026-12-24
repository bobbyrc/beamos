const crypto = require('node:crypto');
const { checkUrl, createFetcher } = require('./relay-net.cjs');
const { relayHls, LIMITS } = require('./relay-hls.cjs');
const { discoverCandidates } = require('./relay-browser.cjs');

const coded = code => Object.assign(new Error(code), { code });
const DIRECT_BLOCKED = ['blocked_address', 'blocked_url', 'too_many_redirects'];
// Discovered candidates tried in rank order; each must show fresh media within stallMs (the service's segment gap) or the next is tried.
const VALIDATE = { candidates: 4, freshSegments: 3, stallMs: 20000 };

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

// Relays one candidate privately until it proves live: `need` distinct fresh (non-backlog) segments.
// Only then are its held segments handed on; a candidate that errors, stalls or repeats bytes is closed and none of its media is forwarded.
function tryCandidate({ url, fetch, onSegment, onError, signal, need, stallMs, relay, diag }) {
  return new Promise((resolve, reject) => {
    const held = [], hashes = new Set();
    let handle, timer, done = false, committed = false, fresh = 0;
    const onAbort = () => fail('source_error');
    const finish = () => { done = true; clearTimeout(timer); signal?.removeEventListener('abort', onAbort); };
    function fail(code) {
      if (done) return;
      finish();
      handle?.close();
      reject(coded(code));
    }
    const arm = () => { clearTimeout(timer); timer = setTimeout(() => fail('stream_stale'), stallMs); };
    handle = relay({ url, fetch,
      onSegment: seg => {
        if (committed) return onSegment(seg);
        if (done) return; // a rejected candidate's late callback
        const id = crypto.createHash('sha1').update(seg.bytes).digest('hex');
        if (hashes.has(id)) return; // a new sequence number with repeated bytes is not fresh media
        hashes.add(id);
        held.push(seg);
        diag?.mark?.('segment');
        if (seg.backlog) return;
        arm();
        if (++fresh < need) return;
        finish();
        committed = true;
        diag?.mark?.('accepted');
        for (const s of held.splice(0)) onSegment(s);
        resolve(handle);
      },
      onError: code => { if (committed) onError(code); else fail(code); },
    });
    if (done) return handle.close();
    signal?.addEventListener('abort', onAbort, { once: true });
    arm();
  });
}

// Loads one page in the guarded browser and returns its playlist URLs that pass the static check, best first.
async function findCandidates({ url, chromium, discover = discoverCandidates, signal, timeoutMs, diag }) {
  chromium ??= require('playwright').chromium;
  const found = await discover({ url, chromium, signal, diag, ...(timeoutMs !== undefined && { timeoutMs }) });
  if (signal?.aborted) throw coded('source_error');
  diag?.mark?.('candidates');
  return [...new Set([].concat(found ?? []))].filter(u => typeof u === 'string' && checkUrl(u) === null).slice(0, VALIDATE.candidates);
}

async function relayCandidates({ candidates, fetch = createFetcher(), onSegment, onError, signal, stallMs = VALIDATE.stallMs, relay = relayHls, diag }) {
  if (!candidates.length) throw coded('no_stream_found');
  let firstError;
  for (const [i, url] of candidates.entries()) {
    // The last candidate has no alternative, so it is handed on at its first fresh segment and the service judges readiness.
    const need = i === candidates.length - 1 ? 1 : VALIDATE.freshSegments;
    try {
      return cancellable(await tryCandidate({ url, fetch, onSegment, onError, signal, need, stallMs, relay, diag }), signal);
    } catch (e) {
      if (signal?.aborted) throw coded('source_error');
      firstError ??= e.code;
    }
  }
  throw coded(firstError);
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
  const candidates = await findCandidates({ url: source.url, chromium, discover, signal, diag });
  return relayCandidates({ candidates, fetch, onSegment, onError, signal, stallMs, relay, diag });
}

module.exports = { parseSource, checkInput, openSource, findCandidates, relayCandidates, cancellable, looksLikeHls, VALIDATE };

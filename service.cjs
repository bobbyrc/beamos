const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const net = require('node:net');
const os = require('node:os');
const nodePath = require('node:path');
const { makePlaylist, playlistStart, targetDuration, trim, bufferSizes, MiB, SEGMENT_LIMIT, OLDER_LIMIT, PLAYLIST_SECONDS, LONGEST_SECONDS } = require('./relay.cjs');
const relayTvPlayer = require('./relay-tvplayer.cjs');
const { playScreen, LOOP_SECONDS } = require('./relay-screens.cjs');
const { pluginRoutes, matches, loadPlugins, loadInstalled, createCore } = require('./relay-plugins.cjs');

const WINDOWS = process.platform === 'win32';
const STATES = ['idle', 'starting', 'ready', 'recovering', 'failed'];
const LIVE_STATES = new Set(['starting', 'ready', 'recovering']);
const KNOWN_CODES = new Set(['startup_timeout', 'stream_stale', 'source_error', 'source_unavailable', 'no_stream_found', 'encrypted_media', 'unsupported_media', 'not_live', 'blocked_address', 'browser_unavailable', 'browser_missing']);
const DEFAULT_TIMINGS = { startupMs: 75000, readySegments: 3, segmentGapMs: 20000, staleMs: 20000, recoveryMs: 45000, idleMs: 180000, deviceIdleMs: 45000, maxLifetimeMs: 3 * 3600 * 1000 };
const CLOSE_HANDLE_MS = 5000;
const MARK = /^[a-z_]{1,20}$/, MAX_MARKS = 16; // a plugin may name its own steps, never text from a page
const DEFAULT_DURATION = 4.096;
const DEVICE_MB = 128; // for the stream a browser plays, on top of the TV stream's
const SCREEN_CLIPS = 3; // listed at once when a screen starts, enough for a player to begin and to ride out a short delay
const MAX_SCREENS = 10, SCREENS_WINDOW_MS = 600000; // more reconnecting screens than this is a dead source, which clips would hide
const RATE_SECONDS = 20; // less video than this says little about its bit rate
const HOLD_SECONDS = 3; // well under the 10 s hls.js gives a reply
const BODY_LIMIT = 4096;
const CLIENT_LIMIT = 64;
// Chromecast's receiver fetches HLS cross-origin; the 64-hex path is the media's only secret, so * adds no access.
const HLS_CORS = { 'access-control-allow-origin': '*' };
const HLS_PATH = /^\/([0-9a-f]{64})\/(live\.m3u8|(\d{1,12})\.ts)$/;
const DEVICE_PATH = /^\/streams\/device\/([0-9a-f]{24})\/(live\.m3u8|(\d{1,12})\.ts)$/;
// Paths a plugin route may not cover: every core route, and a sample of each media path for a plugin's pattern to be tried on.
const MEDIA_SAMPLE = `/${'0'.repeat(64)}/`;
const CORE_PATHS = ['/clients', '/buffer', '/streams', '/streams/current', '/streams/device', '/plugins', '/plugins/reload', ...['live.m3u8', '1.ts', 'player', 'player.js', 'hls.js', 'player/status'].map(name => MEDIA_SAMPLE + name), ...['live.m3u8', '1.ts'].map(name => `/streams/device/${'0'.repeat(24)}/${name}`), HLS_PATH, DEVICE_PATH, relayTvPlayer.PAGE_PATH];

function readConfig(env) {
  const host = env.BEAMOS_HOST;
  if (!host) throw new Error('BEAMOS_HOST is required');
  if (!net.isIPv4(host)) throw new Error('BEAMOS_HOST must be an IPv4 address');
  const raw = env.BEAMOS_BASE_URL;
  if (!raw) throw new Error('BEAMOS_BASE_URL is required');
  let u;
  try { u = new URL(raw); } catch { throw new Error('BEAMOS_BASE_URL must be an absolute URL'); }
  if ((u.protocol !== 'http:' && u.protocol !== 'https:') || u.username || u.password || u.pathname !== '/' || u.search || u.hash || raw !== `${u.protocol}//${u.host}`) {
    throw new Error('BEAMOS_BASE_URL must be an http(s) origin with no path, query, credentials or trailing slash');
  }
  if (u.hostname === '0.0.0.0' || u.hostname === '[::]') throw new Error('BEAMOS_BASE_URL host must not be a wildcard address');
  const token = env.BEAMOS_TOKEN;
  if (!token || token.length < 32) throw new Error('BEAMOS_TOKEN must be at least 32 characters');
  const socketPath = env.BEAMOS_API_SOCKET;
  if (socketPath !== undefined && (!nodePath.isAbsolute(socketPath) || Buffer.byteLength(socketPath) > 100)) {
    throw new Error('BEAMOS_API_SOCKET must be an absolute path of at most 100 bytes');
  }
  // On Windows it is a named pipe, which has no folder and no mode.
  if (socketPath !== undefined && WINDOWS && !/^\\\\\.\\pipe\\[\w.-]+$/.test(socketPath)) throw new Error('BEAMOS_API_SOCKET must be a pipe such as \\\\.\\pipe\\name');
  const port = env.BEAMOS_PORT;
  if (port !== undefined && !(/^[1-9]\d{0,4}$/.test(port) && Number(port) <= 65535)) throw new Error('BEAMOS_PORT must be a port number');
  const videoOnly = env.BEAMOS_TCP_VIDEO_ONLY === '1';
  if (videoOnly && socketPath === undefined) throw new Error('BEAMOS_TCP_VIDEO_ONLY needs BEAMOS_API_SOCKET, or nothing could control the relay');
  const pluginsDir = env.BEAMOS_PLUGINS_DIR;
  if (pluginsDir !== undefined && !nodePath.isAbsolute(pluginsDir)) throw new Error('BEAMOS_PLUGINS_DIR must be an absolute path');
  const pluginStore = env.BEAMOS_PLUGIN_STORE;
  if (pluginStore !== undefined && !nodePath.isAbsolute(pluginStore)) throw new Error('BEAMOS_PLUGIN_STORE must be an absolute path');
  return { host, baseUrl: raw, token, publicHttps: env.BEAMOS_PUBLIC_HTTPS === '1', ...(env.BEAMOS_HLS_LOG === '1' && { hlsLog: true }), ...(port !== undefined && { port: Number(port) }), ...(socketPath !== undefined && { socketPath }), ...(videoOnly && { videoOnly }), ...(pluginsDir !== undefined && { pluginsDir }), ...(pluginStore !== undefined && { pluginStore }) };
}

// Fails closed: the directory must be ours and private, and only a stale socket we own is removed,
// never another file type or a socket with a live listener.
async function prepareSocket(socketPath) {
  const unsafe = message => Object.assign(new Error(message), { code: 'socket_unsafe' });
  const uid = process.getuid();
  const dir = fs.statSync(nodePath.dirname(socketPath));
  if (!dir.isDirectory() || dir.uid !== uid || (dir.mode & 0o077)) throw unsafe('socket directory must be owned by this user with mode 0700');
  let existing;
  try { existing = fs.lstatSync(socketPath); } catch (error) {
    if (error.code === 'ENOENT') return;
    throw error;
  }
  if (!existing.isSocket() || existing.uid !== uid) throw unsafe('socket path is occupied by another file');
  const stale = await new Promise(resolve => {
    const probe = net.connect(socketPath);
    probe.once('connect', () => { probe.destroy(); resolve(false); });
    probe.on('error', error => resolve(error.code === 'ECONNREFUSED'));
  });
  if (!stale) throw unsafe('socket path has a live listener');
  fs.unlinkSync(socketPath);
}

function defaultLog(event, fields = {}) {
  process.stdout.write(`${JSON.stringify({ event, ...fields })}\n`);
}

const digest = value => crypto.createHash('sha256').update(String(value)).digest();

function sameToken(a, b) {
  const x = Buffer.from(a);
  const y = Buffer.from(b);
  return x.length === y.length && crypto.timingSafeEqual(x, y);
}

function knownCode(code) {
  return KNOWN_CODES.has(code) ? code : 'source_error';
}

// shortcut: a host in capitals or a bare path with no host still passes; tighten if a listing ever carries one.
const logText = v => String(v ?? '').replace(/[\p{C}\u2028\u2029]/gu, '').replace(/\S*(?:\/\/|[a-z0-9-]\.[a-z]{2,}(?![A-Za-z])|(?:\d{1,3}\.){3}\d)\S*/g, '').slice(0, 80);

async function closeHandle(handle) {
  let timer;
  try {
    await Promise.race([
      handle?.close?.(),
      new Promise(resolve => { timer = setTimeout(resolve, CLOSE_HANDLE_MS); timer.unref(); }),
    ]);
  } catch {} finally { clearTimeout(timer); }
}

function sendJson(res, status, body, headers = {}) {
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store', ...headers });
  res.end(JSON.stringify(body));
}

function readBody(req, limit = BODY_LIMIT) {
  return new Promise(resolve => {
    if (Number(req.headers['content-length'] || 0) > limit) return resolve(null);
    const chunks = [];
    let size = 0;
    req.on('data', chunk => {
      size += chunk.length;
      if (size > limit) {
        req.removeAllListeners('data');
        return resolve(null);
      }
      chunks.push(chunk);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', () => resolve(null));
  });
}

// An entry is an IPv4 address or a.b.c.d/n; returns its network base and mask, or null.
function parseClient(entry) {
  if (typeof entry !== 'string') return null;
  const [addr, bits = '32', extra] = entry.split('/');
  if (extra !== undefined || !net.isIPv4(addr) || !/^\d{1,2}$/.test(bits) || Number(bits) > 32) return null;
  const mask = Number(bits) === 0 ? 0 : (0xffffffff << (32 - Number(bits))) >>> 0;
  return { base: (ipv4Int(addr) & mask) >>> 0, mask };
}

const ipv4Int = addr => addr.split('.').reduce((n, octet) => n * 256 + Number(octet), 0);

function validClients(list) {
  return Array.isArray(list) && list.length <= CLIENT_LIMIT && list.every(entry => parseClient(entry) !== null);
}

function createService(options) {
  const { host, baseUrl, token, memory = Math.min(process.constrainedMemory() || Infinity, os.totalmem()), publicHttps = false, hlsLog = false, port = 18763, socketPath, videoOnly = false, parseSource, openSource, log = defaultLog, now = Date.now, tickMs = 1000, plugins: builtIns = [], loadInstalled: readInstalled = () => [] } = options;
  const timings = { ...DEFAULT_TIMINGS, ...options.timings };
  let installed = []; // { name, instance, error }: a skipped plugin keeps its error and no instance
  let plugins = builtIns;
  let routes = pluginRoutes(builtIns, CORE_PATHS);
  const tokenDigest = digest(token);
  const relaySource = () => require('./relay-source.cjs');
  const doParse = (input, opts) => (parseSource || relaySource().parseSource)(input, opts);
  const doOpen = arg => (openSource || relaySource().openSource)(arg);

  // Built-ins come first, so an installed plugin cannot take a link a built-in answers.
  function useInstalled() {
    let found;
    try { found = readInstalled(); } catch (error) { log('plugins_unreadable', { error: error?.code ?? 'error' }); found = []; }
    const redact = text => String(text).replaceAll(token, '[redacted]').slice(0, 200);
    let active = [...builtIns];
    let next = pluginRoutes(builtIns, CORE_PATHS);
    const set = [];
    for (const { name, instance, error } of found) {
      let reason = error;
      if (!reason) {
        try {
          next = pluginRoutes([...active, { name, instance }], CORE_PATHS);
          active = [...active, { name, instance }];
          set.push({ name, instance, error: null });
          continue;
        } catch (failure) {
          reason = String(failure?.message ?? failure).replace(`plugin ${JSON.stringify(name)}: `, '');
          closeHandle(instance);
        }
      }
      const message = redact(reason);
      log('plugin_skipped', { plugin: name, error: message });
      set.push({ name, instance: null, error: message });
    }
    installed = set;
    plugins = active;
    routes = next;
  }
  useInstalled();

  // The first plugin that answers owns the source: it is the one asked to open it, also when the stream recovers.
  function ask(member, ...args) {
    for (const { instance } of plugins) {
      const source = instance[member]?.(...args);
      if (source) return { source, plugin: instance };
    }
    return null;
  }

  function sourceForUrl(url) {
    if (plugins.length) relaySource().checkInput(url);
    return ask('parseSource', url, { publicHttps }) ?? { source: doParse(url, { publicHttps }), plugin: null };
  }

  let interval = null;
  let closing = false;
  let clients = null; // allow list for HLS requests; null lets everyone through
  const sizes = bufferSizes(memory);
  let chosenMb = null; // the memory for the video of the TV stream; null is Automatic

  // One stream at a time, with everything that belongs to it. A device slot is played by a browser through the API.
  function createSlot({ device = false, log, limit }) {
    let state = 'idle';
    let error = null;
    let stream = null;
    let currentId = null;
    let gen = 0;
    const asking = []; // held playlist replies: looked at again on each tick, new segment and change of state

    function setState(next, code = null) {
      wakeHeld(); // a stream that stopped answers its held replies at once
      if (next === state && code === error) return;
      state = next;
      error = code;
      log('state', { state, error });
    }

    function snapshot() {
      const body = { state, error };
      if (state !== 'idle') body.streamId = currentId;
      if (!device && state === 'ready') body.playlistUrl = `${baseUrl}/${stream.hlsToken}/live.m3u8`;
      if (!device && state === 'starting' && !stream.waitingFor) body.earlyPlaylistUrl = `${baseUrl}/${stream.hlsToken}/live.m3u8`;
      if (state === 'starting' && stream.waitingFor) body.waitingFor = stream.waitingFor;
      if (stream?.screen) body.screen = stream.screen.name;
      return body;
    }

    function isCurrent(g) {
      return stream !== null && stream.gen === g;
    }

    async function openStream() {
      const s = stream;
      const g = ++gen;
      s.gen = g;
      s.diag = { mark: name => mark(s, name), wait: what => wait(s, what) };
      const ac = new AbortController();
      s.abort = ac;
      const open = arg => (s.plugin ? s.plugin.open(arg) : doOpen(arg));
      let handle;
      try {
        handle = await open({ source: s.source, onSegment: seg => onSegment(g, seg), onError: code => onError(g, code), signal: ac.signal, diag: s.diag });
      } catch (err) {
        if (isCurrent(g)) fail(knownCode(err?.code));
        return;
      }
      if (!isCurrent(g)) return closeHandle(handle);
      s.handle = handle;
    }

    // When each step of a start was first reached, in ms since the request was accepted.
    function mark(s, name) {
      if (stream !== s || state !== 'starting' || typeof name !== 'string' || !MARK.test(name) || Object.keys(s.marks).length >= MAX_MARKS) return;
      s.marks[name] ??= now() - s.startedAt;
    }

    // A start that waits for something slow, such as a download. Its time does not count. Returns the function that ends the wait.
    function wait(s, what) {
      if (stream !== s || state !== 'starting' || s.waitingFor || what !== 'browser') return () => {};
      const began = now();
      s.waitingFor = what;
      log('waiting', { for: what });
      return () => {
        if (!s.waitingFor) return;
        s.waitingFor = null;
        s.startedAt += now() - began;
      };
    }

    function logStart(s, result) {
      log('start_timing', { result, kind: s.source.kind, ms: { ...s.marks, total: now() - s.startedAt } });
    }

    const listed = s => s.segments.slice(playlistStart(s.segments, DEFAULT_DURATION, s.limit.seconds));

    function begin(source, choice, plugin) {
      currentId = crypto.randomBytes(12).toString('hex');
      stream = {
        gen: 0, hlsToken: crypto.randomBytes(32).toString('hex'), source, choice, plugin, handle: null, abort: null, limit: limit(), segments: [], bytes: 0, seen: new Set(), held: [], seq: 0, dsn: 0, marks: {},
        startedAt: now(), lastSegmentAt: 0, run: 0, lastViewerAt: device ? now() : 0, recoverStartedAt: 0, pendingDiscontinuity: false, waiting: [], screen: null, screens: [],
        end: 0, viewers: new Map(), realAt: 0, target: 0, together: [0, 0],
      };
      setState('starting');
      return openStream();
    }

    function onSegment(g, { bytes, duration, discontinuity, backlog }) {
      if (!isCurrent(g) || !LIVE_STATES.has(state)) return;
      const s = stream;
      mark(s, 'segment');
      const id = crypto.createHash('sha1').update(bytes).digest('hex');
      // A restarted source replays media we already have; backlog held before such a replay is older than it.
      if (s.seen.has(id)) { s.held = []; return; }
      if (s.held.some(h => h.id === id)) return;
      if (discontinuity) s.held = []; // a player starting at the oldest segment would run into the break
      const item = { id, bytes, duration, discontinuity };
      if (backlog) { // may fill the playlist, but only a new segment is evidence of a live feed
        s.held.push(item);
        if (s.held.length > SEGMENT_LIMIT) s.held.shift();
        return;
      }
      const t = now();
      if (s.lastSegmentAt && t - s.lastSegmentAt > timings.segmentGapMs) s.run = 0;
      for (const x of [...s.held.splice(0), item]) {
        s.waiting.push(x);
        s.run++; // segments of this run, backlog included
        s.seen.add(x.id);
        // Only the newest segments count as a replay, so a source that repeats itself later than that is not taken for a frozen one.
        if (s.seen.size > SEGMENT_LIMIT) s.seen.delete(s.seen.values().next().value);
      }
      s.lastSegmentAt = t;
      const seconds = duration ?? DEFAULT_DURATION;
      // Seconds of media that arrived together, now and before: a source that always lists several at once pauses for as long as they last.
      if (t - s.realAt < 1000) s.together[1] += seconds;
      else s.together = [s.together[1] || seconds, seconds];
      Object.assign(s, { realAt: t, target: Math.ceil(seconds) });
      if ((state === 'starting' || state === 'recovering') && s.run >= timings.readySegments) {
        if (state === 'starting') logStart(s, 'ready');
        setState('ready');
        if (s.diag) s.diag.done = true;
        if (!s.lastViewerAt) s.lastViewerAt = t;
      }
      if (state === 'ready' || (state === 'recovering' && !s.screen)) listWaiting(s);
    }

    // Real media waits while a screen shows and during a start, where a first viewer would bring the screen up behind it.
    function listWaiting(s) {
      if (s.screen) {
        store(s, s.screen.next('out'));
        log('screen', { screen: null });
        Object.assign(s, { screen: null, pendingDiscontinuity: true });
      }
      for (const x of s.waiting.splice(0)) store(s, x);
    }

    // A viewer's position is a guess: it plays on from the first segment it asked for. Opening the video, a pause and a stall
    // are not seen, so the guess can only be too far ahead, and a screen comes too early rather than after a freeze.
    const playhead = v => v.position + (now() - v.at) / 1000;

    function noteSegment(s, peer, segment) {
      const v = s.viewers.get(peer);
      if (!v) return;
      // It began, jumped or was opened again. One back is only a retry. Asking for the next one shows that it was paused if the
      // guess is already past that segment.
      if (v.seq === undefined || Math.abs(segment.seq - v.seq) > 1 || (segment.seq > v.seq && playhead(v) > segment.start)) Object.assign(v, { position: segment.start, at: now(), seq: segment.seq });
      v.seq = Math.max(v.seq, segment.seq);
    }

    function noteAsk(s, peer) {
      const v = s.viewers.get(peer) ?? { same: 0 };
      s.viewers.set(peer, v);
      v.same = v.listed === s.seq ? v.same + 1 : 0;
      v.listed = s.seq;
      return v;
    }

    // Asked for each playlist request: in how many seconds must the reconnecting screen start, because this viewer runs out of
    // video before it asks again? 0: now. Infinity: not for this request.
    function screenIn(s, v) {
      if (s.screen || !v.same || state === 'starting') return Infinity;
      const silent = (now() - s.realAt) / 1000;
      if (v.seq === undefined) return silent > Math.min(32, Math.max(12, 3 * s.target + 2)) ? 0 : Infinity; // never took a segment: no guess
      // Measured: after an unchanged playlist hls.js asks again in half a target duration, Apple's player in that or up to 2, 3, 4, then 5 s.
      const nextAsk = Math.max(targetDuration(listed(s), DEFAULT_DURATION) / 2, Math.min(5, v.same + 1));
      if (s.end - playhead(v) >= nextAsk + 1) return Infinity;
      // Healthy streams never came closer than 0.2 s to this in simulations with late listings, slow downloads and segments listed in pairs.
      return Math.max(0, 1.1 * Math.min(...s.together) + 3.2 - silent);
    }

    // A reply that is a little too early for the screen waits for it, or for new video. Otherwise a viewer with short segments
    // freezes before it asks again.
    async function screenIfNeeded(s, peer) {
      const v = noteAsk(s, peer);
      for (let wait; stream === s && (wait = screenIn(s, v)) <= HOLD_SECONDS;) {
        if (wait === 0) return showScreen('reconnecting');
        const seq = s.seq;
        await new Promise(resolve => asking.push(resolve));
        if (s.seq !== seq) return;
      }
    }

    // Clips are never evidence of a live feed: they touch neither the readiness count nor any time limit.
    function showScreen(name) {
      const s = stream;
      if (s.screen) return;
      if (name === 'reconnecting') {
        s.screens = [...s.screens.filter(at => now() - at < SCREENS_WINDOW_MS), now()];
        if (s.screens.length > MAX_SCREENS) return fail('stream_stale');
      }
      mark(s, 'screen');
      log('screen', { screen: name });
      Object.assign(s, { screen: { name, next: playScreen(name), due: now() - (SCREEN_CLIPS - 1) * LOOP_SECONDS * 1000 }, pendingDiscontinuity: true });
      feedScreen(s);
    }

    function feedScreen(s) {
      for (; s.screen.due <= now(); s.screen.due += LOOP_SECONDS * 1000) store(s, s.screen.next());
    }

    function store(s, { bytes, duration, discontinuity }) {
      const disc = s.seq > 0 && (!!discontinuity || s.pendingDiscontinuity); // nothing before the first segment to break from
      s.pendingDiscontinuity = false;
      if (disc) s.dsn++;
      for (const v of s.viewers.values()) if (playhead(v) > s.end) Object.assign(v, { position: s.end, at: now() }); // it froze at the end
      s.segments.push({ seq: ++s.seq, bytes, duration, discontinuity: disc, dsn: s.dsn, start: s.end, clip: s.screen !== null });
      s.end += duration ?? DEFAULT_DURATION;
      s.bytes += bytes.length;
      wakeHeld();
      s.bytes = trim(s.segments, s.bytes, s.limit, DEFAULT_DURATION);
    }

    function onError(g, code) {
      if (!isCurrent(g)) return;
      if (state === 'ready') recover();
      else fail(knownCode(code));
    }

    function recover() {
      const s = stream;
      setState('recovering');
      Object.assign(s, { recoverStartedAt: now(), run: 0, held: [], lastSegmentAt: 0, pendingDiscontinuity: !s.screen });
      const old = s.handle;
      s.handle = null;
      s.abort?.abort();
      closeHandle(old);
      return openStream();
    }

    function fail(code) {
      const old = stream;
      const starting = state === 'starting';
      stream = null;
      if (old) {
        old.abort?.abort();
        closeHandle(old.handle);
      }
      setState('failed', code);
      if (starting && old) logStart(old, code);
      if (starting && old?.diag?.stage) {
        const { stage, playlists, media, backlog, fresh, video } = old.diag;
        log('start_failed', { error: code, stage, elapsedMs: now() - old.startedAt, playlists, media, backlog, fresh, ...(video && { video }), ...old.choice });
      }
    }

    async function stop() {
      const old = stream;
      stream = null;
      currentId = null;
      setState('idle');
      if (old) {
        old.abort?.abort();
        await closeHandle(old.handle);
      }
    }

    const wakeHeld = () => { for (const resolve of asking.splice(0)) resolve(); };

    // A viewer who paused may ask for nothing, so it is waited for as long as its place can still be listed.
    // A paused browser goes on asking, also from a hidden tab.
    function idleMs(s) {
      if (device) return timings.deviceIdleMs;
      return s.viewers.size ? Math.max(timings.idleMs, (s.end - (listed(s)[0]?.start ?? s.end)) * 1000) : timings.idleMs;
    }

    function tick() {
      wakeHeld();
      if (!stream) return;
      const s = stream;
      const t = now();
      if (t - s.startedAt > timings.maxLifetimeMs) return void stop();
      if (s.screen) feedScreen(s);
      if (state === 'starting') {
        if (!s.waitingFor && t - s.startedAt > timings.startupMs) fail('startup_timeout');
        else if (device && t - s.lastViewerAt > idleMs(s)) void stop(); // a closed tab says nothing
      } else if (state === 'ready') {
        if (t - s.lastSegmentAt > timings.staleMs) recover();
        else if (t - s.lastViewerAt > idleMs(s)) void stop();
      } else if (state === 'recovering') {
        if (t - s.recoverStartedAt > timings.recoveryMs) fail('stream_stale');
        else if (t - s.lastViewerAt > idleMs(s)) void stop();
      }
    }

    // The limit changed under a running stream.
    function resize() {
      const s = stream;
      if (!s) return;
      // Once some are unlisted, a longer window must not list them again. Dropping the first one has playlistStart see to that.
      if (s.segments[0]?.seq === 1 && listed(s).length < s.segments.length) s.bytes -= s.segments.shift().bytes.length;
      s.limit = limit();
      s.bytes = trim(s.segments, s.bytes, s.limit, DEFAULT_DURATION);
    }

    return {
      begin, stop, tick, resize, snapshot, showScreen, screenIfNeeded, noteSegment,
      get state() { return state; },
      get live() { return LIVE_STATES.has(state); },
      get stream() { return stream; },
      get id() { return currentId; },
    };
  }

  // Automatic lists no more than the window every kind of TV has been used with.
  const tv = createSlot({ log, limit: () => ({ bytes: (chosenMb ?? sizes.automatic) * MiB, seconds: chosenMb === null ? PLAYLIST_SECONDS : LONGEST_SECONDS }) });
  const device = createSlot({
    device: true,
    log: (event, fields) => log(event, { ...fields, for: 'device' }),
    limit: () => ({ bytes: Math.min(DEVICE_MB, chosenMb ?? sizes.automatic) * MiB, seconds: PLAYLIST_SECONDS }),
  });
  const slots = [tv, device];
  const tick = () => slots.forEach(slot => slot.tick());

  function authorized(req) {
    const header = req.headers.authorization;
    if (typeof header !== 'string' || !header.startsWith('Bearer ')) return false;
    return crypto.timingSafeEqual(digest(header.slice(7)), tokenDigest);
  }

  function clientAllowed(req) {
    const peer = (req.socket.remoteAddress || '').replace(/^::ffff:/, '');
    if (!net.isIPv4(peer)) return false;
    const ip = ipv4Int(peer);
    return clients.some(entry => { const rule = parseClient(entry); return ((ip & rule.mask) >>> 0) === rule.base; });
  }

  // Diagnosis only: never log the path or token. Logged on finish so status is what was actually sent.
  function logRequest(req, res, name, seq, extra = {}) {
    if (!hlsLog) return;
    res.once('finish', () => log('hls_request', {
      peer: (req.socket.remoteAddress || '').replace(/^::ffff:/, ''), method: req.method,
      kind: name === 'live.m3u8' ? 'playlist' : name === 'page' ? 'page' : 'segment', ...(seq !== undefined && { seq: Number(seq) }),
      status: res.statusCode, range: req.headers.range !== undefined,
      ua: String(req.headers['user-agent'] || '').replace(/[^\x20-\x7e]/g, '').slice(0, 80), ...extra,
    }));
  }

  // Shared by HLS and the player routes: client allow list, then method, then the live stream's token.
  function gate(req, res, token, { methods, allow, headers = {} }) {
    if (clients && !clientAllowed(req)) {
      log('hls_forbidden', { peer: (req.socket.remoteAddress || '').replace(/^::ffff:/, '') });
      sendJson(res, 403, { error: 'forbidden' }, headers);
      return false;
    }
    if (!methods.includes(req.method)) {
      res.writeHead(405, { ...headers, ...(allow && { allow }) }).end();
      return false;
    }
    if (!tv.live || !sameToken(token, tv.stream.hlsToken)) {
      res.writeHead(404, headers).end();
      return false;
    }
    return true;
  }

  async function serveHls(req, res, m) {
    logRequest(req, res, m[2], m[3]);
    if (!gate(req, res, m[1], { methods: ['GET', 'HEAD'] })) return;
    return serveMedia(res, tv, m[2], m[3], req.socket.remoteAddress);
  }

  async function serveMedia(res, slot, name, number, peer) {
    const s = slot.stream;
    s.lastViewerAt = now();
    if (name === 'live.m3u8') {
      if (slot.state === 'starting') slot.showScreen('starting');
      await slot.screenIfNeeded(s, peer);
      if (slot.stream !== s) return res.writeHead(404).end(); // stopped meanwhile, or ended by too many screens
      return res.writeHead(200, { 'content-type': 'application/vnd.apple.mpegurl', 'cache-control': 'no-store', ...(slot === tv && HLS_CORS) })
        .end(makePlaylist(s.segments, DEFAULT_DURATION, s.limit.seconds));
    }
    const seg = s.segments.find(item => item.seq === Number(number));
    if (!seg) return res.writeHead(404).end();
    slot.noteSegment(s, peer, seg);
    return res.writeHead(200, { 'content-type': 'video/mp2t', 'content-length': seg.bytes.length, 'cache-control': 'no-store', ...(slot === tv && HLS_CORS) }).end(seg.bytes);
  }

  function servePage(req, res, m) {
    const [, token, name] = m;
    if (name === 'player/status') {
      if (!gate(req, res, token, { methods: ['POST'], allow: 'POST', headers: relayTvPlayer.SECURITY_HEADERS })) return;
      return postPlayerStatus(req, res);
    }
    const asks = req.method === 'HEAD'; // the Fire TV app, every 15 s, also when its page is stuck: no viewer
    if (!asks) logRequest(req, res, 'page');
    if (!gate(req, res, token, { methods: ['GET', 'HEAD'], headers: relayTvPlayer.SECURITY_HEADERS })) return;
    if (!asks) tv.stream.lastViewerAt = now();
    const asset = relayTvPlayer.asset(name);
    return res.writeHead(200, { 'content-type': asset.type, 'content-length': asset.body.length, ...asset.headers }).end(asset.body);
  }

  // The viewer's page reports what it is doing; kept only on the stream, and never counts as a viewer.
  async function postPlayerStatus(req, res) {
    const H = relayTvPlayer.SECURITY_HEADERS;
    const type = String(req.headers['content-type'] || '').toLowerCase();
    if (!type.startsWith('application/json')) return sendJson(res, 415, { error: 'unsupported_media_type' }, H);
    const current = tv.stream;
    const raw = await readBody(req, 512);
    if (tv.stream !== current || !tv.live) return res.writeHead(404, H).end();
    if (raw === null) {
      req.resume();
      return sendJson(res, 413, { error: 'payload_too_large' }, { ...H, connection: 'close' });
    }
    const report = relayTvPlayer.parseReport(raw);
    if (!report) return sendJson(res, 400, { error: 'invalid_request' }, H);
    const peer = (req.socket.remoteAddress || '').replace(/^::ffff:/, '');
    const t = now();
    // An older page in another tab must not speak over the page that replaced it.
    const held = current.report;
    const stale = held && held.peer === peer && held.page > report.page && t - held.at < 15000;
    if (!stale) current.report = { ...report, peer, at: t };
    return res.writeHead(204, H).end();
  }

  async function postStream(req, res, slot) {
    if (req.method !== 'POST') return sendJson(res, 405, { error: 'method_not_allowed' }, { allow: 'POST' });
    if (closing) return sendJson(res, 503, { error: 'shutting_down' });
    const type = String(req.headers['content-type'] || '').toLowerCase();
    if (!type.startsWith('application/json')) return sendJson(res, 415, { error: 'unsupported_media_type' });
    const raw = await readBody(req);
    if (raw === null) {
      req.resume();
      return sendJson(res, 413, { error: 'payload_too_large' }, { connection: 'close' });
    }
    let payload = null;
    try { payload = JSON.parse(raw.toString('utf8')); } catch {}
    if (!payload || typeof payload !== 'object' || (typeof payload.url !== 'string' && typeof payload.choiceId !== 'string') || (payload.url !== undefined && payload.choiceId !== undefined)) return sendJson(res, 400, { error: 'invalid_request' });
    while (reloading) await reloading; // nothing awaited between here and begin(), so the stream uses the set that is current then
    if (closing) return sendJson(res, 503, { error: 'shutting_down' });
    if (slot.live) return sendJson(res, 409, slot.snapshot());
    let found = null;
    try {
      if (payload.choiceId === undefined) found = sourceForUrl(payload.url);
      else if (/^[0-9a-f]{32}$/.test(payload.choiceId)) found = ask('resolveChoice', payload.choiceId);
    } catch { return sendJson(res, 400, { error: 'unsupported_url' }); }
    if (!found?.source) return sendJson(res, 400, { error: 'unsupported_url' });
    const { provider, event, server, ...wanted } = found.source;
    const choice = payload.choiceId !== undefined && provider ? { provider: logText(provider), eventName: logText(event), server: logText(server) } : null;
    log('stream_requested', { kind: found.source.kind, ...choice, ...(slot === device && { for: 'device' }) });
    slot.begin(wanted, choice, found.plugin);
    return sendJson(res, 202, slot.snapshot());
  }

  // Reads a PUT body that must be exactly {[key]: value}. Undefined: refused, and already answered.
  async function putValue(req, res, key) {
    const type = String(req.headers['content-type'] || '').toLowerCase();
    if (!type.startsWith('application/json')) return sendJson(res, 415, { error: 'unsupported_media_type' });
    const raw = await readBody(req);
    if (raw === null) {
      req.resume();
      return sendJson(res, 413, { error: 'payload_too_large' }, { connection: 'close' });
    }
    let payload = null;
    try { payload = JSON.parse(raw.toString('utf8')); } catch {}
    const keys = payload && typeof payload === 'object' && !Array.isArray(payload) ? Object.keys(payload) : [];
    if (keys.length !== 1 || keys[0] !== key) return sendJson(res, 400, { error: 'invalid_request' });
    return payload[key];
  }

  async function putClients(req, res) {
    const value = await putValue(req, res, 'clients');
    if (value === undefined) return;
    if (value !== null && !validClients(value)) return sendJson(res, 400, { error: 'invalid_request' });
    clients = value;
    return sendJson(res, 200, { clients });
  }

  function bufferView() {
    const video = (tv.stream?.segments ?? []).filter(segment => !segment.clip); // a screen's clips are far smaller
    const seconds = video.reduce((sum, segment) => sum + (segment.duration ?? DEFAULT_DURATION), 0);
    const known = seconds >= RATE_SECONDS;
    return {
      megabytes: chosenMb, inUse: chosenMb ?? sizes.automatic, ...sizes, automaticSeconds: PLAYLIST_SECONDS, maxSeconds: LONGEST_SECONDS,
      bitsPerSecond: known ? Math.round(video.reduce((sum, segment) => sum + segment.bytes.length, 0) * 8 / seconds) : null,
      unlistedSeconds: known ? Math.max(1, Math.round(OLDER_LIMIT * seconds / video.length)) : null, // held, but no longer to be seen
    };
  }

  async function putBuffer(req, res) {
    const value = await putValue(req, res, 'megabytes');
    if (value === undefined) return;
    if (value !== null && !(Number.isInteger(value) && value >= sizes.min && value <= sizes.max)) return sendJson(res, 400, { error: 'invalid_request' });
    chosenMb = value;
    for (const slot of slots) slot.resize();
    log('buffer', { megabytes: chosenMb, inUse: chosenMb ?? sizes.automatic });
    return sendJson(res, 200, bufferView());
  }

  // Plugin routes sit behind the core's auth. A POST body is read the same way as PUT /clients.
  async function servePlugin(req, res, path) {
    while (reloading) await reloading;
    const hits = routes.filter(r => matches(r.path, path));
    if (!hits.length) return sendJson(res, 404, { error: 'not_found' });
    const hit = hits.find(r => r.method === req.method);
    if (!hit) return sendJson(res, 405, { error: 'method_not_allowed' }, { allow: [...new Set(hits.map(r => r.method))].join(', ') });
    let payload = null;
    if (hit.method === 'POST') {
      const type = String(req.headers['content-type'] || '').toLowerCase();
      if (!type.startsWith('application/json')) return sendJson(res, 415, { error: 'unsupported_media_type' });
      const raw = await readBody(req);
      if (raw === null) {
        req.resume();
        return sendJson(res, 413, { error: 'payload_too_large' }, { connection: 'close' });
      }
      try { payload = JSON.parse(raw.toString('utf8')); } catch {}
    }
    const { status = 200, json, body, headers } = await hit.handler({ match: typeof hit.path === 'string' ? null : path.match(hit.path), payload });
    if (json !== undefined) return sendJson(res, status, json, headers);
    return res.writeHead(status, { ...headers, 'content-length': body.length }).end(body);
  }

  function pluginList() {
    const list = [
      ...builtIns.map(p => ({ name: p.name, source: 'built-in', loaded: true, error: null })),
      ...installed.map(p => ({ name: p.name, source: 'installed', loaded: !p.error, error: p.error })),
    ];
    return { plugins: list.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0)) }; // stable, so a built-in stays first on a clash
  }

  let reloading = null; // the reload in progress; requests that would use a plugin wait for it
  async function reload(res) {
    while (reloading) await reloading;
    if (closing) return sendJson(res, 503, { error: 'shutting_down' });
    if (slots.some(slot => slot.live)) return sendJson(res, 409, { error: 'busy' });
    reloading = swap().finally(() => { reloading = null; });
    await reloading;
    return sendJson(res, 200, pluginList());
  }

  async function swap() {
    await Promise.all(installed.filter(p => p.instance && !p.error).map(p => closeHandle(p.instance)));
    if (!closing) useInstalled();
    else installed = []; // already closed above; close() must not close them again
  }

  async function serveStream(req, res, slot, allow) {
    if (req.method === 'GET') {
      const body = slot.snapshot();
      if (slot.stream?.report) {
        const { at, ...player } = slot.stream.report;
        body.player = { ...player, ageMs: Math.max(0, now() - at) };
      }
      return sendJson(res, 200, body);
    }
    if (req.method === 'DELETE') {
      const wanted = new URL(req.url, 'http://x').searchParams.get('streamId');
      if (wanted !== null && slot.state !== 'idle' && (wanted === '' || wanted.length > 64 || wanted !== slot.id)) {
        return sendJson(res, 409, slot.snapshot());
      }
      await slot.stop();
      return sendJson(res, 200, slot.snapshot());
    }
    return sendJson(res, 405, { error: 'method_not_allowed' }, { allow });
  }

  async function route(req, res, media, api) {
    const path = req.url.split('?')[0];
    const m = path.match(HLS_PATH);
    if (m) return media ? serveHls(req, res, m) : sendJson(res, 404, { error: 'not_found' });
    const page = path.match(relayTvPlayer.PAGE_PATH);
    if (page) return media ? servePage(req, res, page) : sendJson(res, 404, { error: 'not_found' });
    if (!api) return sendJson(res, 404, { error: 'not_found' });
    if (!authorized(req)) return sendJson(res, 401, { error: 'unauthorized' }, { 'www-authenticate': 'Bearer' });
    if (path === '/clients') {
      if (req.method === 'GET') return sendJson(res, 200, { clients });
      if (req.method === 'PUT') return putClients(req, res);
      return sendJson(res, 405, { error: 'method_not_allowed' }, { allow: 'GET, PUT' });
    }
    if (path === '/buffer') {
      if (req.method === 'GET') return sendJson(res, 200, bufferView());
      if (req.method === 'PUT') return putBuffer(req, res);
      return sendJson(res, 405, { error: 'method_not_allowed' }, { allow: 'GET, PUT' });
    }
    if (path === '/plugins') {
      if (req.method === 'GET') return sendJson(res, 200, pluginList());
      return sendJson(res, 405, { error: 'method_not_allowed' }, { allow: 'GET' });
    }
    if (path === '/plugins/reload') {
      if (req.method === 'POST') return reload(res);
      return sendJson(res, 405, { error: 'method_not_allowed' }, { allow: 'POST' });
    }
    if (path === '/streams') return postStream(req, res, tv);
    if (path === '/streams/current') return serveStream(req, res, tv, 'GET, DELETE');
    if (path === '/streams/device') return req.method === 'POST' ? postStream(req, res, device) : serveStream(req, res, device, 'GET, POST, DELETE');
    const own = path.match(DEVICE_PATH);
    if (own) {
      logRequest(req, res, own[2], own[3], { for: 'device' });
      if (req.method !== 'GET') return sendJson(res, 405, { error: 'method_not_allowed' }, { allow: 'GET' });
      if (!device.live || own[1] !== device.id) return sendJson(res, 404, { error: 'not_found' });
      // shortcut: browsers that watch together count as one viewer, so a reconnecting screen may come late for one of them; tell them apart if that shows.
      return serveMedia(res, device, own[2], own[3], 'device');
    }
    return servePlugin(req, res, path);
  }

  // The TCP listener serves HA, the API and VLC media; the optional Unix socket is a private control channel with the same authenticated API and none of the media that needs no token.
  // With videoOnly the TCP listener serves that media and nothing else.
  function makeServer(media, api) {
    const srv = http.createServer((req, res) => {
      route(req, res, media, api).catch(() => res.destroy());
    });
    srv.requestTimeout = 10000;
    srv.headersTimeout = 5000;
    srv.keepAliveTimeout = 5000;
    srv.maxConnections = 64;
    return srv;
  }
  const server = makeServer(true, !videoOnly);
  const socketServer = socketPath ? makeServer(false, true) : null;

  const listenOn = (srv, ...args) => new Promise((resolve, reject) => {
    srv.once('error', reject);
    srv.listen(...args, () => {
      srv.off('error', reject);
      resolve();
    });
  });
  const closeServer = srv => new Promise(resolve => {
    if (!srv.listening) return resolve();
    srv.close(() => resolve());
    srv.closeAllConnections();
  });

  async function listen() {
    await listenOn(server, port, host);
    if (socketServer) {
      try {
        if (!WINDOWS) await prepareSocket(socketPath);
        await listenOn(socketServer, socketPath); // Windows refuses a pipe name that is in use
        if (!WINDOWS) fs.chmodSync(socketPath, 0o600);
      } catch (error) {
        await closeServer(socketServer);
        await closeServer(server);
        throw error;
      }
    }
    if (tickMs > 0) interval = setInterval(tick, tickMs);
  }

  async function close() {
    closing = true;
    clearInterval(interval);
    interval = null;
    const closed = Promise.all([server, socketServer].filter(Boolean).map(srv => new Promise(resolve => (srv.listening ? srv.close(() => resolve()) : resolve()))));
    const builtInsClosed = Promise.all(builtIns.map(p => closeHandle(p.instance)));
    if (reloading) await reloading; // a reload that is running decides which installed instances are still open
    const installedClosed = Promise.all(installed.map(p => closeHandle(p.instance)));
    await Promise.all(slots.map(slot => slot.stop()));
    server.closeAllConnections();
    socketServer?.closeAllConnections();
    await closed;
    await builtInsClosed;
    await installedClosed;
  }

  // Test hook: the playlist path is not in the snapshot until ready, but tests need it while starting.
  const playlistPath = () => (tv.stream ? `/${tv.stream.hlsToken}/live.m3u8` : null);

  return { server, socketServer, listen, close, tick, snapshot: tv.snapshot, playlistPath };
}

module.exports = { createService, readConfig, STATES };

if (require.main === module) {
  let config;
  try {
    config = readConfig(process.env);
  } catch (error) {
    console.error(`Config error: ${error.message}`);
    process.exit(2);
  }
  let service;
  try {
    const pluginsDir = config.pluginsDir ?? nodePath.join(__dirname, 'plugins');
    const core = createCore(config);
    const plugins = loadPlugins(pluginsDir, core);
    service = createService({ ...config, plugins, ...(config.pluginStore !== undefined && { loadInstalled: () => loadInstalled(config.pluginStore, core, pluginsDir) }) });
  } catch (error) {
    console.error(`Plugin error: ${error.message}`);
    process.exit(2);
  }
  const shutdown = async () => {
    setTimeout(() => process.exit(1), 10000).unref();
    await service.close();
    process.exit(0);
  };
  require('./relay-browser.cjs').removeLeftProfiles();
  process.once('SIGINT', shutdown);
  process.once('SIGTERM', shutdown);
  service.listen().then(
    () => defaultLog('listening'),
    error => {
      defaultLog('fatal', { error: error.code || 'listen_failed' });
      process.exit(1);
    },
  );
}

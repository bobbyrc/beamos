#!/usr/bin/env node
// Fake Beamos relay for the Home Assistant integration test. Offline, no dependencies.
'use strict';
const http = require('node:http');

const PORT = 18799;
const TOKEN = 'Bearer test-token';
const PLAYLIST = 'http://192.0.2.10:18763/abc123/live.m3u8';
const REPLACEMENT_ID = 'replacement-B/1';
const SCENARIOS = ['ready', 'slowready', 'vanish', 'fail', 'never', 'busy', 'rejectstart', 'garbage', 'replace', 'noid'];

let scenario = 'ready';
let state = 'idle';
let error = null;
let playlistUrl = null;
let streamId = null;
let counter = 0;
let issued = [];
let timers = [];
let requests = [];

function clearTimers() {
  for (const t of timers) clearTimeout(t);
  timers = [];
}

function setScenario(name) {
  clearTimers();
  scenario = name;
  counter = 0;
  issued = [];
  requests = [];
  error = null;
  playlistUrl = null;
  streamId = null;
  state = 'idle';
  // busy: a stream is already active, so every POST gets 409.
  if (name === 'busy') {
    streamId = 'busy-0/1';
    state = 'starting';
  }
}

function send(res, code, body) {
  res.writeHead(code, { 'content-type': 'application/json' });
  res.end(JSON.stringify(body));
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let data = '';
    req.on('data', (chunk) => {
      data += chunk;
      if (data.length > 1e6) req.destroy();
    });
    req.on('end', () => resolve(data));
    req.on('error', reject);
  });
}

function parseBody(raw) {
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return raw;
  }
}

function control(req, res, path, raw) {
  if (req.method === 'POST' && path === '/_scenario') {
    const name = parseBody(raw)?.name;
    if (!SCENARIOS.includes(name)) return send(res, 400, { error: 'unknown scenario' });
    setScenario(name);
    return send(res, 200, { scenario, state });
  }
  if (req.method === 'GET' && path === '/_log') {
    return send(res, 200, { scenario, state, streamId, error, issued, requests });
  }
  return send(res, 404, { error: 'not found' });
}

function relay(req, res, rawUrl, path, raw) {
  const auth = req.headers.authorization ?? null;
  const entry = { method: req.method, path: rawUrl, auth, body: parseBody(raw), status: null };
  requests.push(entry);
  res.on('finish', () => { entry.status = res.statusCode; });
  if (auth !== TOKEN) return send(res, 401, { error: 'unauthorized' });

  if (req.method === 'POST' && path === '/streams') {
    if (scenario === 'rejectstart') return send(res, 400, { error: 'blocked_address' });
    if (scenario === 'garbage') return send(res, 400, { error: 'see https://secret.example/x' });
    if (state !== 'idle' && state !== 'failed') return send(res, 409, { state, error: 'busy' });
    // noid: accept without a stream ID and leave the relay idle.
    if (scenario === 'noid') return send(res, 202, { state: 'starting', error: null });

    const id = `s-${++counter}-x/y`;
    streamId = id;
    issued.push(id);
    state = 'starting';
    error = null;
    playlistUrl = null;
    send(res, 202, { state: 'starting', error: null, streamId: id });
    if (scenario === 'ready' || scenario === 'slowready') {
      const readyAfter = scenario === 'slowready' ? 6000 : 4000;
      timers.push(setTimeout(() => {
        if (streamId === id) { state = 'ready'; playlistUrl = PLAYLIST; }
      }, readyAfter));
    } else if (scenario === 'vanish') {
      // The relay drops the stream by itself: idle again, no stream ID.
      timers.push(setTimeout(() => {
        if (streamId === id) { state = 'idle'; streamId = null; playlistUrl = null; }
      }, 2000));
    } else if (scenario === 'fail') {
      timers.push(setTimeout(() => {
        if (streamId === id) { state = 'failed'; error = 'source_unavailable'; }
      }, 4000));
    } else if (scenario === 'replace') {
      // The relay itself swaps in another stream while the script is waiting.
      timers.push(setTimeout(() => {
        if (streamId !== id) return;
        streamId = REPLACEMENT_ID;
        issued.push(REPLACEMENT_ID);
        state = 'ready';
        playlistUrl = PLAYLIST;
      }, 2000));
    }
    return;
  }

  if (req.method === 'GET' && path === '/streams/current') {
    const out = { state, error };
    if (state !== 'idle') out.streamId = streamId;
    if (state === 'ready') out.playlistUrl = playlistUrl;
    return send(res, 200, out);
  }

  if (req.method === 'DELETE' && path === '/streams/current') {
    // Scoped stop: the query streamId must name the active stream. No query is a manual stop.
    const want = new URL(rawUrl, 'http://relay.invalid').searchParams.get('streamId');
    if (want !== null && (state === 'idle' || want !== streamId)) {
      return send(res, 409, { error: 'stream_mismatch' });
    }
    clearTimers();
    state = 'idle';
    error = null;
    playlistUrl = null;
    streamId = null;
    return send(res, 200, { state: 'idle', error: null });
  }

  return send(res, 404, { error: 'not found' });
}

const server = http.createServer(async (req, res) => {
  const raw = await readBody(req);
  const path = new URL(req.url, 'http://relay.invalid').pathname;
  if (path.startsWith('/_')) return control(req, res, path, raw);
  return relay(req, res, req.url, path, raw);
});

server.listen(PORT, '127.0.0.1', () => {
  console.log(`fake relay listening on ${PORT}`);
});

const crypto = require('node:crypto');
const fs = require('node:fs');
const nodePath = require('node:path');

const PAGE_PATH = /^\/([0-9a-f]{64})\/(player|player\.js|hls\.js|player\/status)$/;
const SECURITY_HEADERS = { 'cache-control': 'no-store', 'x-content-type-options': 'nosniff', 'referrer-policy': 'no-referrer' };
const STATES = new Set(['loading', 'playing', 'buffering', 'paused', 'error', 'left']);
const REPORT_KEYS = ['fullscreen', 'muted', 'page', 'position', 'recoveries', 'state', 'visible'];
// In full screen Chromium shows its own video controls, which take a tap before the page gets a click: they stay hidden.
const CSS = 'html,body{margin:0;height:100%;background:#000;overflow:hidden} video{width:100%;height:100%;object-fit:contain;display:block} video::-webkit-media-controls{display:none!important} #note{position:fixed;left:0;right:0;bottom:12%;margin:0 auto;width:max-content;max-width:80%;padding:.6em 1em;border-radius:8px;background:rgba(0,0,0,.75);color:#fff;font:500 28px/1.35 system-ui,sans-serif;text-align:center} #note:empty{display:none}';
const HTML = `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Beamos</title><meta name="viewport" content="width=device-width,initial-scale=1"><style>${CSS}</style></head><body><video id="video" muted playsinline></video><p id="note" role="status"></p><script src="hls.js"></script><script src="player.js"></script></body></html>`;
// hls.js plays through a blob: MediaSource and runs its demuxer in a blob: worker, so media and worker allow blob: only.
const CSP = `default-src 'none'; script-src 'self'; style-src 'sha256-${crypto.createHash('sha256').update(CSS).digest('base64')}'; connect-src 'self'; media-src blob:; worker-src blob:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`;

const cache = new Map();

function load(name) {
  if (name === 'player') return { type: 'text/html; charset=utf-8', body: Buffer.from(HTML), headers: { ...SECURITY_HEADERS, 'content-security-policy': CSP } };
  if (name === 'player.js') return { type: 'text/javascript; charset=utf-8', body: fs.readFileSync(nodePath.join(__dirname, 'relay-tvpage.cjs')), headers: SECURITY_HEADERS };
  return { type: 'text/javascript; charset=utf-8', body: fs.readFileSync(require.resolve('hls.js/dist/hls.min.js')), headers: SECURITY_HEADERS };
}

function asset(name) {
  if (!cache.has(name)) cache.set(name, load(name));
  return cache.get(name);
}

// Returns the report with exactly the contract's keys, or null. JSON cannot carry NaN, but 1e999 parses to Infinity.
function parseReport(buffer) {
  let body;
  try { body = JSON.parse(buffer.toString('utf8')); } catch { return null; }
  if (!body || typeof body !== 'object' || Array.isArray(body)) return null;
  const keys = Object.keys(body).sort();
  if (keys.length !== REPORT_KEYS.length || keys.some((k, i) => k !== REPORT_KEYS[i])) return null;
  const { page, state, position, muted, visible, fullscreen, recoveries } = body;
  if (!Number.isFinite(page) || page <= 0) return null;
  if (!STATES.has(state)) return null;
  if (!Number.isFinite(position) || position < 0) return null;
  if (![muted, visible, fullscreen].every(v => typeof v === 'boolean')) return null;
  if (!Number.isInteger(recoveries) || recoveries < 0 || recoveries > 1000000) return null;
  return { page, state, position, muted, visible, fullscreen, recoveries };
}

module.exports = { PAGE_PATH, SECURITY_HEADERS, HTML, CSS, CSP, asset, parseReport };

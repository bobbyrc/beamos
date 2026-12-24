// The real relay service with a synthetic web behind it: real Chromium, but no request leaves this machine.
// Every reply is delayed like a home connection. Prints the service's log lines, `listening` with the port first.
const { chromium } = require('playwright');
const { createService } = require('../service.cjs');
const { parseSource, openSource } = require('../relay-source.cjs');
const { discoverCandidates } = require('../relay-browser.cjs');

const SEGMENT_S = 6, WINDOW = 6; // 6 s segments, 6 listed
const RTT_MS = 120, SEGMENT_WAIT_MS = 1000, SEGMENT_MS = 400; // each segment waits for its server, then its transfer shares one link
const sleep = ms => new Promise(r => setTimeout(r, ms));

const edge = () => Math.floor(Date.now() / 1000 / SEGMENT_S);
const media = (first, count, end = '') => `#EXTM3U\n#EXT-X-TARGETDURATION:${SEGMENT_S}\n#EXT-X-MEDIA-SEQUENCE:${first}\n`
  + Array.from({ length: count }, (_, i) => `#EXTINF:${SEGMENT_S}.0,\nseg${first + i}.ts\n`).join('') + end;
const live = () => media(edge() - WINDOW, WINDOW);
const PLAYLISTS = {
  '/live/index.m3u8': live, '/side/index.m3u8': live, '/hi/index.m3u8': live, '/lo/index.m3u8': live,
  '/ad/index.m3u8': () => media(0, 4, '#EXT-X-ENDLIST\n'),
  '/master.m3u8': () => '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlo/index.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=5000000\nhi/index.m3u8\n',
};
// A player that starts 800 ms after its page and loads the playlists in order, as hls.js does.
const player = (width, ...lists) => `<video style="display:block;width:${width}px;height:${width / 2}px"></video><script>setTimeout(async () => {
  for (const u of ${JSON.stringify(lists)}) await (await fetch(u)).text(); }, 800)</script>`;
const PAGES = {
  '/one': player(900, '/live/index.m3u8'),
  '/master': player(900, '/master.m3u8', '/lo/index.m3u8'),
  '/several': player(900, '/live/index.m3u8') + `<iframe src="/side" width="320" height="200"></iframe><iframe src="/advert" width="320" height="200"></iframe>`,
  '/side': player(300, '/side/index.m3u8'),
  '/advert': player(300, '/ad/index.m3u8'),
};

let linkFree = 0;
async function serve(url) {
  const { host, pathname } = new URL(url);
  await sleep(RTT_MS);
  if (PLAYLISTS[pathname]) return { type: 'application/vnd.apple.mpegurl', body: Buffer.from(PLAYLISTS[pathname]()) };
  if (PAGES[pathname]) { await sleep(300); return { type: 'text/html', body: Buffer.from(`<!doctype html><body>${PAGES[pathname]}`) }; }
  if (!pathname.endsWith('.ts')) return null;
  await sleep(SEGMENT_WAIT_MS);
  linkFree = Math.max(linkFree, Date.now()) + SEGMENT_MS;
  await sleep(linkFree - Date.now());
  const body = Buffer.alloc(188 * 4, host + pathname);
  for (let i = 0; i < body.length; i += 188) body[i] = 0x47;
  return { type: 'video/mp2t', body };
}

async function fetch(url) {
  const r = await serve(url);
  if (!r) throw Object.assign(new Error('http_status'), { code: 'http_status' });
  return { url, status: 200, contentType: r.type, body: r.body };
}

// The guard still judges every request; only what it lets through is answered here instead of by the network.
const offline = {
  async launch(opts) {
    const browser = await chromium.launch(opts), newContext = browser.newContext.bind(browser);
    browser.newContext = async o => {
      const context = await newContext(o), route = context.route.bind(context);
      context.route = (pattern, handler) => route(pattern, r => handler({
        request: () => r.request(), abort: reason => r.abort(reason),
        continue: async () => { const x = await serve(r.request().url()); return x ? r.fulfill({ contentType: x.type, body: x.body }) : r.abort(); },
      }));
      return context;
    };
    return browser;
  },
};

const service = createService({
  host: '127.0.0.1', port: 0, token: process.env.BENCH_TOKEN, baseUrl: 'http://127.0.0.1:1', publicHttps: true, parseSource,
  openSource: arg => openSource({ ...arg, fetch, chromium: offline, discover: o => discoverCandidates({ ...o, resolve: async () => true }) }),
});
service.listen().then(() => console.log(JSON.stringify({ event: 'listening', port: service.server.address().port })));
process.once('SIGTERM', () => service.close().then(() => process.exit(0)));

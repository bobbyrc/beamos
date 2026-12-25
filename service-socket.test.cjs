const test = require('node:test');
const crypto = require('node:crypto');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const net = require('node:net');
const http = require('node:http');
const { spawn } = require('node:child_process');
const { createService, readConfig } = require('./service.cjs');

const TOKEN = 's'.repeat(40);
const WINDOWS = process.platform === 'win32';
const AUTH = { authorization: `Bearer ${TOKEN}` };
const ts = seed => { const b = Buffer.alloc(376, seed); b[0] = 0x47; b[188] = 0x47; return b; };

function privateDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-sock-'));
  fs.chmodSync(dir, 0o700);
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

const socketName = t => (WINDOWS ? `\\\\.\\pipe\\beamos-test-${crypto.randomUUID()}` : path.join(privateDir(t), 'api.sock'));

function setup(t, socketPath, options = {}) {
  const opened = [];
  const service = createService({
    host: '127.0.0.1', port: 0, baseUrl: 'http://192.168.1.20:18763', token: TOKEN, socketPath, tickMs: 0, log: () => {},
    parseSource: url => ({ kind: 'public', url }),
    openSource: async args => { const h = { ...args, closed: false, close() { this.closed = true; } }; opened.push(h); return h; },
    ...options,
  });
  t.after(() => service.close());
  return { service, opened };
}

function request({ socketPath, port }, method, urlPath, { headers = {}, body } = {}) {
  return new Promise((resolve, reject) => {
    // A fresh connection per request: the global keep-alive agent can reuse a socket the server closed across a restart (EPIPE).
    const req = http.request({ agent: false, socketPath, port, host: socketPath ? undefined : '127.0.0.1', method, path: urlPath, headers: { ...headers, ...(body ? { 'content-type': 'application/json' } : {}) } }, res => {
      const chunks = [];
      res.on('data', c => chunks.push(c));
      res.on('end', () => {
        const text = Buffer.concat(chunks).toString();
        let json = null;
        try { json = JSON.parse(text); } catch {}
        resolve({ status: res.statusCode, json, text });
      });
    });
    req.on('error', reject);
    req.end(body ? JSON.stringify(body) : undefined);
  });
}

test('config accepts only an absolute, short socket path', { skip: WINDOWS }, () => {
  const base = { BEAMOS_HOST: '127.0.0.1', BEAMOS_BASE_URL: 'http://192.168.1.20:18763', BEAMOS_TOKEN: TOKEN };
  assert.equal(readConfig(base).socketPath, undefined);
  assert.equal(readConfig({ ...base, BEAMOS_API_SOCKET: '/run/beamos/api.sock' }).socketPath, '/run/beamos/api.sock');
  assert.throws(() => readConfig({ ...base, BEAMOS_API_SOCKET: 'run/api.sock' }));
  assert.throws(() => readConfig({ ...base, BEAMOS_API_SOCKET: '' }));
  assert.throws(() => readConfig({ ...base, BEAMOS_API_SOCKET: `/${'a'.repeat(120)}` }));
});

test('on Windows config accepts only the name of a pipe', { skip: !WINDOWS }, () => {
  const base = { BEAMOS_HOST: '127.0.0.1', BEAMOS_BASE_URL: 'http://192.168.1.20:18763', BEAMOS_TOKEN: TOKEN };
  const name = '\\\\.\\pipe\\beamos-1a';
  assert.equal(readConfig({ ...base, BEAMOS_API_SOCKET: name }).socketPath, name);
  for (const bad of ['C:\\api.sock', '\\\\server\\pipe\\x', '\\\\.\\pipe\\', '\\\\.\\pipe\\a\\b', '']) assert.throws(() => readConfig({ ...base, BEAMOS_API_SOCKET: bad }), bad);
});

test('socket requires auth, shares state with TCP, and never serves media', async t => {
  const socketPath = socketName(t);
  const { service, opened } = setup(t, socketPath);
  await service.listen();
  const sock = { socketPath };
  const tcp = { port: service.server.address().port };
  if (!WINDOWS) assert.equal(fs.statSync(socketPath).mode & 0o777, 0o600);

  assert.equal((await request(sock, 'GET', '/streams/current')).status, 401);
  assert.equal((await request(sock, 'GET', '/streams/current', { headers: { authorization: 'Bearer wrong' } })).status, 401);
  assert.equal((await request(sock, 'POST', '/streams', { body: { url: 'https://ok.example/' } })).status, 401);
  assert.deepEqual((await request(sock, 'GET', '/streams/current', { headers: AUTH })).json, { state: 'idle', error: null });

  const started = await request(sock, 'POST', '/streams', { headers: AUTH, body: { url: 'https://ok.example/' } });
  assert.equal(started.status, 202);
  const viaTcp = await request(tcp, 'GET', '/streams/current', { headers: AUTH });
  assert.equal(viaTcp.json.state, 'starting');
  assert.equal(viaTcp.json.streamId, started.json.streamId);
  assert.equal((await request(tcp, 'POST', '/streams', { headers: AUTH, body: { url: 'https://ok.example/' } })).status, 409);

  for (let i = 1; i <= 3; i++) opened[0].onSegment({ bytes: ts(i), duration: 4 });
  const ready = await request(sock, 'GET', '/streams/current', { headers: AUTH });
  assert.equal(ready.json.state, 'ready');
  assert.match(ready.json.playlistUrl, /^http:\/\/192\.168\.1\.20:18763\/[0-9a-f]{64}\/live\.m3u8$/);
  const media = new URL(ready.json.playlistUrl).pathname;
  assert.equal((await request(tcp, 'GET', media)).status, 200);
  assert.equal((await request(sock, 'GET', media)).status, 404);
  assert.equal((await request(sock, 'GET', media, { headers: AUTH })).status, 404);
  assert.equal((await request(sock, 'GET', media.replace('live.m3u8', '1.ts'), { headers: AUTH })).status, 404);
  const page = media.replace('live.m3u8', 'player');
  assert.equal((await request(tcp, 'GET', page)).status, 200);
  assert.equal((await request(sock, 'GET', page)).status, 404);
  assert.equal((await request(sock, 'GET', media.replace('live.m3u8', 'player.js'))).status, 404);
  assert.equal((await request(sock, 'GET', media.replace('live.m3u8', 'hls.js'))).status, 404);
  assert.equal((await request(sock, 'POST', media.replace('live.m3u8', 'player/status'), { body: { page: 1, state: 'playing', position: 0, muted: false, visible: true, fullscreen: false, recoveries: 0 } })).status, 404);
  assert.equal((await request(tcp, 'GET', '/streams/current', { headers: AUTH })).json.player, undefined);

  assert.equal((await request(sock, 'DELETE', '/streams/current?streamId=wrong', { headers: AUTH })).status, 409);
  assert.equal((await request(sock, 'DELETE', `/streams/current?streamId=${started.json.streamId}`, { headers: AUTH })).json.state, 'idle');
  assert.equal((await request(tcp, 'GET', media)).status, 404);
});

test('with videoOnly the TCP port serves the video and nothing else', async t => {
  const env = { BEAMOS_HOST: '127.0.0.1', BEAMOS_BASE_URL: 'http://192.168.1.20:18763', BEAMOS_TOKEN: TOKEN, BEAMOS_TCP_VIDEO_ONLY: '1' };
  assert.throws(() => readConfig(env), /needs BEAMOS_API_SOCKET/);
  assert.equal(readConfig({ ...env, BEAMOS_API_SOCKET: socketName(t) }).videoOnly, true);
  assert.equal('videoOnly' in readConfig({ ...env, BEAMOS_TCP_VIDEO_ONLY: 'true' }), false);

  const socketPath = socketName(t);
  const plugin = { name: 'demo', instance: { routes: [{ method: 'GET', path: '/demo', handler: () => ({ json: {} }) }] } };
  const { service, opened } = setup(t, socketPath, { videoOnly: true, plugins: [plugin] });
  await service.listen();
  const tcp = { port: service.server.address().port };
  await request({ socketPath }, 'POST', '/streams', { headers: AUTH, body: { url: 'https://ok.example/' } });
  const own = await request({ socketPath }, 'POST', '/streams/device', { headers: AUTH, body: { url: 'https://ok.example/' } });
  for (const { onSegment } of opened) for (let i = 1; i <= 3; i++) onSegment({ bytes: ts(i), duration: 4 });

  const media = new URL((await request({ socketPath }, 'GET', '/streams/current', { headers: AUTH })).json.playlistUrl).pathname;
  for (const name of ['live.m3u8', '1.ts', 'player', 'player.js', 'hls.js']) assert.equal((await request(tcp, 'GET', media.replace('live.m3u8', name))).status, 200, name);
  const report = { page: 1, state: 'playing', position: 0, muted: false, visible: true, fullscreen: false, recoveries: 0 };
  assert.ok((await request(tcp, 'POST', media.replace('live.m3u8', 'player/status'), { body: report })).status < 300);

  const device = `/streams/device/${own.json.streamId}/live.m3u8`;
  const paths = ['/', '/clients', '/buffer', '/plugins', '/plugins/reload', '/streams', '/streams/current', '/streams/device', device, '/demo'];
  for (const path of paths) for (const method of ['GET', 'POST', 'PUT', 'DELETE']) for (const headers of [{}, AUTH]) {
    assert.equal((await request(tcp, method, path, { headers })).status, 404, `${method} ${path}`);
  }
  for (const path of ['/streams/current', '/streams/device', device, '/demo']) assert.equal((await request({ socketPath }, 'GET', path, { headers: AUTH })).status, 200, path);
});

test('concurrent starts across socket and TCP give exactly one stream', async t => {
  const socketPath = socketName(t);
  const { service, opened } = setup(t, socketPath);
  await service.listen();
  const tcp = { port: service.server.address().port };
  const results = await Promise.all([
    request({ socketPath }, 'POST', '/streams', { headers: AUTH, body: { url: 'https://ok.example/a' } }),
    request(tcp, 'POST', '/streams', { headers: AUTH, body: { url: 'https://ok.example/b' } }),
    request({ socketPath }, 'POST', '/streams', { headers: AUTH, body: { url: 'https://ok.example/c' } }),
  ]);
  assert.deepEqual(results.map(r => r.status).sort(), [202, 409, 409]);
  assert.equal(opened.length, 1);
});

test('shutdown removes the socket and a restart reuses the path', async t => {
  const socketPath = socketName(t);
  const first = setup(t, socketPath);
  await first.service.listen();
  await request({ socketPath }, 'POST', '/streams', { headers: AUTH, body: { url: 'https://ok.example/' } });
  await first.service.close();
  assert.equal(first.opened[0].closed, true);
  assert.equal(fs.existsSync(socketPath), false);
  const second = setup(t, socketPath);
  await second.service.listen();
  assert.deepEqual((await request({ socketPath }, 'GET', '/streams/current', { headers: AUTH })).json, { state: 'idle', error: null });
});

test('a stale socket left by a killed process is replaced', { skip: WINDOWS }, async t => {
  const socketPath = socketName(t);
  const child = spawn(process.execPath, ['-e', `require('net').createServer().listen(${JSON.stringify(socketPath)}, () => console.log('up'))`]);
  await new Promise(resolve => child.stdout.once('data', resolve));
  child.kill('SIGKILL');
  await new Promise(resolve => child.once('exit', resolve));
  assert.equal(fs.lstatSync(socketPath).isSocket(), true);
  const { service } = setup(t, socketPath);
  await service.listen();
  assert.equal((await request({ socketPath }, 'GET', '/streams/current', { headers: AUTH })).status, 200);
});

test('a live listener on the path is not hijacked and startup fails closed', async t => {
  const socketPath = socketName(t);
  const other = net.createServer(c => { c.on('error', () => {}); c.end('other'); });
  await new Promise(resolve => other.listen(socketPath, resolve));
  t.after(() => new Promise(resolve => other.close(resolve)));
  const { service } = setup(t, socketPath);
  await assert.rejects(service.listen(), { code: WINDOWS ? 'EADDRINUSE' : 'socket_unsafe' });
  assert.equal(service.server.listening, false);
  const reply = await new Promise(resolve => net.connect(socketPath).on('data', d => resolve(String(d))));
  assert.equal(reply, 'other');
});

test('a regular file at the path is left untouched and startup fails closed', { skip: WINDOWS }, async t => {
  const socketPath = socketName(t);
  fs.writeFileSync(socketPath, 'keep me');
  const { service } = setup(t, socketPath);
  await assert.rejects(service.listen(), { code: 'socket_unsafe' });
  assert.equal(fs.readFileSync(socketPath, 'utf8'), 'keep me');
  assert.equal(service.server.listening, false);
});

test('a non-private or missing directory fails closed', { skip: WINDOWS }, async t => {
  const dir = privateDir(t);
  fs.chmodSync(dir, 0o755);
  const open = setup(t, path.join(dir, 'api.sock'));
  await assert.rejects(open.service.listen(), { code: 'socket_unsafe' });
  assert.equal(open.service.server.listening, false);
  const missing = setup(t, path.join(dir, 'nope', 'api.sock'));
  await assert.rejects(missing.service.listen(), { code: 'ENOENT' });
  assert.equal(missing.service.server.listening, false);
});

test('without a socket path only TCP listens', async t => {
  const { service } = setup(t, undefined);
  await service.listen();
  assert.equal(service.socketServer, null);
  assert.equal((await request({ port: service.server.address().port }, 'GET', '/streams/current', { headers: AUTH })).status, 200);
});

test('GET /clients works over the socket and defaults to null', async t => {
  const socketPath = socketName(t);
  const { service } = setup(t, socketPath);
  await service.listen();
  assert.deepEqual((await request({ socketPath }, 'GET', '/clients', { headers: AUTH })).json, { clients: null });
});

test('the socket serves the stream for a browser, and only with the token', async t => {
  const socketPath = socketName(t);
  const { service, opened } = setup(t, socketPath);
  await service.listen();
  const { json } = await request({ socketPath }, 'POST', '/streams/device', { headers: AUTH, body: { url: 'https://ok.example/' } });
  for (let i = 1; i <= 3; i++) opened[0].onSegment({ bytes: ts(i), duration: 4 });
  const media = `/streams/device/${json.streamId}/`;
  assert.match((await request({ socketPath }, 'GET', `${media}live.m3u8`, { headers: AUTH })).text, /\n1\.ts\n/);
  assert.equal((await request({ socketPath }, 'GET', `${media}1.ts`, { headers: AUTH })).status, 200);
  assert.equal((await request({ socketPath }, 'GET', `${media}1.ts`)).status, 401);
});

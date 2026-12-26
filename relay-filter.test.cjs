const { test } = require('node:test');
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const dgram = require('node:dgram');
const dns = require('node:dns');
const fs = require('node:fs');
const http = require('node:http');
const https = require('node:https');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const { createFilter, filterPort, onOwnNetwork } = require('./relay-filter.cjs');
const { launchGuarded } = require('./relay-browser.cjs');

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

async function listen(t, server) {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { server.closeAllConnections?.(); server.close(); });
  return server.address().port;
}

// Asks the filter for a tunnel, as the browser does.
function tunnel(port, target) {
  return new Promise((resolve, reject) => {
    http.request({ port, host: '127.0.0.1', method: 'CONNECT', path: target, agent: false })
      .on('connect', (res, socket, head) => {
        if (head.length) socket.unshift(head); // the reply may arrive together with the filter's answer
        resolve({ status: res.statusCode, socket });
      }).on('error', reject).end();
  });
}

const lookup = dns.lookup;
const answers = (t, fn) => t.mock.method(dns, 'lookup', (host, opts, cb) => {
  if (net.isIP(host)) return lookup(host, opts, cb); // listen() looks up too
  setImmediate(cb, null, fn(host).map(address => ({ address, family: net.isIPv6(address) ? 6 : 4 })));
});

// Runs the real lookup that connect() is given, and reports the addresses it would use instead of leaving this machine.
function fakeConnect(tried, port) {
  return ({ host, lookup, port: wanted }) => {
    const socket = new net.Socket();
    lookup(host, { all: true }, (err, found) => {
      if (err) return socket.destroy(err);
      tried.push(...found.map(a => `${a.address}:${wanted}`));
      socket.connect(port, '127.0.0.1');
    });
    return socket;
  };
}

test('addresses, names and ports that are not public are refused without a connection', async t => {
  let connects = 0;
  const port = await listen(t, createFilter({ connect: () => { connects++; return new net.Socket(); } }));
  for (const target of [
    '10.0.0.1:443', '172.16.0.1:443', '192.168.1.1:443', '100.64.0.1:443', '127.0.0.1:443', '0.0.0.0:443', '169.254.169.254:443', '169.254.1.1:443',
    '2130706433:443', '0x7f.1:443', '127.1:443', '0177.0.0.1:443',
    '[::1]:443', '[::]:443', '[fe80::1]:443', '[fd00::1]:443', '[ff02::1]:443', '[::ffff:10.0.0.1]:443', '[::ffff:7f00:1]:443', '[64:ff9b::a00:1]:443', '[2002:a00:1::]:443',
    'localhost:443', 'nas.local:443', 'router.lan:443', 'router:443', 'a.localhost:443',
    'example.com:80', 'example.com:22', '8.8.8.8:8443', 'user@example.com:443', 'example.com:443:443', 'example.com:99999', '%zz:443',
  ]) assert.equal((await tunnel(port, target)).status, 403, target);
  assert.equal(connects, 0);
});

test('a name is refused if any of its addresses is private, for IPv4 and IPv6', async t => {
  let found;
  answers(t, () => found);
  const tried = [];
  const port = await listen(t, createFilter({ connect: fakeConnect(tried, 1) }));
  for (found of [['192.168.1.1'], ['127.0.0.1'], ['169.254.169.254'], ['::1'], ['fe80::1'], ['fd12::1'], ['::ffff:192.168.1.1'], ['8.8.8.8', '10.0.0.1'], ['8.8.8.8', 'fe80::1'], []]) {
    assert.equal((await tunnel(port, 'site.example:443')).status, 403, found.join());
  }
  assert.deepEqual(tried, []);
});

test('it connects to the one answer it checked, so an answer that changes later has no effect', async t => {
  const echo = await listen(t, net.createServer(s => s.on('error', () => {}).pipe(s)));
  let lookups = 0;
  answers(t, () => (++lookups === 1 ? ['8.8.8.8'] : ['192.168.1.1']));
  const tried = [];
  const port = await listen(t, createFilter({ connect: fakeConnect(tried, echo) }));
  const first = await tunnel(port, 'rebind.example:443');
  assert.equal(first.status, 200);
  assert.deepEqual([tried, lookups], [['8.8.8.8:443'], 1]);
  first.socket.write('hello');
  assert.equal(String(await new Promise(resolve => first.socket.once('data', resolve))), 'hello');
  first.socket.destroy();
  assert.equal((await tunnel(port, 'rebind.example:443')).status, 403);
  assert.deepEqual(tried, ['8.8.8.8:443']);
});

test('the real connect uses the checked lookup', async t => {
  answers(t, () => ['127.0.0.1']);
  const port = await listen(t, createFilter());
  assert.equal((await tunnel(port, 'rebind.example:443')).status, 403);
  // Allowed by the check here, so it does try 127.0.0.1:443, which nothing serves or which is not ours to judge.
  const seen = [];
  const open = await listen(t, createFilter({ allowAddress: ip => { seen.push(ip); return true; } }));
  (await tunnel(open, 'rebind.example:443')).socket.destroy();
  assert.deepEqual(seen, ['127.0.0.1']);
});

test('public addresses in a subnet of this computer are refused', async t => {
  t.mock.method(os, 'networkInterfaces', () => ({ lo0: [{ address: '::1', family: 'IPv6', cidr: '::1/128', internal: true }, { address: '9.9.9.9', family: 'IPv4', cidr: '9.9.9.9/32', internal: true }], en0: [
    { address: '2a00:1450:1:2::5', family: 'IPv6', cidr: '2a00:1450:1:2::5/64' }, { address: '8.8.4.4', family: 'IPv4', cidr: '8.8.4.4/24' }, { address: 'x', family: 'IPv4', cidr: null },
    { address: '2a00:1450:1:9::5', family: 'IPv6', cidr: '2a00:1450:1:9::5/128' },
  ] }));
  for (const [ip, own] of [['2a00:1450:1:2::99', true], ['2a00:1450:1:3::99', false], ['2a00:1450:1:9::99', true], ['8.8.4.1', true], ['8.8.8.8', false], ['9.9.9.9', true], ['::ffff:8.8.4.1', true]]) assert.equal(onOwnNetwork(ip), own, ip);
  answers(t, () => ['2a00:1450:1:2::99']);
  const tried = [];
  const port = await listen(t, createFilter({ connect: fakeConnect(tried, 1) }));
  for (const target of ['[2a00:1450:1:2::99]:443', '8.8.4.1:443', 'printer.example:443']) assert.equal((await tunnel(port, target)).status, 403, target);
  assert.deepEqual(tried, []);
});

test('an address is refused when the system cannot list its interfaces', async t => {
  t.mock.method(os, 'networkInterfaces', () => { throw new Error('not permitted'); });
  const port = await listen(t, createFilter());
  assert.equal((await tunnel(port, '8.8.8.8:443')).status, 403);
});

for (const talks of [false, true]) test(`a slow reader${talks ? ' that still sends' : ''} gets every byte of a reply that ends with the connection`, async t => {
  const size = i => (300 + 16 * i) * 1024;
  let n = 0;
  const origin = await listen(t, net.createServer(s => s.on('error', () => {}).resume().end(Buffer.alloc(size(n++)))));
  const port = await listen(t, createFilter({ allowAddress: () => true, connect: () => net.connect(origin, '127.0.0.1') }));
  const got = await Promise.all(Array.from({ length: 60 }, async () => {
    const { socket } = await tunnel(port, 'site.example:443');
    socket.pause();
    if (talks) socket.write('x'.repeat(40));
    await sleep(500);
    let bytes = 0;
    for await (const chunk of socket) bytes += chunk.length;
    return bytes;
  }));
  assert.deepEqual(got.sort((a, b) => a - b), Array.from({ length: 60 }, (_, i) => size(i)));
});

test('a browser that never closes its side is closed after the timeout', async t => {
  const origin = await listen(t, net.createServer(s => s.on('error', () => {}).end('bye')));
  const server = createFilter({ allowAddress: () => true, timeoutMs: 100, connect: () => net.connect(origin, '127.0.0.1') });
  const port = await listen(t, server);
  const left = () => new Promise(resolve => server.getConnections((err, n) => resolve(n)));
  const socket = net.connect({ port, host: '127.0.0.1', allowHalfOpen: true }).on('error', () => {}).resume();
  socket.write('CONNECT site.example:443 HTTP/1.1\r\nHost: site.example:443\r\n\r\n');
  await new Promise(resolve => socket.once('end', resolve));
  assert.equal(await left(), 1);
  await sleep(400);
  assert.equal(await left(), 0);
  socket.destroy();
});

test('plain HTTP is refused, and a server that fails or never answers ends as refused', async t => {
  const plain = await listen(t, createFilter());
  const res = await new Promise((resolve, reject) => http.get({ port: plain, host: '127.0.0.1', path: 'http://192.168.1.1/', agent: false }, resolve).on('error', reject));
  assert.equal(res.resume().statusCode, 403);
  const silent = await listen(t, createFilter({ timeoutMs: 50, connect: () => new net.Socket() }));
  assert.equal((await tunnel(silent, 'site.example:443')).status, 403);
  const failing = await listen(t, createFilter({ connect: () => { const s = new net.Socket(); setImmediate(() => s.destroy(new Error('refused'))); return s; } }));
  assert.equal((await tunnel(failing, 'site.example:443')).status, 403);
});

test('there is one filter in the process, on loopback', async () => {
  assert.equal(await filterPort(), await filterPort());
});

function hasBrowser() {
  try { return fs.existsSync(require('playwright').chromium.executablePath()); } catch { return false; }
}

// Everything is on loopback; the names below exist only here. Without the filter each attempt reaches the private server, which shows that the attempts are real.
test('real chromium: what gets past the request guard does not get past the filter', { skip: !hasBrowser() }, async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-filter-'));
  t.after(() => fs.rmSync(dir, { recursive: true }));
  execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=site.example', '-keyout', `${dir}/k`, '-out', `${dir}/c`], { stdio: 'ignore' });
  const tls = { key: fs.readFileSync(`${dir}/k`), cert: fs.readFileSync(`${dir}/c`) };
  let hits = 0;
  const hit = () => { hits++; };
  const cors = { 'access-control-allow-origin': '*' };
  const secret = await listen(t, https.createServer(tls, (req, res) => res.writeHead(200, cors).end('private')).on('connection', hit));
  const plain = await listen(t, http.createServer((req, res) => res.writeHead(200, cors).end('private')).on('connection', hit));
  const udp = dgram.createSocket('udp4').on('message', hit);
  await new Promise(resolve => udp.bind(0, '127.0.0.1', resolve));
  t.after(() => udp.close());
  const site = await listen(t, https.createServer(tls, (req, res) => {
    const to = new URL(req.url, 'https://site.example').searchParams.get('to');
    if (to) return res.writeHead(302, { ...cors, location: to }).end();
    res.writeHead(200, { 'content-type': 'text/html' }).end('<!doctype html>public');
  }));

  const hop = to => `/?to=${encodeURIComponent(to)}`;
  const inPage = (fn, arg) => page => page.evaluate(fn, arg);
  const read = url => inPage(u => fetch(u).then(r => r.text(), String), url);
  const attempts = {
    'redirect to https': read(hop(`https://127.0.0.1:${secret}/`)),
    'redirect to localhost': read(hop(`https://localhost:${secret}/`)),
    'page redirected to http': page => page.goto(`https://site.example${hop(`http://127.0.0.1:${plain}/`)}`).catch(() => {}),
    'frame redirected to http': inPage(u => { document.body.append(Object.assign(document.createElement('iframe'), { src: u })); }, hop(`https://127.0.0.1:${secret}/`)),
    'name that turns private after the check': page => page.goto('https://rebind.example/').catch(() => {}),
    'WebRTC over TCP': inPage(async port => {
      const pc = new RTCPeerConnection({ iceServers: [{ urls: `turn:127.0.0.1:${port}?transport=tcp`, username: 'a', credential: 'b' }] });
      pc.createDataChannel('x');
      await pc.setLocalDescription(await pc.createOffer());
    }, plain),
    'WebRTC over UDP': inPage(async port => {
      const pc = new RTCPeerConnection({ iceServers: [{ urls: `stun:127.0.0.1:${port}` }] });
      pc.createDataChannel('x');
      await pc.setLocalDescription(await pc.createOffer());
    }, udp.address().port),
    'WebTransport': inPage(port => { new WebTransport(`https://127.0.0.1:${port}/`).ready.catch(() => {}); }, udp.address().port),
  };

  const { chromium } = require('playwright');
  const asked = [];
  const tried = [];
  answers(t, () => ['127.0.0.1']);
  const real = fakeConnect(tried, secret);
  const server = createFilter({ connect: opts => (opts.host === 'site.example' ? net.connect(site, '127.0.0.1') : real(opts)) });
  server.on('connect', req => asked.push(req.url)).on('request', req => asked.push(req.url));
  const proxy = await listen(t, server);

  async function run(filter) {
    const extra = filter ? [] : [`--host-resolver-rules=MAP site.example 127.0.0.1:${site},MAP rebind.example 127.0.0.1:${secret}`];
    const more = o => ({ ...o, args: [...o.args, '--ignore-certificate-errors', ...extra] });
    const g = await launchGuarded({ chromium: { executablePath: () => chromium.executablePath(), launch: o => chromium.launch(more(o)), launchPersistentContext: (dir, o) => chromium.launchPersistentContext(dir, more(o)) }, resolve: async () => true, filter });
    const reached = {};
    try {
      for (const [name, attempt] of Object.entries(attempts)) {
        await g.page.goto('https://site.example/');
        assert.equal(await g.page.textContent('body'), 'public');
        hits = 0;
        await attempt(g.page);
        for (let i = 0; i < 10 && !hits; i++) await sleep(100);
        reached[name] = hits > 0;
      }
    } finally { await g.close(); }
    return reached;
  }
  const [open, filtered] = [await run(undefined), await run(async () => proxy)];
  // Chromium's own WebRTC setting already stops UDP. The other attempts show what only the filter, or the container's firewall, stops.
  assert.deepEqual(open, { ...Object.fromEntries(Object.keys(attempts).map(name => [name, true])), 'WebRTC over UDP': false });
  assert.deepEqual(filtered, Object.fromEntries(Object.keys(attempts).map(name => [name, false])));
  assert.deepEqual(tried, []);
  // The filter was asked and refused; the browser did not fail for another reason.
  for (const target of [`127.0.0.1:${secret}`, `localhost:${secret}`, `http://127.0.0.1:${plain}/`, 'rebind.example:443', `127.0.0.1:${plain}`]) assert.ok(asked.includes(target), target);
});

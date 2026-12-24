const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const { isPublicAddress, checkUrl, resolvesPublic, createFetcher } = require('./relay-net.cjs');

const localOpts = { protocols: ['http:'], allowAnyPort: true, allowAddress: ip => ip === '127.0.0.1' };
const localFetch = createFetcher(localOpts);

const rejects = promise => promise.then(() => assert.fail('expected rejection'), err => err);

async function start(t, handler) {
  const server = http.createServer(handler);
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { server.closeAllConnections(); server.close(); });
  return `http://127.0.0.1:${server.address().port}`;
}

test('isPublicAddress classifies public and private addresses', () => {
  for (const ip of ['8.8.8.8', '1.1.1.1', '2606:4700:4700::1111', '::ffff:8.8.8.8', '[2606:4700:4700::1111]']) assert.equal(isPublicAddress(ip), true, ip);
  for (const ip of ['10.1.2.3', '172.16.0.1', '172.31.255.255', '192.168.1.20', '127.0.0.1', '169.254.169.254', '100.64.0.1', '0.0.0.0', '224.0.0.1', '255.255.255.255', '::1', '::', 'fe80::1', 'fd00::1', 'ff02::1', '::ffff:10.0.0.1', '::ffff:7f00:1', '64:ff9b::a00:1', '2002:a00:1::', '2001:db8::1', 'not-an-ip']) assert.equal(isPublicAddress(ip), false, ip);
});

test('checkUrl allows public https and rejects bad URLs and addresses', () => {
  assert.equal(checkUrl('https://example.com/a.m3u8'), null);
  for (const url of ['http://example.com/', 'https://u:p@example.com/', 'https://example.com:8443/', 'nonsense', 'ftp://example.com/']) assert.equal(checkUrl(url), 'blocked_url', url);
  for (const url of ['https://127.0.0.1/', 'https://[::1]/', 'https://localhost/', 'https://nas.local/', 'https://router.lan/', 'https://intranet/', 'https://10.0.0.5/']) assert.equal(checkUrl(url), 'blocked_address', url);
});

test('resolvesPublic answers for loopback names and literals', async () => {
  assert.equal(await resolvesPublic('localhost'), false);
  assert.equal(await resolvesPublic('127.0.0.1', { allowAddress: () => true }), true);
});

test('fetches a 200 body with final url and content type', async t => {
  const base = await start(t, (req, res) => { res.writeHead(200, { 'content-type': 'Application/VND.Apple.MPEGURL' }); res.end('#EXTM3U'); });
  const r = await localFetch(`${base}/a.m3u8`, { maxBytes: 1000 });
  assert.equal(r.status, 200);
  assert.equal(r.url, `${base}/a.m3u8`);
  assert.equal(r.contentType, 'application/vnd.apple.mpegurl');
  assert.equal(r.body.toString(), '#EXTM3U');
});

test('follows a relative redirect', async t => {
  const base = await start(t, (req, res) => {
    if (req.url === '/') { res.writeHead(302, { location: '/next' }); return res.end(); }
    res.writeHead(200); res.end('ok');
  });
  const r = await localFetch(`${base}/`, { maxBytes: 1000 });
  assert.ok(r.url.endsWith('/next'));
  assert.equal(r.body.toString(), 'ok');
});

test('rejects redirects to private addresses and disallowed protocols', async t => {
  const base = await start(t, (req, res) => {
    res.writeHead(302, { location: req.url === '/ip' ? 'http://10.0.0.1/x' : 'https://127.0.0.1:1/' });
    res.end();
  });
  assert.equal((await rejects(localFetch(`${base}/ip`, { maxBytes: 1000 }))).code, 'blocked_address');
  assert.equal((await rejects(localFetch(`${base}/proto`, { maxBytes: 1000 }))).code, 'blocked_url');
});

test('rejects redirect loops', async t => {
  const base = await start(t, (req, res) => { res.writeHead(302, { location: '/loop' }); res.end(); });
  assert.equal((await rejects(localFetch(`${base}/loop`, { maxBytes: 1000 }))).code, 'too_many_redirects');
});

test('rejects bodies over maxBytes with and without content-length', async t => {
  const chunked = await start(t, (req, res) => { res.write(Buffer.alloc(1000)); res.end(Buffer.alloc(1000)); });
  const sized = await start(t, (req, res) => { res.writeHead(200, { 'content-length': 2000 }); res.end(Buffer.alloc(2000)); });
  assert.equal((await rejects(localFetch(`${chunked}/`, { maxBytes: 1000 }))).code, 'too_large');
  assert.equal((await rejects(localFetch(`${sized}/`, { maxBytes: 1000 }))).code, 'too_large');
});

test('rejects non-2xx responses with status', async t => {
  const base = await start(t, (req, res) => { res.writeHead(404); res.end('nope'); });
  const err = await rejects(localFetch(`${base}/missing`, { maxBytes: 1000 }));
  assert.equal(err.code, 'http_status');
  assert.equal(err.status, 404);
});

test('times out a server that never responds', async t => {
  const base = await start(t, () => {});
  const fetch = createFetcher({ ...localOpts, timeoutMs: 200 });
  assert.equal((await rejects(fetch(`${base}/`, { maxBytes: 1000 }))).code, 'timeout');
});

test('default fetcher blocks loopback literals and localhost', async () => {
  const fetch = createFetcher();
  assert.equal((await rejects(fetch('https://127.0.0.1/', { maxBytes: 1000 }))).code, 'blocked_address');
  assert.equal((await rejects(fetch('https://localhost/', { maxBytes: 1000 }))).code, 'blocked_address');
});

test('blocks an IP literal that allowAddress rejects, before connecting', async () => {
  const fetch = createFetcher({ ...localOpts, allowAddress: () => false });
  assert.equal((await rejects(fetch('http://127.0.0.1:9/', { maxBytes: 1000 }))).code, 'blocked_address');
});

test('error messages carry only the code, never the URL', async t => {
  const base = await start(t, (req, res) => { res.writeHead(404); res.end(); });
  const err = await rejects(localFetch(`${base}/secret?token=x`, { maxBytes: 10 }));
  assert.equal(err.message, 'http_status');
  assert.ok(!err.message.includes('127.0.0.1'));
});

test('isPublicAddress denies zone IDs, the 2001:: block, 3fff::/20 and the added IPv4 ranges', () => {
  for (const ip of ['2001:1::1', '3fff::1', '2001:4860::1%eth0', '192.31.196.1', '192.175.48.1']) assert.equal(isPublicAddress(ip), false, ip);
  for (const ip of ['2001:4860:4860::8888', '2606:4700:4700::1111']) assert.equal(isPublicAddress(ip), true, ip);
});

// Stubs dns.lookup for the {all:true} calls the guarded lookup makes, then restores it.
async function withLookup(addrs, fn) {
  const dns = require('node:dns');
  const original = dns.lookup;
  dns.lookup = (host, opts, cb) => (opts && opts.all ? process.nextTick(cb, null, addrs) : original(host, opts, cb));
  try { return await fn(); } finally { dns.lookup = original; }
}

test('default fetcher checks DNS names, not just literals', async () => {
  const fetch = createFetcher();
  assert.equal((await rejects(fetch('https://localhost./x', { maxBytes: 1000 }))).code, 'blocked_address');
});

test('a name resolving to any private address is blocked before connecting', async () => {
  const fetch = createFetcher();
  const addrs = [{ address: '93.184.216.34', family: 4 }, { address: '10.0.0.1', family: 4 }];
  const err = await withLookup(addrs, () => rejects(fetch('https://mixed.example/', { maxBytes: 1000 })));
  assert.equal(err.code, 'blocked_address');
});

test('a name rebinding to loopback is blocked and the local server gets no request', async t => {
  let hits = 0;
  const base = await start(t, (req, res) => { hits++; res.end('ok'); });
  const port = new URL(base).port;
  const fetch = createFetcher({ protocols: ['http:'], allowAnyPort: true });
  const addrs = [{ address: '127.0.0.1', family: 4 }];
  const err = await withLookup(addrs, () => rejects(fetch(`http://rebind.example:${port}/`, { maxBytes: 1000 })));
  assert.equal(err.code, 'blocked_address');
  assert.equal(hits, 0);
});

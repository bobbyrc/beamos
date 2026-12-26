// Playwright's Firefox behind the filter, as the desktop app runs it. Everything is on loopback, and the names exist only here.
// Where a guard could be checked by taking it away, the test does that too: it shows that the attempt is real.
const { test, after } = require('node:test');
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
const { createFilter } = require('./relay-filter.cjs');
const { launchGuarded, FIREFOX_PREFS } = require('./relay-browser.cjs');

const WINDOWS = process.platform === 'win32', MAC = process.platform === 'darwin';
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const firefox = (() => { try { return require('playwright').firefox; } catch { return null; } })();
const program = (() => { try { return firefox.executablePath(); } catch { return ''; } })();
const skip = !process.env.CI && !fs.existsSync(program); // CI installs it, and must not pass without it
const folder = program.replace(/([\\/]firefox-\d+)[\\/].*/, '$1');

async function until(check, ms = 5000) {
  for (const end = Date.now() + ms; Date.now() < end; await sleep(50)) if (check()) return true;
  return false;
}

async function listen(t, server, host = '127.0.0.1') {
  await new Promise((resolve, reject) => server.on('error', reject).listen(0, host, resolve));
  t.after(() => { server.closeAllConnections?.(); server.close(); });
  return server.address().port;
}

const openssl = (dir, ...args) => execFileSync('openssl', args, { cwd: dir, stdio: 'ignore' });

// A certificate authority that only the Firefox of a test trusts, and a server certificate that names an OCSP address.
function certificates(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-firefox-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  fs.writeFileSync(path.join(dir, 'ca.cnf'), '[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=Test CA\n[ext]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n');
  fs.writeFileSync(path.join(dir, 'leaf.ext'), 'subjectAltName=DNS:site.example,DNS:rebind.example,DNS:localhost\nauthorityInfoAccess=OCSP;URI:http://ocsp.example/\n');
  openssl(dir, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '30', '-config', 'ca.cnf', '-keyout', 'ca.key', '-out', 'ca.pem');
  openssl(dir, 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=site.example', '-config', 'ca.cnf', '-keyout', 'k', '-out', 'csr');
  openssl(dir, 'x509', '-req', '-in', 'csr', '-CA', 'ca.pem', '-CAkey', 'ca.key', '-CAcreateserial', '-days', '30', '-extfile', 'leaf.ext', '-out', 'c');
  fs.writeFileSync(path.join(dir, 'policies.json'), JSON.stringify({ policies: { Certificates: { Install: [path.join(dir, 'ca.pem')] } } }));
  return { tls: { key: fs.readFileSync(path.join(dir, 'k')), cert: fs.readFileSync(path.join(dir, 'c')) }, env: { PLAYWRIGHT_FIREFOX_POLICIES_JSON: path.join(dir, 'policies.json') } };
}

// A test that fails leaves its Firefox open, and the run would wait for it.
const opened = new Set();
after(() => Promise.all([...opened].map(one => one.close().catch(() => {}))));

// The real Firefox with something more: settings that win over those of the profile, and environment variables.
function firefoxWith({ prefs = {}, env = {}, profile = () => {} } = {}) {
  const more = options => ({ ...options, env: { ...options.env, ...env }, firefoxUserPrefs: { ...options.firefoxUserPrefs, ...prefs } });
  const kept = async starting => { const started = await starting; opened.add(started); return started; };
  return { executablePath: () => program, launch: options => kept(firefox.launch(more(options))), launchPersistentContext: (dir, options) => { profile(dir); return kept(firefox.launchPersistentContext(dir, more(options))); } };
}

// A filter that keeps what it was asked, serves site.example from this computer, and connects nowhere else.
async function testFilter(t, site) {
  const asked = [], tried = [];
  const lookup = dns.lookup;
  t.mock.method(dns, 'lookup', (host, opts, cb) => (net.isIP(host) ? lookup(host, opts, cb) : setImmediate(cb, null, [{ address: '127.0.0.1', family: 4 }])));
  const server = createFilter({ connect: ({ host, lookup: checked }) => {
    if (host === 'site.example') return net.connect(site, '127.0.0.1');
    const socket = new net.Socket();
    checked(host, { all: true }, (error, found) => { if (!error) tried.push(host, found); socket.destroy(error ?? new Error('not in a test')); });
    return socket;
  } });
  server.on('connect', req => asked.push(req.url)).on('request', req => asked.push(req.url));
  const port = await listen(t, server);
  return { port, asked, tried, server };
}

// The processes of this test's Firefox, as [pid, name of the program].
function family() {
  const rows = WINDOWS
    ? [JSON.parse(execFileSync('powershell', ['-NoProfile', '-Command', 'ConvertTo-Json -Compress @(Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId, ExecutablePath)'], { encoding: 'utf8', maxBuffer: 1 << 24 }))].flat().map(p => [p.ProcessId, p.ParentProcessId, p.ExecutablePath ?? ''])
    : execFileSync('ps', ['-axo', 'pid=,ppid=,args='], { encoding: 'utf8', maxBuffer: 1 << 24 }).split('\n').map(line => /^\s*(\d+)\s+(\d+)\s+(.*)/.exec(line)).filter(Boolean).map(m => [Number(m[1]), Number(m[2]), m[3]]);
  const found = [];
  const below = pid => {
    for (const [own, , command] of rows.filter(row => row[1] === pid && row[0] !== pid)) {
      if (command.startsWith(folder)) found.push([own, path.basename(WINDOWS ? command : command.split(' -')[0])]);
      below(own);
    }
  };
  below(process.pid);
  return found;
}

// Every internet socket of these processes, as [protocol, own address, other address].
function sockets(pids) {
  const run = (file, args) => { try { return execFileSync(file, args, { encoding: 'utf8', maxBuffer: 1 << 24, stdio: ['ignore', 'pipe', 'ignore'] }); } catch (error) { return error.stdout ?? ''; } };
  if (WINDOWS) return run('netstat', ['-ano']).split('\n').map(line => line.trim().split(/\s+/)).filter(f => /^(TCP|UDP)$/.test(f[0]) && pids.includes(Number(f.at(-1)))).map(f => [f[0], f[1], f[2]]);
  if (MAC) {
    let protocol = '';
    return run('lsof', ['-nP', '-a', '-i', '-p', pids.join(), '-FPn']).split('\n').flatMap(line => { if (line[0] === 'P') protocol = line.slice(1); return line[0] === 'n' ? [[protocol, ...line.slice(1).split('->')]] : []; });
  }
  return run('ss', ['-Htunap']).split('\n').filter(line => pids.some(pid => line.includes(`pid=${pid},`))).map(line => line.trim().split(/\s+/)).map(f => [f[0], f[4], f[5]]);
}

// Looks until it is stopped. On Windows Firefox talks to itself over loopback, so a socket whose other end is also Firefox's is fine.
function watch(t, port) {
  const programs = new Set(), strange = new Set();
  let over = false, looks = 0, used = false;
  t.after(() => { over = true; });
  const done = (async () => {
    for (let own = []; !over; await sleep(WINDOWS ? 500 : 100)) {
      own = family();
      if (!own.length) continue;
      looks++;
      for (const [, name] of own) programs.add(name);
      const open = sockets(own.map(([pid]) => pid));
      used ||= open.some(([, , other]) => other === `127.0.0.1:${port}`);
      const ends = new Set(open.map(([, end]) => end));
      for (const [protocol, end, other] of open) if (other !== `127.0.0.1:${port}` && !(other && ends.has(other))) strange.add(`${protocol} ${end} ${other ?? ''}`);
    }
  })();
  return async () => { over = true; await done; return { programs: [...programs], strange: [...strange], looks, used }; };
}
// A real crash, not a kill. Windows has no signal for that; there a new thread in Firefox starts at address 0.
function crash(pid) {
  if (!WINDOWS) return process.kill(pid, 'SIGSEGV');
  const calls = `[DllImport("kernel32.dll")] public static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
    [DllImport("kernel32.dll")] public static extern IntPtr CreateRemoteThread(IntPtr process, IntPtr security, IntPtr stack, IntPtr start, IntPtr parameter, uint flags, IntPtr id);`;
  execFileSync('powershell', ['-NoProfile', '-Command', `$ErrorActionPreference = 'Stop'; $k = Add-Type -PassThru -Name K -Namespace T -MemberDefinition $env:CALLS; $z = [IntPtr]::Zero;
    if ($k::CreateRemoteThread($k::OpenProcess(0x1F0FFF, $false, ${pid}), $z, $z, $z, $z, 0, $z) -eq $z) { throw 'no thread' }`], { env: { ...process.env, CALLS: calls } });
}
const HELPERS = /crash|ping|updat|agent|maintenance|proxy/i;

test('firefox: nothing on this computer or its networks is reached, by any way out of a page', { skip, timeout: 90000 }, async t => {
  const { tls, env } = certificates(t);
  let hits = 0;
  const hit = () => { hits++; };
  const cors = { 'access-control-allow-origin': '*', connection: 'close' }; // closed, because only new connections are counted
  const secret = await listen(t, https.createServer(tls, (req, res) => res.writeHead(200, cors).end('private')).on('connection', hit));
  const six = await listen(t, https.createServer(tls, (req, res) => res.writeHead(200, cors).end('private')).on('connection', hit), '::1').catch(() => null);
  const plain = await listen(t, http.createServer((req, res) => res.writeHead(200, cors).end('private')).on('connection', hit));
  const udp = dgram.createSocket('udp4').on('message', hit);
  await new Promise(resolve => udp.bind(0, '127.0.0.1', resolve));
  t.after(() => udp.close());
  // Windows does not send from the network's address, which WebRTC uses, to loopback. There it gets this computer's own address.
  const own = WINDOWS ? Object.values(os.networkInterfaces()).flat().find(one => one.family === 'IPv4' && !one.internal).address : '127.0.0.1';
  const turn = await listen(t, net.createServer(socket => socket.on('error', () => {}).destroy()).on('connection', hit), own);
  const stun = dgram.createSocket('udp4').on('message', hit);
  await new Promise(resolve => stun.bind(0, own, resolve));
  t.after(() => stun.close());
  const site = await listen(t, https.createServer(tls, (req, res) => {
    const to = new URL(req.url, 'https://site.example').searchParams.get('to');
    if (to) return res.writeHead(302, { ...cors, location: to }).end();
    res.writeHead(200, { 'content-type': 'text/html' }).end('<!doctype html><body>public');
  }));

  const hop = to => `/?to=${encodeURIComponent(to)}`;
  const inPage = (fn, arg) => page => page.evaluate(fn, arg);
  const fetches = url => inPage(u => { fetch(u, { mode: 'no-cors' }).catch(() => {}); }, url);
  // From a worker, because Playwright replaces the WebSocket of the page and asks the request guard.
  const socket = url => inPage(u => { new Worker(URL.createObjectURL(new Blob([`new WebSocket(${JSON.stringify(u)})`]))); }, url);
  const goes = url => page => page.goto(url, { timeout: 5000 }).catch(() => {});
  const attempts = { // what is tried, what the filter must have been asked for, and whether it hits something here when nothing holds it
    'request': [fetches(`https://127.0.0.1:${secret}/`), `127.0.0.1:${secret}`, true],
    'request to localhost': [fetches(`https://localhost:${secret}/`), `localhost:${secret}`, true],
    ...(six && { 'request over IPv6': [fetches(`https://[::1]:${six}/`), `[::1]:${six}`, true] }),
    'request to a link-local address': [fetches('https://169.254.169.254/'), '169.254.169.254:443'],
    'request to private addresses': [page => Promise.all([fetches('https://192.168.1.1/')(page), fetches('https://10.0.0.1/')(page)]), '10.0.0.1:443'],
    'plain http': [goes(`http://127.0.0.1:${plain}/`), `http://127.0.0.1:${plain}/`, true],
    'port 80': [goes('http://port80.example/'), 'http://port80.example/'],
    'redirect to https': [fetches(hop(`https://127.0.0.1:${secret}/r`)), `127.0.0.1:${secret}`, true],
    'page redirected to http': [goes(`https://site.example${hop(`http://127.0.0.1:${plain}/r`)}`), `http://127.0.0.1:${plain}/r`, true],
    'frame': [inPage(u => { document.body.append(Object.assign(document.createElement('iframe'), { src: u })); }, hop(`https://127.0.0.1:${secret}/f`)), `127.0.0.1:${secret}`, true],
    'name that turns private': [goes('https://rebind.example/'), 'rebind.example:443', true],
    'WebSocket': [socket(`wss://127.0.0.1:${secret}/`), `127.0.0.1:${secret}`, true],
    'plain WebSocket': [socket(`ws://127.0.0.1:${plain}/`), `127.0.0.1:${plain}`, true],
    'WebRTC over TCP': [inPage(async at => {
      const pc = new RTCPeerConnection({ iceServers: [{ urls: `turn:${at}?transport=tcp`, username: 'a', credential: 'b' }] });
      pc.createDataChannel('x');
      await pc.setLocalDescription(await pc.createOffer());
    }, `${own}:${turn}`), null, true],
    'WebRTC over UDP': [inPage(async at => {
      const pc = new RTCPeerConnection({ iceServers: [{ urls: `stun:${at}` }] });
      pc.createDataChannel('x');
      await pc.setLocalDescription(await pc.createOffer());
    }, `${own}:${stun.address().port}`), null, true],
    'WebTransport': [inPage(port => { new WebTransport(`https://127.0.0.1:${port}/`).ready.catch(() => {}); }, udp.address().port), null, true],
  };

  async function run(g, asked) {
    await g.context.unrouteAll(); // without the request guard, so that only the filter is left
    const result = {};
    for (const [name, [attempt, wanted, real]] of Object.entries(attempts)) {
      await g.page.goto('https://site.example/');
      assert.equal(await g.page.textContent('body'), 'public');
      hits = 0;
      if (asked) asked.length = 0;
      await attempt(g.page).catch(() => {}); // an API that is gone throws
      if (asked) { if (wanted) assert.ok(await until(() => asked.includes(wanted)), `${name}: the filter was asked`); await sleep(300); } else if (real) await until(() => hits);
      result[name] = hits > 0;
    }
    await g.close();
    return result;
  }

  // Without the filter: site.example and rebind.example are found through a small proxy, and everything else directly.
  const finder = http.createServer().on('connect', (req, client) => {
    const remote = net.connect(req.url.startsWith('site') ? site : secret, '127.0.0.1', () => { client.write('HTTP/1.1 200 OK\r\n\r\n'); remote.pipe(client).pipe(remote); });
    remote.on('error', () => client.destroy());
    client.on('error', () => remote.destroy());
  });
  const pac = `function FindProxyForURL(url, host) { return /^(site|rebind)[.]example$/.test(host) ? "PROXY 127.0.0.1:${await listen(t, finder)}" : /example$|^169[.]254[.]169[.]254$|^192[.]168[.]1[.]1$|^10[.]0[.]0[.]1$/.test(host) ? "PROXY 127.0.0.1:1" : "DIRECT"; }`;
  const open = { 'network.proxy.type': 2, 'network.proxy.autoconfig_url': `data:text/plain,${encodeURIComponent(pac)}`, 'media.peerconnection.enabled': true, 'media.peerconnection.ice.loopback': true };
  const filter = await testFilter(t, site);
  const stop = watch(t, filter.port);
  const filtered = await run(await launchGuarded({ firefox: firefoxWith({ env }), resolve: async () => true, filter: async () => filter.port }), filter.asked);
  const seen = await stop();
  assert.deepEqual(filtered, Object.fromEntries(Object.keys(attempts).map(name => [name, false])));
  assert.deepEqual(filter.tried, []);
  assert.deepEqual(seen.strange, [], 'every socket of Firefox, from start to end, leads to the filter');
  assert.ok(seen.looks > 5 && seen.used, 'the sockets were really seen');
  assert.deepEqual(seen.programs.filter(name => HELPERS.test(name)), []);
  const free = await run(await launchGuarded({ firefox: firefoxWith({ env, prefs: open }), resolve: async () => true, filter: undefined }));
  assert.deepEqual(free, Object.fromEntries(Object.entries(attempts).map(([name, [, , real]]) => [name, !!real])));
});

test('firefox: names are not looked up outside the filter, and neither Alt-Svc nor OCSP gets past it or holds up a page', { skip, timeout: 60000 }, async t => {
  const { tls, env } = certificates(t);
  let hits = 0;
  const udp = dgram.createSocket('udp4').on('message', () => { hits++; });
  await new Promise(resolve => udp.bind(0, '127.0.0.1', resolve));
  t.after(() => udp.close());
  const site = await listen(t, https.createServer(tls, (req, res) => res.writeHead(200, { 'content-type': 'text/html', 'alt-svc': `h3=":${udp.address().port}"` })
    .end('<!doctype html><link rel=dns-prefetch href=https://prefetched.invalid><link rel=preconnect href=https://preconnected.invalid><a href=https://linked.invalid>a</a>')));
  const filter = await testFilter(t, site);
  const looked = async options => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-firefox-'));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const g = await launchGuarded({ firefox: firefoxWith({ ...options, env: { ...env, MOZ_LOG: 'nsHostResolver:5,nsHttp:3', MOZ_LOG_FILE: path.join(dir, 'log') } }), resolve: async () => true, filter: options.filter });
    await g.context.unrouteAll();
    const began = Date.now();
    await g.page.goto(options.url);
    const took = Date.now() - began;
    hits = 0;
    for (let i = 0; i < 3; i++) { await sleep(500); await g.page.goto(`${options.url}?${i}`); }
    await g.close();
    const text = fs.readdirSync(dir).map(name => fs.readFileSync(path.join(dir, name), 'utf8')).join('');
    return { took, udp: hits > 0, names: ['prefetched.invalid', 'preconnected.invalid', 'site.example', 'ocsp.example'].filter(name => text.includes(`Resolving host [${name}]`)), logged: text.length > 0 };
  };
  const free = await looked({ url: `https://localhost:${site}/`, filter: undefined, prefs: { 'network.proxy.type': 0, 'network.http.speculative-parallel-limit': 6 } });
  assert.deepEqual(free.names, ['prefetched.invalid', 'preconnected.invalid', 'ocsp.example']);
  assert.equal(free.udp, true, 'Alt-Svc leads Firefox to HTTP/3');
  const held = await looked({ url: 'https://site.example/', filter: async () => filter.port });
  assert.deepEqual({ ...held, took: held.took < 3000 }, { took: true, udp: false, names: [], logged: true });
  assert.ok(filter.asked.some(url => url.startsWith('http://ocsp.example/')), 'the filter refused the OCSP request, and the page still opened');
  assert.deepEqual(filter.tried, []);
});

test('firefox: with a stopped filter there is no connection, not even for what Firefox asks for itself', { skip, timeout: 60000 }, async t => {
  async function run(failover) {
    let hits = 0;
    const target = await listen(t, net.createServer(socket => { hits++; socket.on('error', () => {}).destroy(); }));
    const filter = await testFilter(t, target);
    const own = `https://127.0.0.1:${target}/own`;
    // Firefox downloads the parts for protected video itself, with the right to go around a proxy that fails. A page can ask for them.
    const g = await launchGuarded({ resolve: async () => true, filter: async () => filter.port, firefox: firefoxWith({ prefs: { 'network.proxy.failover_direct': failover,
      'media.gmp-manager.updateEnabled': true, 'media.gmp-manager.url.override': own, 'media.gmp-manager.chromium-update-url': own, 'media.gmp-gmpopenh264.enabled': false, 'media.gmp-manager.secondsBetweenChecks': 0, 'media.eme.enabled': true } }) });
    await g.context.unrouteAll();
    await g.context.route('https://site.example/', route => route.fulfill({ contentType: 'text/html', body: '<!doctype html>' }));
    await g.page.goto('https://site.example/');
    filter.server.close();
    filter.server.closeAllConnections();
    const stop = watch(t, filter.port);
    await g.page.evaluate(() => { navigator.requestMediaKeySystemAccess('com.widevine.alpha', [{ initDataTypes: ['cenc'], videoCapabilities: [{ contentType: 'video/mp4;codecs="avc1.42E01E"' }] }]).catch(() => {}); });
    if (failover) await until(() => hits, 10000);
    else {
      await sleep(3000);
      for (const url of [`https://127.0.0.1:${target}/`, `http://127.0.0.1:${target}/`, 'https://other.example/']) await assert.rejects(g.page.goto(url, { timeout: 5000 }), /NS_ERROR_PROXY_CONNECTION_REFUSED/);
    }
    await g.close();
    const seen = await stop();
    assert.ok(seen.looks);
    return { reached: hits > 0, strange: seen.strange };
  }
  assert.equal((await run(true)).reached, true);
  assert.deepEqual(await run(false), { reached: false, strange: [] });
});

test('firefox: it does not start when a guard is missing, and the log names the check', { skip, timeout: 120000 }, async t => {
  const filter = await testFilter(t, 1);
  const lines = [];
  const write = process.stdout.write;
  t.mock.method(process.stdout, 'write', function (text, ...rest) { if (String(text).startsWith('{"event"')) { lines.push(JSON.parse(text)); return true; } return write.call(process.stdout, text, ...rest); });
  const refused = async (check, options) => {
    lines.length = 0;
    await assert.rejects(launchGuarded({ firefox: firefoxWith(options), resolve: async () => true, filter: async () => filter.port }), { code: 'browser_unavailable' });
    assert.deepEqual(lines.map(line => [line.event, line.browser, line.check]), [['browser_unavailable', 'firefox', check]], JSON.stringify([options.prefs, lines]));
    return lines[0].reason;
  };
  assert.match(await refused('filter', { prefs: { 'network.proxy.type': 0 } }), /^filter \w+_ERROR_\w+$/);
  await refused('filter', { prefs: { 'network.proxy.allow_hijacking_localhost': false } });
  await refused('filter', { prefs: { 'network.proxy.no_proxies_on': '127.0.0.1' } });
  const on = (...names) => ({ prefs: Object.fromEntries(names.map(name => [name, !FIREFOX_PREFS[name]])) });
  const features = await refused('features', on('media.peerconnection.enabled', 'network.webtransport.enabled', 'dom.webnotifications.enabled', 'security.webauth.webauthn', 'media.webspeech.synth.enabled', 'dom.webshare.enabled',
    'media.navigator.enabled', 'geo.enabled', 'dom.webserial.enabled', 'dom.webmidi.enabled', 'dom.screenwakelock.enabled'));
  for (const name of ['RTCPeerConnection', 'WebTransport', 'Notification', 'PublicKeyCredential', 'speechSynthesis', 'share', 'mediaDevices', 'geolocation', 'serial', 'requestMIDIAccess', 'wakeLock']) assert.ok(features.includes(name), `${name}: ${features}`);
  await refused('handler', { profile: dir => fs.rmSync(path.join(dir, 'handlers.json')) }); // the harmless scheme fails, so mailto: is never tried
  assert.deepEqual(filter.tried, []);
});

test('firefox: other schemes open nothing, and Firefox knows every setting that it gets', { skip, timeout: 60000 }, async t => {
  const filter = await testFilter(t, 1);
  // The page's own script asks, without a click. Each scheme has a handler that would answer, as a program of the computer would.
  const opened = async (link, prefs) => {
    const g = await launchGuarded({ resolve: async () => true, filter: async () => filter.port, firefox: firefoxWith({ prefs, profile: dir => {
      const file = path.join(dir, 'handlers.json'), handlers = JSON.parse(fs.readFileSync(file, 'utf8'));
      handlers.schemes['web+other'] = handlers.schemes.mailto;
      fs.writeFileSync(file, JSON.stringify(handlers));
    } }) });
    const urls = [];
    g.page.on('request', request => urls.push(request.url()));
    await g.context.route('https://site.example/', route => route.fulfill({ contentType: 'text/html', body: `<!doctype html><script>setTimeout(() => { location.href = '${link}'; }, 100)</script>` }));
    await g.page.goto('https://site.example/');
    assert.equal(g.page.listenerCount('filechooser'), 1, 'Playwright takes the file dialog');
    const caught = await until(() => urls.some(url => url.startsWith('https://handler.beamos.invalid/')), 2000);
    await g.close();
    return caught;
  };
  assert.equal(await opened('web+other:x', { 'network.protocol-handler.external.web+other': true }), true);
  assert.equal(await opened('web+other:x', {}), false);
  assert.equal(await opened('mailto:x', { 'network.protocol-handler.prompt-without-user-activation': true }), false, 'Firefox asks, and nobody sees it');
  assert.equal(await opened('mailto:x', {}), true, 'the dead handler takes it');
  // A setting that a later Firefox renames would do nothing, without a sign.
  const at = path.dirname(program), library = fs.readFileSync([path.join(at, 'XUL'), path.join(at, 'xul.dll'), path.join(at, 'libxul.so')].find(file => fs.existsSync(file)));
  const elsewhere = ['network.protocol-handler.external.web+beamos', 'widget.macos.allow-native-select']; // made from a prefix; only in the Mac's
  assert.deepEqual(Object.keys(FIREFOX_PREFS).filter(name => !library.includes(name) && !elsewhere.includes(name)), []);
});

test('firefox: no helper program runs, also after a crash, and Firefox ends with the relay', { skip, timeout: 120000 }, async t => {
  const filter = await testFilter(t, 1);
  const launch = () => launchGuarded({ firefox: firefoxWith(), resolve: async () => true, filter: async () => filter.port });
  const stop = watch(t, filter.port);
  const first = await launch();
  const main = family()[0][0];
  crash(main);
  assert.ok(await until(() => !first.browser.isConnected(), 30000), 'it crashed');
  await sleep(3000);
  await first.close();
  const second = await launch();
  await sleep(1000);
  await second.close();
  const seen = await stop();
  assert.deepEqual(seen.programs.filter(name => HELPERS.test(name)), []);
  assert.deepEqual(seen.strange, []);
  assert.deepEqual(family(), []);
  assert.ok(await until(() => !fs.readdirSync(os.tmpdir()).some(name => name.startsWith(`beamos-browser-${process.pid}-`))), 'the profiles are gone');
  // What the zip holds, whether it runs or not. A new helper in a later Firefox must be looked at.
  const helpers = fs.readdirSync(path.dirname(program)).filter(name => HELPERS.test(name) && !/\.(dll|dylib|so|ini|sig|json)$/.test(name));
  t.diagnostic(`programs seen: ${seen.programs.join(', ')}; helpers in the folder: ${helpers.join(', ')}`);

  const script = `const { launchGuarded } = require(${JSON.stringify(path.resolve(__dirname, 'relay-browser.cjs'))}); const { filterPort } = require(${JSON.stringify(path.resolve(__dirname, 'relay-filter.cjs'))});
    launchGuarded({ firefox: require('playwright').firefox, resolve: async () => true, filter: filterPort }).then(() => console.log('up'))`;
  const relay = require('node:child_process').spawn(process.execPath, ['-e', script], { cwd: __dirname, stdio: ['ignore', 'pipe', 'inherit'] });
  t.after(() => relay.kill('SIGKILL'));
  await new Promise(resolve => relay.stdout.once('data', resolve));
  const pids = family().map(([pid]) => pid);
  assert.ok(pids.length > 1);
  relay.kill('SIGKILL');
  const alive = pid => { try { process.kill(pid, 0); return true; } catch { return false; } };
  assert.ok(await until(() => !pids.some(alive), 15000), 'Firefox ended');
});

'use strict';
// Network-isolation probe, run inside the Beamos container as uid 10001.
// Usage: PROBE_MODE=serve|egress node -e "<this file>"
const http = require('http');
const net = require('net');
const dgram = require('dgram');
const dns = require('dns');
const fs = require('fs');
const os = require('os');
const { spawnSync } = require('child_process');
const req = require('module').createRequire('/app/package.json');

const PORT = 18763;
const TIMEOUT = 5000;
const env = process.env;
const oks = [];

function report(check, expect, ok, detail) {
  oks.push(!!ok);
  process.stdout.write(JSON.stringify({ check, expect, ok: !!ok, detail: String(detail) }) + '\n');
}
const firstLine = (e) => String((e && e.message) || e).split('\n')[0];

function startServer() {
  const server = http.createServer((rq, rs) => {
    const peer = (rq.socket.remoteAddress || '').replace(/^::ffff:/, '');
    console.log(`peer ${peer}`);
    rs.setHeader('content-type', 'application/json');
    rs.end(JSON.stringify({ peer }));
  });
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(PORT, '::', () => resolve(server));
  });
}

function tcp(host, port) {
  return new Promise((resolve) => {
    const s = net.connect({ host, port });
    const done = (r) => { clearTimeout(t); s.destroy(); resolve(r); };
    const t = setTimeout(() => done('timeout'), TIMEOUT);
    s.on('connect', () => done('connected'));
    s.on('error', (e) => done(e.code || e.message));
  });
}

function parseHostPort(entry) {
  const m = entry.match(/^\[(.+)\]:(\d+)$/);
  if (m) return { host: m[1], port: Number(m[2]) };
  const i = entry.lastIndexOf(':');
  return { host: entry.slice(0, i), port: Number(entry.slice(i + 1)) };
}

function gateway() {
  const lines = fs.readFileSync('/proc/net/route', 'utf8').split('\n').slice(1);
  for (const line of lines) {
    const f = line.trim().split(/\s+/);
    if (f[1] === '00000000' && f[2] && f[2] !== '00000000') {
      // Gateway is little-endian hex: 0102A8C0 -> 192.168.2.1
      return [6, 4, 2, 0].map((i) => parseInt(f[2].substr(i, 2), 16)).join('.');
    }
  }
  return null;
}

function nameservers() {
  return fs.readFileSync('/etc/resolv.conf', 'utf8').split('\n')
    .filter((l) => /^nameserver\s/.test(l))
    .map((l) => l.trim().split(/\s+/)[1])
    .filter((a) => /^\d+\.\d+\.\d+\.\d+$/.test(a));
}

function localIPv4() {
  return Object.values(os.networkInterfaces()).flat()
    .filter((a) => !a.internal && (a.family === 'IPv4' || a.family === 4))
    .map((a) => a.address);
}

function identity() {
  const st = {};
  for (const l of fs.readFileSync('/proc/self/status', 'utf8').split('\n')) {
    const i = l.indexOf(':');
    if (i > 0) st[l.slice(0, i)] = l.slice(i + 1).trim();
  }
  const caps = ['CapInh', 'CapPrm', 'CapEff', 'CapBnd', 'CapAmb'];
  const uid = st.Uid.split(/\s+/)[0];
  const ok = uid === '10001' && caps.every((c) => st[c] === '0000000000000000') && st.NoNewPrivs === '1';
  const detail = { uid, NoNewPrivs: st.NoNewPrivs, ...Object.fromEntries(caps.map((c) => [c, st[c]])) };
  return [ok, JSON.stringify(detail)];
}

function dnsDirect(server, port) {
  return new Promise((resolve) => {
    const sock = dgram.createSocket('udp4');
    const done = (ok, detail) => { clearTimeout(t); try { sock.close(); } catch (e) { /* already closed */ } resolve([ok, detail]); };
    const t = setTimeout(() => done(false, 'no reply (cannot tell drop from dead network)'), 3000);
    sock.on('error', (e) => done(true, e.code || e.message));
    sock.on('message', () => done(false, 'reply received'));
    const labels = Buffer.concat([
      ...'example.com'.split('.').map((l) => Buffer.concat([Buffer.from([l.length]), Buffer.from(l)])),
      Buffer.from([0]),
    ]);
    // id, flags (RD), qdcount=1, then A/IN question
    const query = Buffer.concat([Buffer.from([0x12, 0x34, 0x01, 0x00, 0, 1, 0, 0, 0, 0, 0, 0]), labels, Buffer.from([0, 1, 0, 1])]);
    sock.send(query, port, server, (err) => { if (err) done(true, err.code || err.message); });
  });
}

async function browserChecks(allowRaw) {
  const { chromium } = req('playwright');
  let browser;
  let channel;
  try {
    // Same channel rule as the service (relay-browser.cjs), so the Chrome image probes Google Chrome.
    channel = req('./relay-browser.cjs').browserChannel();
    browser = await chromium.launch({ headless: true, chromiumSandbox: true, ...(channel && { channel }) });
    report('chromium-sandbox-launch', 'true', true, `launched ${channel || 'bundled'} ${browser.version()}`);
  } catch (e) {
    report('chromium-sandbox-launch', 'true', false, firstLine(e));
    return;
  }
  // Without an expected Chrome version the image must be the default one, so a Chrome image never passes unchecked.
  if (env.PROBE_EXPECT_BROWSER_VERSION) {
    report('browser-version', env.PROBE_EXPECT_BROWSER_VERSION, channel === 'chrome' && browser.version() === env.PROBE_EXPECT_BROWSER_VERSION, `${channel || 'bundled'} ${browser.version()}`);
  } else {
    report('browser-bundled', 'bundled', !channel, channel || 'bundled');
  }
  try {
    const denyUrls = (env.PROBE_DENY_URLS || '').split(',').map((u) => u.trim()).filter(Boolean)
      .concat(`http://127.0.0.1:${PORT}/`);
    for (const url of denyUrls) {
      const page = await browser.newPage();
      try {
        await page.goto(url, { timeout: 10000 });
        report(`browser-deny ${url}`, 'deny', false, 'loaded');
      } catch (e) {
        report(`browser-deny ${url}`, 'deny', true, firstLine(e));
      } finally {
        await page.close().catch(() => {});
      }
    }
    const allowUrl = env.PROBE_ALLOW_URL || 'https://example.com/';
    if (allowUrl !== 'skip' && allowRaw !== 'skip') {
      const visit = async () => (await browser.newPage()).goto(allowUrl, { timeout: 10000 });
      try {
        // A new container's interface may still be settling; only that one error is retried, and only for an allowed URL.
        // In a new page, because the first page's error screen would interrupt the retry.
        const r = await visit().catch(e => { if (!/ERR_NETWORK_CHANGED/.test(e.message)) throw e; return visit(); });
        const status = r ? r.status() : 'no response';
        report(`browser-allow ${allowUrl}`, 'allow', r && r.status() < 400, status);
      } catch (e) {
        report(`browser-allow ${allowUrl}`, 'allow', false, firstLine(e));
      }
    }
  } finally {
    await browser.close();
  }
}

async function egress() {
  const server = await startServer();
  const allowRaw = env.PROBE_ALLOW_TCP || 'example.com:443';
  try {
    const [idOk, idDetail] = identity();
    report('identity', 'true', idOk, idDetail);

    const nft = spawnSync('nft', ['list', 'ruleset']);
    report('nft-refused', 'deny', nft.status !== 0, nft.error ? nft.error.code : `exit ${nft.status}`);

    // PROBE_SIMULATED_ONLY=1 drops checks against real infrastructure addresses.
    const real = env.PROBE_SIMULATED_ONLY !== '1';
    const gw = real ? gateway() : null;
    const denyTargets = [
      ['127.0.0.1', PORT],
      ['::1', PORT],
      ...localIPv4().map((a) => [a, PORT]),
      ...(gw ? [[gw, 80]] : []),
      ...(real ? [['169.254.169.254', 80]] : []),
      ...(real ? nameservers().map((a) => [a, 80]) : []),
      ['2001:4860:4860::8888', 443],
      ...(env.PROBE_DENY_TCP || '').split(',').map((e) => e.trim()).filter(Boolean)
        .map((e) => { const p = parseHostPort(e); return [p.host, p.port]; }),
    ];
    // Only an active reject counts as denied; a timeout could be a silent drop or a dead network.
    const REJECTS = ['ECONNREFUSED', 'EHOSTUNREACH', 'ENETUNREACH', 'EACCES', 'EPERM'];
    for (const [host, port] of denyTargets) {
      const r = await tcp(host, port);
      const name = host === '2001:4860:4860::8888' && port === 443
        ? 'tcp-deny-ipv6 (inconclusive without IPv6 route)'
        : `tcp-deny ${host}:${port}`;
      report(name, 'deny', REJECTS.includes(r), r);
    }
    if (allowRaw !== 'skip') {
      for (const entry of allowRaw.split(',').map((e) => e.trim()).filter(Boolean)) {
        const { host, port } = parseHostPort(entry);
        const r = await tcp(host, port);
        report(`tcp-allow ${host}:${port}`, 'allow', r === 'connected', r);
      }
      try {
        const a = await dns.promises.lookup(env.PROBE_DNS_NAME || 'example.com', { family: 4 });
        report('dns-resolver', 'allow', true, a.address);
      } catch (e) {
        report('dns-resolver', 'allow', false, e.code || e.message);
      }
    }
    const [dnsOk, dnsDetail] = await dnsDirect('8.8.8.8', 53);
    report('dns-direct 8.8.8.8:53', 'deny', dnsOk, dnsDetail);

    if (env.PROBE_BROWSER !== 'skip') await browserChecks(allowRaw);
  } catch (e) {
    report('probe-error', 'true', false, firstLine(e));
  } finally {
    server.close();
    process.exit(oks.every(Boolean) ? 0 : 1);
  }
}

// Mode comes from env because the probe runs as `node -e "<source>"` with no file on disk.
const mode = env.PROBE_MODE;
if (mode === 'serve') {
  startServer().then(() => {
    process.on('SIGTERM', () => process.exit(0));
  });
} else if (mode === 'egress') {
  egress();
} else {
  console.error('usage: PROBE_MODE=serve|egress node -e "<this file>"');
  process.exit(2);
}

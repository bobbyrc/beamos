const dns = require('node:dns');
const net = require('node:net');
const http = require('node:http');
const https = require('node:https');

const V4_DENIED = [
  ['0.0.0.0', 8], ['10.0.0.0', 8], ['100.64.0.0', 10], ['127.0.0.0', 8], ['169.254.0.0', 16],
  ['172.16.0.0', 12], ['192.0.0.0', 24], ['192.0.2.0', 24], ['192.88.99.0', 24], ['192.168.0.0', 16],
  ['198.18.0.0', 15], ['198.51.100.0', 24], ['203.0.113.0', 24], ['224.0.0.0', 4], ['240.0.0.0', 4],
  ['192.31.196.0', 24], ['192.52.193.0', 24], ['192.175.48.0', 24],
];
const v4Denied = new net.BlockList();
for (const [addr, bits] of V4_DENIED) v4Denied.addSubnet(addr, bits, 'ipv4');

// Only global unicast 2000::/3 is public; documentation, 6to4 and Teredo ranges inside it are not.
const v6Allowed = new net.BlockList();
v6Allowed.addSubnet('2000::', 3, 'ipv6');
const v6Denied = new net.BlockList();
for (const [addr, bits] of [['2001::', 23], ['2001:db8::', 32], ['2002::', 16], ['3fff::', 20]]) v6Denied.addSubnet(addr, bits, 'ipv6');

const NAME_SUFFIXES = ['.localhost', '.local', '.lan', '.internal', '.home.arpa', '.intranet', '.corp'];
const REDIRECTS = [301, 302, 303, 307, 308];

function isPublicV4(ip) {
  return !v4Denied.check(ip, 'ipv4');
}

function isPublicAddress(ip) {
  // Zone IDs (fe80::1%eth0) name a local interface, so no address carrying one is public.
  if (ip.includes('%')) return false;
  ip = ip.replace(/^\[(.*)\]$/, '$1');
  if (net.isIP(ip) === 0) return false;
  const lower = ip.toLowerCase();
  // Mapped addresses must be judged by their embedded IPv4, or ::ffff:127.0.0.1 would pass as IPv6.
  if (lower.startsWith('::ffff:')) {
    const rest = lower.slice(7);
    if (net.isIPv4(rest)) return isPublicV4(rest);
    const m = /^([0-9a-f]{1,4}):([0-9a-f]{1,4})$/.exec(rest);
    if (m) {
      const a = parseInt(m[1], 16), b = parseInt(m[2], 16);
      return isPublicV4([a >> 8, a & 255, b >> 8, b & 255].join('.'));
    }
  }
  if (net.isIPv4(ip)) return isPublicV4(ip);
  return v6Allowed.check(ip, 'ipv6') && !v6Denied.check(ip, 'ipv6');
}

function checkUrlWith(url, { allowAnyPort, protocols }, allowAddress) {
  let u;
  try { u = new URL(url); } catch { return 'blocked_url'; }
  if (!protocols.includes(u.protocol) || u.username || u.password || (!allowAnyPort && u.port !== '')) return 'blocked_url';
  const h = u.hostname.replace(/^\[(.*)\]$/, '$1').toLowerCase();
  if (!h) return 'blocked_url';
  if (net.isIP(h)) return allowAddress(h) ? null : 'blocked_address';
  if (h === 'localhost' || !h.includes('.') || NAME_SUFFIXES.some(s => h.endsWith(s))) return 'blocked_address';
  return null;
}

function checkUrl(url, { allowAnyPort = false, protocols = ['https:'] } = {}) {
  return checkUrlWith(url, { allowAnyPort, protocols }, isPublicAddress);
}

async function resolvesPublic(hostname, { allowAddress = isPublicAddress } = {}) {
  const h = hostname.replace(/^\[(.*)\]$/, '$1');
  if (net.isIP(h)) return allowAddress(h);
  try {
    const addrs = await dns.promises.lookup(h, { all: true, verbatim: true });
    return addrs.length > 0 && addrs.every(a => allowAddress(a.address));
  } catch {
    return false;
  }
}

// Connections are pinned to the addresses that passed the check, so a DNS rebind between check and connect cannot reach a private host.
function guardLookup(allowAddress) {
  return (hostname, opts, cb) => {
    dns.lookup(hostname, { all: true, verbatim: true }, (err, addrs) => {
      if (err) return cb(err);
      if (!addrs.length || addrs.some(a => !allowAddress(a.address))) return cb(Object.assign(new Error('blocked_address'), { code: 'blocked_address' }));
      if (opts && opts.all) return cb(null, addrs);
      cb(null, addrs[0].address, addrs[0].family);
    });
  };
}

function createFetcher({ allowAddress = isPublicAddress, protocols = ['https:'], allowAnyPort = false, timeoutMs = 10000, maxRedirects = 3 } = {}) {
  const guardedLookup = guardLookup(allowAddress);

  return function fetch(url, { maxBytes }) {
    return new Promise((resolve, reject) => {
      let req = null;
      let done = false;
      const finish = (err, value) => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        if (err) {
          if (req) req.destroy();
          reject(err);
        } else resolve(value);
      };
      const fail = (code, status) => finish(Object.assign(new Error(code), { code, status }));
      const timer = setTimeout(() => fail('timeout'), timeoutMs);

      const hop = (current, n) => {
        const reason = checkUrlWith(current, { allowAnyPort, protocols }, allowAddress);
        if (reason) return fail(reason);
        const u = new URL(current);
        req = (u.protocol === 'https:' ? https : http).request(u, {
          method: 'GET',
          agent: false,
          headers: { 'user-agent': 'Beamos/1', accept: '*/*', 'accept-encoding': 'identity' },
          lookup: guardedLookup,
        }, res => {
          if (done) return res.resume();
          if (res.socket?.remoteAddress && !allowAddress(res.socket.remoteAddress)) {
            res.resume();
            return fail('blocked_address');
          }
          const { statusCode: status, headers } = res;
          if (REDIRECTS.includes(status) && headers.location) {
            res.resume();
            if (n + 1 > maxRedirects) return fail('too_many_redirects');
            let next;
            try { next = new URL(headers.location, current).href; } catch { return fail('blocked_url'); }
            return hop(next, n + 1);
          }
          if (status < 200 || status > 299) {
            res.resume();
            return fail('http_status', status);
          }
          if (headers['content-encoding'] && headers['content-encoding'] !== 'identity') {
            res.resume();
            return fail('fetch_failed');
          }
          if (headers['content-length'] !== undefined && Number(headers['content-length']) > maxBytes) {
            res.destroy();
            return fail('too_large');
          }
          const chunks = [];
          let total = 0;
          res.on('data', chunk => {
            total += chunk.length;
            if (total > maxBytes) {
              res.destroy();
              return fail('too_large');
            }
            chunks.push(chunk);
          });
          res.on('end', () => finish(null, { url: current, status, contentType: (headers['content-type'] || '').toLowerCase(), body: Buffer.concat(chunks) }));
          res.on('error', () => fail('fetch_failed'));
          res.on('close', () => fail('fetch_failed'));
        });
        req.on('error', err => fail(err.code === 'blocked_address' ? 'blocked_address' : 'fetch_failed'));
        req.end();
      };

      try { hop(url, 0); } catch { fail('fetch_failed'); }
    });
  };
}

module.exports = { isPublicAddress, checkUrl, resolvesPublic, guardLookup, createFetcher };

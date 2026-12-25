const http = require('node:http');
const net = require('node:net');
const os = require('node:os');
const { checkUrl, isPublicAddress, guardLookup } = require('./relay-net.cjs');

// Home devices often have public IPv6 addresses, so an address in a subnet of this computer is refused as well.
function onOwnNetwork(ip) {
  const own = new net.BlockList();
  for (const { cidr, family, internal } of Object.values(os.networkInterfaces()).flat()) {
    if (!cidr || internal) continue; // ::1 as a /64 would also match every IPv4 address
    const [address, bits] = cidr.split('/');
    // DHCPv6 reports a single address (/128), but its neighbours share the /64.
    own.addSubnet(address, family === 'IPv6' ? Math.min(Number(bits), 64) : Number(bits), family.toLowerCase());
  }
  return own.check(ip, net.isIPv6(ip) ? 'ipv6' : 'ipv4');
}

function allowed(ip) {
  try { return isPublicAddress(ip) && !onOwnNetwork(ip); } catch { return false; } // the system may refuse to list its interfaces
}

// An HTTP proxy that is the browser's only way out: TCP 443 to public addresses. It judges every connection, so it also covers what
// Playwright does not intercept, and it connects to the address it checked, so a later DNS answer cannot change the target.
function createFilter({ allowAddress = allowed, connect = net.connect, timeoutMs = 10000 } = {}) {
  const server = http.createServer((req, res) => res.writeHead(403).end()); // plain HTTP
  server.on('connect', (req, client, head) => {
    client.on('error', () => client.destroy());
    const refuse = () => client.end('HTTP/1.1 403 Forbidden\r\n\r\n');
    const url = `https://${req.url}`;
    if (checkUrl(url)) return refuse();
    const host = new URL(url).hostname.replace(/^\[(.*)\]$/, '$1');
    if (net.isIP(host) && !allowAddress(host)) return refuse(); // connect() does not look up a literal address
    const remote = connect({ host, port: 443, lookup: guardLookup(allowAddress) });
    remote.setTimeout(timeoutMs, () => remote.destroy(new Error('timeout')));
    remote.on('error', refuse);
    client.on('close', () => remote.destroy());
    remote.on('connect', () => {
      remote.setTimeout(0);
      remote.off('error', refuse).on('error', () => client.destroy());
      remote.on('close', () => client.destroySoon()); // after the bytes still queued for a slow reader
      client.write('HTTP/1.1 200 Connection Established\r\n\r\n');
      if (head.length) remote.write(head);
      remote.pipe(client);
      client.pipe(remote);
    });
  });
  return server;
}

let shared;
// The port of the one filter of this process, started at the first use.
function filterPort() {
  shared ||= new Promise((resolve, reject) => {
    const server = createFilter();
    server.on('error', err => { shared = undefined; reject(err); });
    server.listen(0, '127.0.0.1', () => { server.unref(); resolve(server.address().port); });
  });
  return shared;
}

module.exports = { createFilter, filterPort, onOwnNetwork };

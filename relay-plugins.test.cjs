const test = require('node:test');
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createCore, loadPlugins, pluginRoutes, matches } = require('./relay-plugins.cjs');

function withRoot(fn) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-plugins-'));
  try {
    return fn(tmp, path.join(tmp, 'plugins'));
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

// Writes plugins/<name>/relay.cjs with the given source.
function plugin(root, name, source) {
  const dir = path.join(root, name);
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, 'relay.cjs'), source);
}

const GOOD = 'module.exports = { apiVersion: 1, create: () => ({}) };\n';

test('a missing plugins directory loads no plugins', () => withRoot((tmp) => {
  assert.deepEqual(loadPlugins(path.join(tmp, 'missing'), {}), []);
}));

test('a plain file beside the plugins is ignored', () => withRoot((tmp, root) => {
  fs.mkdirSync(root);
  fs.writeFileSync(path.join(root, 'notes.txt'), 'hello');
  plugin(root, 'site', GOOD);
  assert.deepEqual(loadPlugins(root, {}).map(p => p.name), ['site']);
}));

test('a plugin with only a web half is ignored', () => withRoot((tmp, root) => {
  fs.mkdirSync(path.join(root, 'web'), { recursive: true });
  fs.writeFileSync(path.join(root, 'web', 'index.html'), '<p>');
  assert.deepEqual(loadPlugins(root, {}), []);
}));

test('a bad plugin name is refused', () => withRoot((tmp, root) => {
  plugin(root, 'Example', GOOD);
  assert.throws(() => loadPlugins(root, {}), /^Error: plugin "Example": the name must match /);
}));

test('a wrong or missing apiVersion is refused', () => withRoot((tmp, root) => {
  plugin(root, 'a', 'module.exports = { apiVersion: 2, create: () => ({}) };\n');
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "a": apiVersion must be 1' });
  fs.rmSync(path.join(root, 'a'), { recursive: true });
  plugin(root, 'a', 'module.exports = { create: () => ({}) };\n');
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "a": apiVersion must be 1' });
}));

test('a plugin without create is refused', () => withRoot((tmp, root) => {
  plugin(root, 'a', 'module.exports = { apiVersion: 1 };\n');
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "a": create is missing' });
}));

test('a create that throws a multi-line error gives one line naming the plugin', () => withRoot((tmp, root) => {
  plugin(root, 'a', 'module.exports = { apiVersion: 1, create: () => { throw new Error("first line\\nsecond line"); } };\n');
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "a": first line' });
}));

test('a syntax error in relay.cjs gives one line naming the plugin', () => withRoot((tmp, root) => {
  plugin(root, 'a', 'module.exports = {\n');
  assert.throws(() => loadPlugins(root, {}), error => {
    assert.ok(error.message.startsWith('plugin "a": '));
    assert.ok(!error.message.includes('\n'));
    return true;
  });
}));

test('create must return a plain object, not null or a promise', () => withRoot((tmp, root) => {
  plugin(root, 'a', 'module.exports = { apiVersion: 1, create: () => null };\n');
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "a": create() must return an object' });
  fs.rmSync(path.join(root, 'a'), { recursive: true });
  plugin(root, 'a', 'module.exports = { apiVersion: 1, create: async () => ({}) };\n');
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "a": create() must return an object' });
}));

test('parseSource without open is refused', () => withRoot((tmp, root) => {
  plugin(root, 'a', 'module.exports = { apiVersion: 1, create: () => ({ parseSource: () => null }) };\n');
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "a": open is missing' });
}));

test('plugins load in name order and get the core object', () => withRoot((tmp, root) => {
  const core = { marker: true };
  plugin(root, 'b', 'module.exports = { apiVersion: 1, create: core => ({ seen: core }) };\n');
  plugin(root, 'a', 'module.exports = { apiVersion: 1, create: core => ({ seen: core }) };\n');
  const loaded = loadPlugins(root, core);
  assert.deepEqual(loaded.map(p => p.name), ['a', 'b']);
  assert.equal(loaded[0].instance.seen, core);
}));

test('a plugin directory that is a symlink out of the plugins directory is refused', () => withRoot((tmp, root) => {
  plugin(tmp, 'outside', GOOD);
  fs.mkdirSync(root);
  fs.symlinkSync(path.join(tmp, 'outside'), path.join(root, 'linked'));
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "linked": a symlink leaves the plugins directory' });
}));

test('a relay.cjs that is a symlink out of the plugins directory is refused', () => withRoot((tmp, root) => {
  fs.writeFileSync(path.join(tmp, 'outside.cjs'), GOOD);
  fs.mkdirSync(path.join(root, 'a'), { recursive: true });
  fs.symlinkSync(path.join(tmp, 'outside.cjs'), path.join(root, 'a', 'relay.cjs'));
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "a": a symlink leaves the plugins directory' });
}));

test('a nested symlink out of the plugins directory is refused', () => withRoot((tmp, root) => {
  plugin(root, 'a', GOOD);
  fs.mkdirSync(path.join(tmp, 'elsewhere'));
  fs.symlinkSync(path.join(tmp, 'elsewhere'), path.join(root, 'a', 'lib'));
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "a": a symlink leaves the plugins directory' });
}));

test('a symlink that stays inside the plugin is allowed', () => withRoot((tmp, root) => {
  plugin(root, 'a', 'module.exports = { apiVersion: 1, create: () => ({}) };\n');
  fs.writeFileSync(path.join(root, 'a', 'impl.cjs'), GOOD);
  fs.rmSync(path.join(root, 'a', 'relay.cjs'));
  fs.symlinkSync(path.join(root, 'a', 'impl.cjs'), path.join(root, 'a', 'relay.cjs'));
  assert.deepEqual(loadPlugins(root, {}).map(p => p.name), ['a']);
}));

test('routes are refused when a core path covers them, by string, pattern or sample media path', () => {
  const handler = () => ({});
  const core = ['/streams', `/${'0'.repeat(64)}/1.ts`];
  const one = route => [{ name: 'a', instance: { routes: [{ method: 'GET', path: route, handler }] } }];
  assert.throws(() => pluginRoutes(one('/streams'), core), { message: 'plugin "a": route GET /streams clashes with a core route' });
  assert.throws(() => pluginRoutes(one(/^\/streams/), core), /clashes with a core route/);
  assert.throws(() => pluginRoutes(one(/^\/[0-9a-f]{64}\//), core), /clashes with a core route/);
});

test('the same method and path in two plugins is refused, and the first plugin is named', () => {
  const handler = () => ({});
  const plugins = [
    { name: 'a', instance: { routes: [{ method: 'GET', path: '/x', handler }] } },
    { name: 'b', instance: { routes: [{ method: 'GET', path: /^\/x$/, handler }] } },
  ];
  assert.throws(() => pluginRoutes(plugins, []), { message: 'plugin "b": route GET /^\\/x$/ clashes with plugin "a"' });
});

test('bad method, bad path and a global flag are refused', () => {
  const handler = () => ({});
  const check = (route, method = 'GET') => () => pluginRoutes([{ name: 'a', instance: { routes: [{ method, path: route, handler }] } }], []);
  assert.throws(check('/x', 'PUT'), { message: 'plugin "a": bad route PUT /x' });
  assert.throws(check('x'), { message: 'plugin "a": bad route GET x' });
  assert.throws(check(/^\/x/g), /bad route GET/);
});

test('the same path with different methods is allowed', () => {
  const handler = () => ({});
  const routes = pluginRoutes([{ name: 'a', instance: { routes: [{ method: 'GET', path: '/x', handler }, { method: 'POST', path: '/x', handler }] } }], []);
  assert.deepEqual(routes.map(r => r.method), ['GET', 'POST']);
  assert.ok(matches(/^\/x$/, '/x') && matches('/x', '/x') && !matches('/x', '/y'));
});

test('createCore returns a frozen object with exactly the documented members', () => {
  const core = createCore();
  assert.ok(Object.isFrozen(core));
  assert.deepEqual(Object.keys(core).sort(), [
    'LIMITS', 'SEGMENT_LIMIT', 'cancellable', 'checkUrl', 'countReply', 'fetch', 'findCandidates', 'isMpegTs',
    'launchGuarded', 'passiveHls', 'playwright', 'publicHttps', 'relayCandidates', 'watchVideo',
  ]);
  assert.equal(core.publicHttps, false);
  assert.equal(createCore({ publicHttps: true }).publicHttps, true);
});

test('a broken plugin makes service.cjs exit 2 with one Plugin error line', () => withRoot((tmp, root) => {
  plugin(root, 'bad', 'module.exports = { apiVersion: 2 };\n');
  const service = path.join(__dirname, 'service.cjs');
  const r = spawnSync(process.execPath, [service], {
    encoding: 'utf8',
    env: {
      PATH: process.env.PATH,
      BEAMOS_HOST: '127.0.0.1',
      BEAMOS_BASE_URL: 'http://127.0.0.1:18763',
      BEAMOS_TOKEN: 'x'.repeat(40),
      BEAMOS_PLUGINS_DIR: root,
    },
  });
  assert.equal(r.status, 2);
  const lines = r.stderr.trimEnd().split('\n');
  assert.equal(lines.length, 1);
  assert.match(lines[0], /^Plugin error: plugin "/);
}));

test('a link from one plugin into another plugin\'s file is refused before any plugin code runs', () => withRoot((tmp, root) => {
  const escaped = 'beamosPluginEscapeTest';
  delete globalThis[escaped];
  fs.writeFileSync(path.join(tmp, 'outside.cjs'), `globalThis.${escaped} = true;\n`);
  plugin(root, 'a', `module.exports = { apiVersion: 1, create: () => { require('./lib/x.cjs'); return {}; } };\n`);
  fs.mkdirSync(path.join(root, 'shared', 'lib'), { recursive: true });
  fs.symlinkSync('../shared/lib', path.join(root, 'a', 'lib'));
  fs.symlinkSync(path.join(tmp, 'outside.cjs'), path.join(root, 'shared', 'lib', 'x.cjs'));
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "shared": a symlink leaves the plugins directory' });
  assert.equal(globalThis[escaped], undefined);
  delete globalThis[escaped];
}));

test('a web-only plugin with a link out of the plugins directory is refused', () => withRoot((tmp, root) => {
  fs.writeFileSync(path.join(tmp, 'secret.txt'), 'x');
  fs.mkdirSync(path.join(root, 'web'), { recursive: true });
  fs.symlinkSync(path.join(tmp, 'secret.txt'), path.join(root, 'web', 'index.html'));
  assert.throws(() => loadPlugins(root, {}), { message: 'plugin "web": a symlink leaves the plugins directory' });
}));

test('a plugin entry that is a symlink to a plain file is refused with one line naming the plugin', () => withRoot((tmp, root) => {
  fs.mkdirSync(root);
  fs.writeFileSync(path.join(root, 'notes.txt'), 'x');
  fs.symlinkSync(path.join(root, 'notes.txt'), path.join(root, 'x'));
  assert.throws(() => loadPlugins(root, {}), error => {
    assert.ok(error.message.startsWith('plugin "x": '));
    assert.ok(!error.message.includes('\n'));
    return true;
  });
}));

test('a route entry that is null or has a symbol path is refused and names the plugin', () => {
  const plugins = route => [{ name: 'x', instance: { routes: [route] } }];
  assert.throws(() => pluginRoutes(plugins(null), []), { message: /^plugin "x": bad route/ });
  assert.throws(() => pluginRoutes(plugins({ method: 'GET', path: Symbol(), handler: () => ({}) }), []), { message: /^plugin "x": bad route/ });
});

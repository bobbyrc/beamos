const test = require('node:test');
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createCore, loadPlugins, loadInstalled, describe, pluginRoutes, matches } = require('./relay-plugins.cjs');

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

// An installed plugin lives in <store>/installed/<name>; the store is a fresh temp directory per test.
async function withStore(fn) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'beamos-installed-'));
  try {
    const store = path.join(tmp, 'store');
    fs.mkdirSync(store);
    return await fn(store, path.join(tmp, 'plugins'), tmp);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

const installed = (store, name, source) => plugin(path.join(store, 'installed'), name, source);

test('an installed plugin loads by name from the store', () => withStore(async (store, builtIn) => {
  installed(store, 'hello', GOOD);
  const [found] = loadInstalled(store, {}, builtIn);
  assert.equal(found.name, 'hello');
  assert.ok(found.instance);
  assert.equal(found.error, undefined);
}));

test('broken installed plugins are each reported in one line while a good neighbour loads', () => withStore(async (store, builtIn) => {
  const bad = {
    'a-throw': 'module.exports = { apiVersion: 1, create: () => { throw new Error("boom"); } };\n',
    'b-syntax': 'module.exports = {\n',
    'c-version': 'module.exports = { apiVersion: 2, create: () => ({}) };\n',
    'd-async': 'module.exports = { apiVersion: 1, create: async () => { throw new Error("late"); } };\n',
    Example: GOOD,
  };
  for (const [name, source] of Object.entries(bad)) installed(store, name, source);
  installed(store, 'hello', GOOD);
  const found = Object.fromEntries(loadInstalled(store, {}, builtIn).map(p => [p.name, p]));
  assert.equal(found['a-throw'].error, 'boom');
  assert.match(found['b-syntax'].error, /^[^\n]+$/);
  assert.equal(found['c-version'].error, 'apiVersion must be 1');
  assert.equal(found['d-async'].error, 'create() must return an object');
  assert.match(found.Example.error, /^the name must match /);
  assert.ok(found.hello.instance);
  assert.equal(found.hello.error, undefined);
}));

test('an async create() that rejects is reported without an unhandled rejection', () => withStore(async (store, builtIn) => {
  const unhandled = [];
  const onUnhandled = reason => unhandled.push(reason);
  process.on('unhandledRejection', onUnhandled);
  try {
    installed(store, 'hello', 'module.exports = { apiVersion: 1, create: async () => { throw new Error("late"); } };\n');
    assert.deepEqual(loadInstalled(store, {}, builtIn), [{ name: 'hello', error: 'create() must return an object' }]);
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(unhandled, []);
  } finally {
    process.off('unhandledRejection', onUnhandled);
  }
}));

test('an installed name that a built-in directory has is refused, and its code never runs', () => withStore(async (store, builtIn) => {
  const ran = 'beamosInstalledClashTest';
  delete globalThis[ran];
  const source = `globalThis.${ran} = true;\nmodule.exports = { apiVersion: 1, create: () => ({}) };\n`;
  plugin(builtIn, 'hello', GOOD);
  installed(store, 'hello', source);
  fs.mkdirSync(path.join(builtIn, 'site', 'web'), { recursive: true });
  fs.writeFileSync(path.join(builtIn, 'site', 'web', 'index.html'), '<p>');
  installed(store, 'site', source);
  const found = loadInstalled(store, {}, builtIn);
  assert.deepEqual(found, [
    { name: 'hello', error: 'a built-in plugin has this name' },
    { name: 'site', error: 'a built-in plugin has this name' },
  ]);
  assert.equal(globalThis[ran], undefined);
  delete globalThis[ran];
}));

test('an installed directory with only a web half is absent from the result', () => withStore(async (store, builtIn) => {
  fs.mkdirSync(path.join(store, 'installed', 'web'), { recursive: true });
  fs.writeFileSync(path.join(store, 'installed', 'web', 'index.html'), '<p>');
  assert.deepEqual(loadInstalled(store, {}, builtIn), []);
}));

test('a store with no installed directory loads no plugins', () => withStore(async (store, builtIn) => {
  assert.deepEqual(loadInstalled(store, {}, builtIn), []);
}));

test('an installed plugin that is a symlink out of the store is refused before its code runs', () => withStore(async (store, builtIn, tmp) => {
  const ran = 'beamosInstalledEscapeTest';
  delete globalThis[ran];
  plugin(tmp, 'outside', `globalThis.${ran} = true;\n${GOOD}`);
  fs.mkdirSync(path.join(store, 'installed'));
  fs.symlinkSync(path.join(tmp, 'outside'), path.join(store, 'installed', 'hello'));
  assert.deepEqual(loadInstalled(store, {}, builtIn), [{ name: 'hello', error: 'a symlink leaves the plugin' }]);
  assert.equal(globalThis[ran], undefined);
}));

test('an installed plugin that links into another installed plugin is refused, and the other still loads', () => withStore(async (store, builtIn) => {
  const ran = 'beamosInstalledNeighbourTest';
  delete globalThis[ran];
  installed(store, 'other', GOOD);
  installed(store, 'hello', `globalThis.${ran} = true;\n${GOOD}`);
  fs.symlinkSync(path.join(store, 'installed', 'other'), path.join(store, 'installed', 'hello', 'lib'));
  const found = Object.fromEntries(loadInstalled(store, {}, builtIn).map(p => [p.name, p]));
  assert.deepEqual(found.hello, { name: 'hello', error: 'a symlink leaves the plugin' });
  assert.ok(found.other.instance);
  assert.equal(globalThis[ran], undefined);
  delete globalThis[ran];
}));

test('changed code runs on the next load, including a helper, and a helper moved to lib/index.js', () => withStore(async (store, builtIn) => {
  const reads = source => `module.exports = { apiVersion: 1, create: () => ({ value: ${source} }) };\n`;
  installed(store, 'hello', reads("require('./lib').value"));
  const dir = path.join(store, 'installed', 'hello');
  fs.writeFileSync(path.join(dir, 'lib.js'), 'exports.value = 1;\n');
  const valueOf = () => loadInstalled(store, {}, builtIn)[0].instance.value;
  assert.equal(valueOf(), 1);
  fs.writeFileSync(path.join(dir, 'lib.js'), 'exports.value = 2;\n');
  assert.equal(valueOf(), 2);
  fs.rmSync(path.join(dir, 'lib.js'));
  fs.mkdirSync(path.join(dir, 'lib'));
  fs.writeFileSync(path.join(dir, 'lib', 'index.js'), 'exports.value = 3;\n');
  assert.equal(valueOf(), 3);
  installed(store, 'hello', reads('4'));
  assert.equal(valueOf(), 4);
}));

test('describe shows the plugin path as relative and hides other absolute paths', () => {
  const dir = path.resolve('/srv/store/installed/hello');
  assert.equal(describe(dir, new Error(`Cannot find module '${path.join(dir, 'relay.cjs')}'`)), "Cannot find module 'relay.cjs'");
  assert.equal(describe(dir, new Error('ENOENT: no such file, open /etc/hosts')), 'ENOENT: no such file, open [path]');
  assert.equal(describe(dir, new Error('cannot open "/Users/a b/c.cjs" or \'file:///x y/z\'')), 'cannot open "[path]" or \'[path]\'');
});

test('describe hides Windows paths', () => {
  for (const [text, shown] of [
    ["open 'C:\\Users\\a b\\c.cjs'", "open '[path]'"], ['open C:\\Users\\a\\c.cjs failed', 'open [path] failed'],
    ['at file:///C:/Users/a/c.cjs', 'at [path]'], ['open d:/x.cjs', 'open [path]'], ['read "\\\\server\\share\\x"', 'read "[path]"'],
  ]) assert.equal(describe('/srv/hello', new Error(text)), shown);
});

test('describe leaves URLs and slashed words alone, keeps one line, and survives a message that throws', () => {
  const dir = '/srv/store/installed/hello';
  assert.equal(describe(dir, new Error('fetch https://h.example/x failed in relay/x.cjs and/or')), 'fetch https://h.example/x failed in relay/x.cjs and/or');
  assert.equal(describe(dir, new Error('first\nsecond')), 'first');
  assert.equal(describe(dir, new Error('a\u0007b\u2028c')), 'abc');
  assert.equal(describe(dir, { get message() { throw new Error('x'); } }), 'unknown error');
});

test('an instance that is refused after create() is closed, also when create() was async', () => withStore(async (store, builtIn) => {
  const closed = globalThis.beamosRefusedCloseTest = [];
  try {
    installed(store, 'a', 'module.exports = { apiVersion: 1, create: () => ({ routes: "nope", close: () => globalThis.beamosRefusedCloseTest.push("a") }) };\n');
    installed(store, 'b', 'module.exports = { apiVersion: 1, create: async () => ({ close: () => globalThis.beamosRefusedCloseTest.push("b") }) };\n');
    assert.deepEqual(loadInstalled(store, {}, builtIn).map(p => p.error), ['routes must be an array', 'create() must return an object']);
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(closed.sort(), ['a', 'b']);
  } finally {
    delete globalThis.beamosRefusedCloseTest;
  }
}));

test('describe gives a reason for an empty message and drops the query of a URL', () => {
  assert.equal(describe('/p', new Error()), 'unknown error');
  assert.equal(describe('/p', new Error('\nsecond line')), 'unknown error');
  assert.equal(describe('/p', new Error('fetch https://site.example/x?sig=abc#d failed')), 'fetch https://site.example/x failed');
});

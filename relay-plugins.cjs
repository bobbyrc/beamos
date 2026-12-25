const fs = require('node:fs');
const path = require('node:path');

const API_VERSION = 1;
const NAME = /^[a-z][a-z0-9-]{0,31}$/;
const METHODS = new Set(['GET', 'POST']);

// One line, naming the plugin; the name is quoted because a refused one can hold anything.
const problem = (name, reason) => new Error(`plugin ${JSON.stringify(name)}: ${String(reason).split('\n')[0]}`);

// Everything a plugin gets. Each member is documented in PLUGINS.md and used by a plugin; add none without both.
function createCore({ publicHttps = false } = {}) {
  const { checkUrl, createFetcher } = require('./relay-net.cjs');
  const { isMpegTs, LIMITS } = require('./relay-hls.cjs');
  const { SEGMENT_LIMIT } = require('./relay.cjs');
  const { passiveHls } = require('./relay-live.cjs');
  const { launchGuarded, countReply, watchVideo } = require('./relay-browser.cjs');
  const { findCandidates, relayCandidates, cancellable } = require('./relay-source.cjs');
  return Object.freeze({
    publicHttps, fetch: createFetcher(), checkUrl, isMpegTs, LIMITS, SEGMENT_LIMIT, passiveHls,
    playwright: () => require('playwright'), launchGuarded, countReply, watchVideo, findCandidates, relayCandidates, cancellable,
  });
}

const within = (root, p) => fs.realpathSync(p).startsWith(root + path.sep);

function checkLinks(root, dir, owner = 'the plugins directory') {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, entry.name);
    if (entry.isSymbolicLink()) {
      if (!within(root, p)) throw new Error(`a symlink leaves ${owner}`);
    } else if (entry.isDirectory()) checkLinks(root, p, owner);
  }
}

// shortcut: CommonJS only; code loaded with import() and a changed package.json stay cached until a restart, revisit if a plugin needs them
function forget(prefix) {
  const { _pathCache: pathCache } = require('node:module');
  for (const file of Object.keys(require.cache)) if (file.startsWith(prefix)) delete require.cache[file];
  module.children = module.children.filter(child => !child.filename?.startsWith(prefix));
  for (const key of Object.keys(pathCache)) if (String(pathCache[key]).startsWith(prefix)) delete pathCache[key];
}

// One line for a person: the plugin's own path is relative, other absolute paths and URL queries are hidden.
function describe(dir, error) {
  let text;
  try { text = String(error?.message ?? error); } catch { return 'unknown error'; }
  return text.split('\n')[0]
    .replaceAll(dir + path.sep, '')
    .replace(/(https?:\/\/[^\s'"`?#]*)[?#][^\s'"`]*/g, '$1')
    .replace(/(['"`])(?:[a-z]:[\\/]|\\\\)[^'"`]*\1/gi, '$1[path]$1') // Windows paths, before the rules for / take a part of them
    .replace(/(?:(?<!\w)[a-z]:[\\/]|\\\\)[^\s'"`]+/gi, '[path]')
    .replace(/(['"`])(?:file:\/\/)?\/(?!\/)[^'"`]*\1/g, '$1[path]$1')
    .replace(/(?:file:\/\/|(?<![\w.\/-]))\/(?!\/)[^\s'"`]+/g, '[path]')
    .replace(/[\p{C}\u2028\u2029]/gu, '') || 'unknown error';
}

function checkInstance(instance) {
  if (!instance || typeof instance !== 'object' || typeof instance.then === 'function') throw new Error('create() must return an object');
  for (const member of ['parseSource', 'open', 'resolveChoice', 'close']) {
    if (instance[member] !== undefined && typeof instance[member] !== 'function') throw new Error(`${member} must be a function`);
  }
  if ((instance.parseSource || instance.resolveChoice) && !instance.open) throw new Error('open is missing');
  if (instance.routes !== undefined && !Array.isArray(instance.routes)) throw new Error('routes must be an array');
}

function loadPlugin(root, name, core) {
  const file = path.join(root, name, 'relay.cjs');
  if (!fs.lstatSync(file, { throwIfNoEntry: false })) return null; // a plugin with only a web half
  const plugin = require(file);
  if (plugin?.apiVersion !== API_VERSION) throw new Error(`apiVersion must be ${API_VERSION}`);
  if (typeof plugin.create !== 'function') throw new Error('create is missing');
  const instance = plugin.create(core);
  try { checkInstance(instance); } catch (error) {
    // What create() started must stop, also when it was async; a rejected one must not be an unhandled rejection.
    Promise.resolve(instance).then(refused => refused?.close?.()).catch(() => {});
    throw error;
  }
  return { name, instance };
}

// Loads every plugin once, in name order. Fails closed: any problem throws one line naming the plugin.
function loadPlugins(dir, core) {
  let root;
  try { root = fs.realpathSync(dir); } catch (error) {
    if (error.code === 'ENOENT') return [];
    throw error;
  }
  const names = fs.readdirSync(root, { withFileTypes: true }).filter(entry => !entry.isFile()).map(entry => entry.name).sort(); // a stray file is not a plugin
  // A link may lead into another plugin's directory, so every name is checked before any code runs.
  for (const name of names) {
    if (!NAME.test(name)) throw problem(name, `the name must match ${NAME.source}`);
    try {
      const dir = path.join(root, name);
      if (!within(root, dir)) throw new Error('a symlink leaves the plugins directory');
      checkLinks(root, dir);
    } catch (error) { throw problem(name, error?.message ?? error); }
  }
  return names.map(name => {
    try { return loadPlugin(root, name, core); } catch (error) { throw problem(name, error?.message ?? error); }
  }).filter(Boolean);
}

const matches = (route, target) => (typeof route === 'string' ? route === target : route.test(target));
// Two patterns are compared by text only; the service matches its own routes first, so an overlap missed here still cannot shadow one.
const overlap = (a, b) => (typeof b === 'string' ? matches(a, b) : typeof a === 'string' ? b.test(a) : a.source === b.source);

// Installed plugins: one bad plugin is reported and skipped, never thrown, so the others still load.
function loadInstalled(store, core, builtInDir) {
  const root = path.join(fs.realpathSync(store), 'installed');
  forget(root + path.sep);
  let entries;
  try { entries = fs.readdirSync(root, { withFileTypes: true }); } catch (error) {
    if (error.code === 'ENOENT') return [];
    throw error;
  }
  const names = entries.filter(entry => !entry.isFile()).map(entry => entry.name).sort();
  const found = [];
  for (const name of names) {
    const dir = path.join(root, name);
    try {
      if (!fs.lstatSync(path.join(dir, 'relay.cjs'), { throwIfNoEntry: false })) continue; // a web-only plugin
      if (!NAME.test(name)) throw new Error(`the name must match ${NAME.source}`);
      const builtIn = fs.lstatSync(path.join(builtInDir, name), { throwIfNoEntry: false });
      if (builtIn && !builtIn.isFile()) throw new Error('a built-in plugin has this name');
      if (fs.realpathSync(dir) !== dir) throw new Error('a symlink leaves the plugin');
      checkLinks(dir, dir, 'the plugin');
      found.push(loadPlugin(root, name, core));
    } catch (error) { found.push({ name, error: describe(dir, error) }); }
  }
  return found;
}

// Flattens the plugins' routes and refuses bad ones, any that a core path covers, and duplicates.
function pluginRoutes(plugins, corePaths) {
  const routes = [];
  for (const { name, instance } of plugins) {
    for (const entry of instance.routes ?? []) {
      const { method, path: route, handler } = entry ?? {};
      const label = `route ${String(method)} ${String(route)}`;
      const pathOk = typeof route === 'string' ? route.startsWith('/') : route instanceof RegExp && !route.global && !route.sticky;
      if (!METHODS.has(method) || !pathOk || typeof handler !== 'function') throw problem(name, `bad ${label}`);
      if (corePaths.some(p => overlap(route, p))) throw problem(name, `${label} clashes with a core route`);
      const other = routes.find(r => r.method === method && overlap(route, r.path));
      if (other) throw problem(name, `${label} clashes with plugin ${JSON.stringify(other.name)}`);
      routes.push({ name, method, path: route, handler });
    }
  }
  return routes;
}

module.exports = { createCore, loadPlugins, loadInstalled, describe, pluginRoutes, matches };

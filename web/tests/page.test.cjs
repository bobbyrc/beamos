const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const STATIC = path.join(__dirname, '..', 'beamos_web', 'static');
// The policy the real server sends, so these tests run under it.
const CSP = fs.readFileSync(path.join(__dirname, '..', 'beamos_web', 'app.py'), 'utf8')
  .match(/^CSP = \(\n([\s\S]*?)^\)/m)[1].match(/"[^"]*"/g).map(part => part.slice(1, -1)).join('');
const SETTINGS_TAG = '<script src="/static/settings.js" defer></script>';
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const TYPES = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css' };

let browser;
before(async () => {
  browser = await chromium.launch({ headless: true });
});
after(async () => {
  await browser?.close();
});

// One plugin script at /plugins/demo/demo.js. Its body may call window.BW.registerSource.
function serve(plugin) {
  return async route => {
    const p = new URL(route.request().url()).pathname;
    const json = (status, body) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
    if (p === '/') {
      let html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
      // As the server does: plugin scripts go after the device files, just before settings.js.
      if (plugin) html = html.replace(SETTINGS_TAG, '<script src="/plugins/demo/demo.js" defer></script>\n  ' + SETTINGS_TAG);
      return route.fulfill({ status: 200, contentType: 'text/html', headers: { 'Content-Security-Policy': CSP }, body: html });
    }
    if (p.startsWith('/static/')) {
      const file = path.join(STATIC, p.slice('/static/'.length));
      if (!fs.existsSync(file) || !fs.statSync(file).isFile()) return json(404, { error: 'not_found' });
      return route.fulfill({ status: 200, contentType: TYPES[path.extname(file)] || 'application/octet-stream', body: fs.readFileSync(file) });
    }
    if (p === '/plugins/demo/demo.js' && plugin) {
      if (plugin.delayMs) await sleep(plugin.delayMs);
      return route.fulfill({ status: 200, contentType: 'application/javascript', body: plugin.script });
    }
    if (p === '/api/session') return json(200, { authenticated: true, csrfToken: 'x', tvs: [{ id: 'a', name: 'Den', kind: 'appletv' }], canSave: false });
    if (p === '/api/status') return json(200, { cast: { phase: 'idle' }, relay: { reachable: true, state: 'idle', streamId: null, error: null } });
    return json(404, { error: 'not_found' });
  };
}

// Opens the page at the given width and waits until it has signed in and shows Ready.
async function open({ plugin = null, width = 1280 } = {}) {
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  const page = await context.newPage();
  await page.route('http://beamos.test/**', serve(plugin));
  await page.goto('http://beamos.test/');
  await page.waitForFunction(() => document.getElementById('status-title')?.textContent === 'Ready');
  return { page, context };
}

async function withPage(opts, fn) {
  const { page, context } = await open(opts);
  try {
    await fn(page);
  } finally {
    await context.close();
  }
}

// Registers one source whose content is a visible side note and main note.
function sourceScript(id, { readyHint, label = id } = {}) {
  const hint = readyHint === undefined ? '' : `, readyHint: ${JSON.stringify(readyHint)}`;
  return `window.BW.registerSource({ id: ${JSON.stringify(id)}, label: ${JSON.stringify(label)}${hint}, mount: function (side, main) {
    var a = document.createElement("p"); a.id = ${JSON.stringify(id + '-side')}; a.textContent = "Side"; side.appendChild(a);
    var b = document.createElement("p"); b.id = ${JSON.stringify(id + '-main')}; b.textContent = "Main"; main.appendChild(b);
  } });`;
}

const detail = page => page.locator('#status-detail').textContent();

describe('no source', () => {
  test('shows the link form only, with the paste prompt', () => withPage({}, async page => {
    assert.equal(await detail(page), 'Paste a stream link.');
    assert.equal(await page.locator('#mode-switch').isVisible(), false);
    assert.equal(await page.locator('#source-main').isVisible(), false);
    assert.equal(await page.locator('#link-form').isVisible(), true);
    const box = await page.locator('.watch').boundingBox();
    assert.ok(box.width <= 640, `watch is ${box.width} px wide`);
    assert.ok(Math.abs(box.x + box.width / 2 - 640) < 2, 'watch is centred');
  }));

  test('link form is visible on a phone', () => withPage({ width: 390 }, async page => {
    assert.equal(await page.locator('#link-form').isVisible(), true);
  }));
});

describe('one source', () => {
  const plugin = { script: sourceScript('demo', { readyHint: 'Pick a film' }) };

  test('uses the hint in the prompt', () => withPage({ plugin }, async page => {
    assert.equal(await detail(page), 'Pick a film or paste a stream link.');
  }));

  test('phone: the source is the default and the link form is hidden until chosen', () => withPage({ plugin, width: 390 }, async page => {
    assert.equal(await page.locator('#mode-demo').isChecked(), true);
    assert.equal(await page.locator('#demo-side').isVisible(), true);
    assert.equal(await page.locator('#demo-main').isVisible(), true);
    assert.equal(await page.locator('#link-form').isVisible(), false);
    await page.locator('label[for="mode-link"]').click();
    assert.equal(await page.locator('#demo-side').isVisible(), false);
    assert.equal(await page.locator('#demo-main').isVisible(), false);
    assert.equal(await page.locator('#link-form').isVisible(), true);
  }));

  test('laptop: the source and the link form all show, and no switch', () => withPage({ plugin, width: 1280 }, async page => {
    assert.equal(await page.locator('#demo-side').isVisible(), true);
    assert.equal(await page.locator('#demo-main').isVisible(), true);
    assert.equal(await page.locator('#link-form').isVisible(), true);
    assert.equal(await page.locator('#mode-switch').isVisible(), false);
  }));
});

describe('readyHint values', () => {
  for (const [name, hint] of [['missing', undefined], ['empty', ''], ['not a string', 5]]) {
    test(`${name} falls back to the default prompt`, () => withPage({ plugin: { script: sourceScript('demo', { readyHint: hint }) } }, async page => {
      assert.equal(await detail(page), 'Paste a stream link.');
    }));
  }

  test('markup in a hint is shown as text', () => withPage({ plugin: { script: sourceScript('demo', { readyHint: '<b>x</b>' }) } }, async page => {
    assert.equal(await detail(page), '<b>x</b> or paste a stream link.');
    assert.equal(await page.locator('#status-detail b').count(), 0);
  }));
});

describe('two or more sources', () => {
  test('the first hint given is used, and the first registered source is the default', () => withPage({
    plugin: { script: [sourceScript('one'), sourceScript('two', { readyHint: 'Pick a show' }), sourceScript('three', { readyHint: 'Pick a song' })].join('\n') },
  }, async page => {
    assert.equal(await detail(page), 'Pick a show or paste a stream link.');
    assert.equal(await page.locator('#mode-one').isChecked(), true);
  }));
});

describe('bad registrations', () => {
  test('bad ids and a throwing mount add nothing and throw', () => withPage({
    plugin: {
      script: `
        window.errs = [];
        var ok = function () {};
        function attempt(src) { try { window.BW.registerSource(src); } catch (e) { window.errs.push(e.message); } }
        attempt({ id: "link", label: "x", mount: function () {} });
        attempt({ label: "x", mount: function () {} });
        attempt({ id: "Bad", label: "x", mount: function () {} });
        attempt({ id: "dup", label: "x", mount: ok });
        attempt({ id: "dup", label: "x", mount: ok });
        attempt({ id: "throws", label: "x", mount: function () { throw new Error("boom"); } });
      `,
    },
  }, async page => {
    assert.equal(await page.evaluate(() => window.errs.length), 5);
    assert.equal(await page.locator('#mode-throws').count(), 0);
    assert.equal(await page.locator('#mode-switch input[type=radio]').count(), 2);
    await page.locator('#url').fill('https://example.test/a');
    assert.equal(await page.locator('#url').inputValue(), 'https://example.test/a');
  }));
});

describe('timing', () => {
  test('a source registered by a slow plugin still receives bw:signedin', () => withPage({
    plugin: {
      delayMs: 500,
      script: `
        document.addEventListener("bw:signedin", function () { window.gotSignedin = true; });
        ${sourceScript('slow', { readyHint: 'Pick a film' })}
      `,
    },
  }, async page => {
    await page.waitForFunction(() => window.gotSignedin === true, null, { timeout: 2000 });
    assert.equal(await page.locator('#mode-slow').isChecked(), true);
  }));
});

describe('device files', () => {
  test('the four kinds register in order, each with its label, icon, playing text, setup and symbol', () => withPage({}, async page => {
    const devices = await page.evaluate(() => window.BW.devices.map(d => ({
      kind: d.kind, label: d.label, icon: d.icon, playing: d.playing, setup: typeof d.setup,
      symbol: document.getElementById('i-' + d.icon) !== null
    })));
    assert.deepEqual(devices.map(d => d.kind), ['appletv', 'roku', 'chromecast', 'firetv']);
    for (const d of devices) {
      for (const key of ['label', 'icon', 'playing']) {
        assert.equal(typeof d[key], 'string', `${d.kind} ${key}`);
        assert.ok(d[key].length > 0, `${d.kind} ${key}`);
      }
      assert.equal(d.setup, 'function', d.kind);
      assert.equal(d.symbol, true, d.kind);
    }
  }));
});

describe('brand', () => {
  test('the brand fonts load from Beamos itself, with no other origin and no CSP message', async () => {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    const origins = new Set();
    const messages = [];
    page.on('request', request => origins.add(new URL(request.url()).origin));
    page.on('console', message => messages.push(message.text()));
    await page.route('http://beamos.test/**', serve(null));
    try {
      await page.goto('http://beamos.test/');
      await page.waitForFunction(() => document.getElementById('status-title')?.textContent === 'Ready');
      await page.evaluate(() => document.fonts.ready);
      assert.equal(await page.evaluate(() => document.fonts.check('400 16px Inter')), true);
      assert.equal(await page.evaluate(() => document.fonts.check('800 18px Montserrat')), true);
      const faces = await page.evaluate(() => [...document.fonts].map(f => f.family + ' ' + f.status));
      assert.ok(faces.includes('Inter loaded') && faces.includes('Montserrat loaded'), faces.join(', '));
      assert.deepEqual([...origins], ['http://beamos.test']);
      assert.equal(messages.some(text => text.includes('Content Security Policy')), false);
    } finally {
      await context.close();
    }
  });

  test('at 320 and 390 wide the header fits the screen', async () => {
    for (const width of [320, 390]) {
      await withPage({ width }, async page => {
        assert.equal(await page.locator('.app-header').isVisible(), true, `${width} header`);
        const scroll = await page.evaluate(() => document.documentElement.scrollWidth);
        assert.ok(scroll <= width, `${width}: scrollWidth ${scroll}`);
      });
    }
  });
});

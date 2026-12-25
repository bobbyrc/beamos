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
function serve(plugin, tvs = [{ id: 'a', name: 'Den', kind: 'appletv' }]) {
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
    if (p === '/api/session') return json(200, { authenticated: true, csrfToken: 'x', tvs, canSave: false });
    if (p === '/api/status') return json(200, { cast: { phase: 'idle' }, relay: { reachable: true, state: 'idle', streamId: null, error: null } });
    return json(404, { error: 'not_found' });
  };
}

// Opens the page at the given width and address and waits until it has signed in and shows Ready.
// init runs in the page before its own scripts; saved is the last tab stored by an earlier visit.
async function open({ plugin = null, tvs, width = 1280, hash = '', init, saved } = {}) {
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  const page = await context.newPage();
  if (init) await page.addInitScript(init);
  if (saved !== undefined) {
    await page.addInitScript(id => { if (!localStorage.length) localStorage.setItem('beamos.watchTab', id); }, saved);
  }
  await page.route('http://beamos.test/**', serve(plugin, tvs));
  await page.goto('http://beamos.test/' + hash);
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

const TABS = '#watch-tabs a';
const HEADING = 'h2:text-is("Choose what to cast")';
const tab = (page, id) => page.locator(`${TABS}[href="#/watch/${id}"]`);
const hashOf = page => page.evaluate(() => location.hash);
const stored = page => page.evaluate(() => localStorage.getItem('beamos.watchTab'));
const atTab = (page, id) => page.waitForFunction(h => location.hash === h
  && document.querySelector('#watch-tabs [aria-current="page"]')?.getAttribute('href') === h, '#/watch/' + id);

// Exactly one tab is current and only its panel shows. Every source here came from sourceScript.
async function assertOnly(page, id) {
  await atTab(page, id);
  assert.equal(await page.locator(`${TABS}[aria-current]`).count(), 1);
  const hrefs = await page.locator(TABS).evaluateAll(links => links.map(a => a.getAttribute('href').slice('#/watch/'.length)));
  for (const other of hrefs) {
    const parts = other === 'link' ? ['#link-form'] : [`#${other}-side`, `#${other}-main`];
    for (const part of parts) assert.equal(await page.locator(part).isVisible(), other === id, `${part} on ${id}`);
  }
}

const detail = page => page.locator('#status-detail').textContent();

test('the steps of a starting cast only move forward', () => withPage({}, async page => {
  let phase, state = 'starting', screen = null;
  await page.route('http://beamos.test/api/status', route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
    cast: { phase, tv: { id: 'a', name: 'Den', kind: 'appletv' }, streamId: 's1', error: null, waitedSeconds: 0, screen },
    relay: { reachable: true, state, streamId: 's1', error: null } }) }));
  // The order the server goes through them: the stream is asked for first, then the TV is checked and woken meanwhile, and
  // its player is opened with the starting screen.
  for (const [next, title, step] of [['starting_stream', 'Starting stream', 0], ['checking_tv', 'Checking Den', 0], ['waking_tv', 'Waking Den', 0],
    ['launching', 'Opening the player on Den', 0], ['waiting_for_stream', 'Waiting for the stream', 1], ['launching', 'Starting playback on Den', 2]]) {
    phase = next;
    if (title === 'Starting playback on Den') state = 'ready';
    await page.waitForFunction(t => document.getElementById('status-title').textContent.startsWith(t), title);
    const steps = await page.locator('li.step').evaluateAll(items => items.map(li => li.classList.contains('is-done') ? 'done' : li.classList.contains('is-current') ? 'current' : ''));
    assert.deepEqual(steps, [0, 1, 2].map(i => i < step ? 'done' : i === step ? 'current' : ''), next);
  }
  [phase, screen] = ['playing', 'reconnecting'];
  await page.waitForFunction(() => /Reconnecting…$/.test(document.getElementById('status-detail').textContent));
}));

describe('no source', () => {
  test('shows the link form only, with the paste prompt', () => withPage({}, async page => {
    assert.equal(await detail(page), 'Paste a stream link.');
    assert.equal(await page.locator('#watch-tabs').isVisible(), false);
    assert.equal(await page.locator(HEADING).isVisible(), false);
    assert.equal(await hashOf(page), '#/');
    assert.equal(await page.locator('#link-form').isVisible(), true);
    const box = await page.locator('.watch').boundingBox();
    assert.ok(box.width <= 640, `watch is ${box.width} px wide`);
    assert.ok(Math.abs(box.x + box.width / 2 - 640) < 2, 'watch is centred');
  }));

  test('link form is visible on a phone', () => withPage({ width: 390 }, async page => {
    assert.equal(await page.locator('#link-form').isVisible(), true);
  }));

  test('a tab address goes to #/, and the stored tab of a missing plugin is kept', () => withPage({ hash: '#/watch/demo', saved: 'demo' }, async page => {
    assert.equal(await hashOf(page), '#/');
    assert.equal(await page.locator('#link-form').isVisible(), true);
    assert.equal(await stored(page), 'demo');
  }));
});

describe('one source', () => {
  const plugin = { script: sourceScript('demo', { readyHint: 'Pick a film' }) };

  test('uses the hint in the prompt', () => withPage({ plugin }, async page => {
    assert.equal(await detail(page), 'Pick a film or paste a stream link.');
  }));

  for (const width of [390, 1280]) {
    test(`${width}: the source is the default tab, and only the selected tab shows`, () => withPage({ plugin, width }, async page => {
      assert.deepEqual(await page.locator(TABS).allTextContents(), ['Stream link', 'demo']);
      await assertOnly(page, 'demo');
      await tab(page, 'link').click();
      await assertOnly(page, 'link');
    }));
  }

  for (const width of [320, 1280]) {
    test(`${width}: the heading names the tabs and is closer to them than to the TV control`, () => withPage({
      plugin, width, tvs: [{ id: 'a', name: 'Den', kind: 'appletv' }, { id: 'b', name: 'Office', kind: 'roku' }],
    }, async page => {
      assert.equal(await page.locator(HEADING).isVisible(), true);
      assert.equal(await page.getByRole('navigation', { name: 'Choose what to cast', exact: true }).locator('a').count(), 2);
      const [control, heading, tabs] = await Promise.all(['#tv-target', HEADING, '#watch-tabs'].map(s => page.locator(s).boundingBox()));
      const above = heading.y - (control.y + control.height);
      const below = tabs.y - (heading.y + heading.height);
      assert.ok(below >= 0 && below < above, `${above} px above, ${below} px below`);
    }));
  }

  test('side comes before main, both as wide as the panel, and an empty side leaves no gap', () => withPage({
    plugin: { script: sourceScript('demo') + `
      window.BW.registerSource({ id: "bare", label: "Bare", mount: function (side, main) { main.id = "bare-main"; main.textContent = "Main"; } });` },
  }, async page => {
    const boxes = await page.evaluate(() => {
      const box = node => { const r = node.getBoundingClientRect(); return { top: r.top, bottom: r.bottom, width: r.width }; };
      const side = document.querySelector('.pane-side:has(#demo-side)');
      const main = document.querySelector('.pane-main:has(#demo-main)');
      return { side: box(side), main: box(main), panel: box(side.parentNode), same: side.parentNode === main.parentNode };
    });
    assert.equal(boxes.same, true);
    assert.ok(boxes.side.bottom <= boxes.main.top);
    assert.equal(boxes.side.width, boxes.panel.width);
    assert.equal(boxes.main.width, boxes.panel.width);
    await tab(page, 'bare').click();
    await atTab(page, 'bare');
    assert.equal(await page.evaluate(() => {
      const main = document.getElementById('bare-main');
      return main.getBoundingClientRect().top - main.parentNode.getBoundingClientRect().top;
    }), 0);
  }));

  test('no scroll container around a panel, so a plugin can use position: sticky', async () => {
    for (const width of [390, 1280]) {
      await withPage({ plugin, width }, async page => {
        const bad = await page.evaluate(() => {
          const found = [];
          for (let n = document.querySelector('.pane-main'); n; n = n.parentElement) {
            const style = getComputedStyle(n);
            if (style.overflowX !== 'visible' || style.overflowY !== 'visible') found.push(n.className || n.tagName);
          }
          return found;
        });
        assert.deepEqual(bad, [], `${width}`);
      });
    }
  });

  test('Cast is the primary button at every width', async () => {
    for (const width of [390, 1280]) {
      await withPage({ plugin, width, hash: '#/watch/link' }, async page => {
        const colours = await page.evaluate(() => {
          const probe = document.body.appendChild(document.createElement('button'));
          probe.className = 'btn btn-primary';
          return [getComputedStyle(document.getElementById('link-cast')).backgroundColor, getComputedStyle(probe).backgroundColor];
        });
        assert.equal(colours[0], colours[1], `${width}`);
      });
    }
  });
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
    assert.deepEqual(await page.locator(TABS).allTextContents(), ['Stream link', 'one', 'two', 'three']);
    await assertOnly(page, 'one');
  }));

  const labels = ['Films from the shared family library', 'Public lectures and long talks', 'Radio', 'Home videos from every summer, 1998 to 2026'];
  const plugin = { script: labels.map((label, i) => sourceScript('s' + i, { label })).join('\n') };

  test('1280: only the selected tab shows, and long labels stay inside the sidebar', () => withPage({ plugin }, async page => {
    for (const id of ['s3', 'link', 's1']) {
      await tab(page, id).click();
      await assertOnly(page, id);
    }
    assert.ok(await page.evaluate(() => {
      const nav = document.getElementById('watch-tabs');
      return nav.scrollWidth <= nav.clientWidth && document.documentElement.scrollWidth <= innerWidth;
    }));
  }));

  test('1280: the other tabs look like buttons, and selecting a tab moves no box and no text', () => withPage({ plugin }, async page => {
    const places = () => page.locator(TABS).evaluateAll(links => links.map(a => {
      const text = document.createRange();
      text.selectNodeContents(a);
      return [a.getBoundingClientRect(), ...text.getClientRects()].map(r => [r.x, r.y, r.width, r.height]);
    }));
    await assertOnly(page, 's0');
    const first = await places();
    assert.ok(first.some(rects => rects.length > 2), 'one label wraps');
    for (const id of ['link', 's1', 's2', 's3', 's0']) {
      await tab(page, id).click();
      await assertOnly(page, id);
      assert.deepEqual(await places(), first, id);
      const others = await page.locator(`${TABS}:not([aria-current]):not(:hover)`).evaluateAll(links => {
        const probe = document.body.appendChild(document.createElement('button'));
        probe.className = 'btn btn-secondary';
        const look = node => { const s = getComputedStyle(node); return [s.borderTopWidth, s.borderLeftWidth, s.borderTopColor, s.backgroundColor]; };
        const wanted = look(probe);
        probe.remove();
        return links.map(a => [look(a), wanted]);
      });
      assert.equal(others.length, labels.length);
      for (const [look, wanted] of others) assert.deepEqual(look, wanted, id);
    }
  }));

  for (const width of [320, 390]) {
    test(`${width}: one row that scrolls inside itself and keeps the selected tab in view`, () => withPage({ plugin, width }, async page => {
      for (const id of ['s3', 'link', 's1']) {
        // By address, so that the click's own scrolling does not hide a missing one.
        await page.evaluate(h => { location.hash = h; }, '#/watch/' + id);
        await assertOnly(page, id);
        const seen = await page.evaluate(() => {
          const nav = document.getElementById('watch-tabs');
          const links = [...nav.children].map(a => a.getBoundingClientRect());
          const row = nav.getBoundingClientRect();
          const now = nav.querySelector('[aria-current]').getBoundingClientRect();
          return {
            rows: new Set(links.map(r => r.top)).size, scrolls: nav.scrollWidth > nav.clientWidth,
            page: document.documentElement.scrollWidth, start: now.left >= row.left - 1 && now.left < row.right,
            end: now.right <= row.right + 1 || now.width > row.width,
          };
        });
        assert.deepEqual(seen, { rows: 1, scrolls: true, page: width, start: true, end: true }, id);
      }
      await page.locator(TABS).last().focus();
      for (let i = labels.length; i > 0; i--) {
        await page.keyboard.press('Shift+Tab');
        assert.equal(await page.evaluate(() => document.activeElement.getAttribute('href')), '#/watch/' + ['link', 's0', 's1', 's2'][i - 1]);
        const [left, right, row] = await page.evaluate(() => {
          const now = document.activeElement.getBoundingClientRect();
          return [now.left, now.right, document.getElementById('watch-tabs').getBoundingClientRect()];
        });
        assert.ok(left >= row.left - 1 && (right <= row.right + 1 || right - left > row.width), `focused tab ${i - 1} at ${left}-${right}`);
      }
    }));
  }
});

describe('tab addresses', () => {
  const plugin = { script: [sourceScript('one'), sourceScript('two')].join('\n') };

  test('address, Back, Forward and reload', () => withPage({ plugin, hash: '#/watch/two' }, async page => {
    await assertOnly(page, 'two');
    await tab(page, 'link').click();
    await assertOnly(page, 'link');
    await tab(page, 'one').click();
    await assertOnly(page, 'one');
    await page.goBack();
    await assertOnly(page, 'link');
    await page.goBack();
    await assertOnly(page, 'two');
    await page.goForward();
    await assertOnly(page, 'link');
    await page.reload();
    await assertOnly(page, 'link');
  }));

  test('#/ opens the last tab used, and replaces the address so Back is not trapped', () => withPage({ plugin, saved: 'two' }, async page => {
    await assertOnly(page, 'two');
    await page.locator('#nav-settings').click();
    await page.waitForFunction(() => !document.getElementById('settings-view').hidden);
    assert.equal(await page.locator('#nav-watch').getAttribute('aria-current'), null);
    await page.locator('#nav-watch').click();
    await assertOnly(page, 'two');
    assert.equal(await page.locator('#nav-watch').getAttribute('href'), '#/');
    assert.equal(await page.locator('#nav-watch').getAttribute('aria-current'), 'page');
    assert.equal(await page.evaluate(() => document.activeElement.textContent), 'Watch', 'a change of view moves focus');
    await page.goBack();
    await page.waitForFunction(() => location.hash === '#/settings');
    await page.goBack();
    await assertOnly(page, 'two');
  }));

  test('opening a tab stores only its id', () => withPage({ plugin }, async page => {
    await tab(page, 'link').click();
    await assertOnly(page, 'link');
    assert.equal(await stored(page), 'link');
    assert.equal(await page.evaluate(() => localStorage.length), 1);
  }));

  test('the header link on Watch keeps the tab and adds no history', () => withPage({ plugin, hash: '#/watch/two' }, async page => {
    const before = await page.evaluate(() => history.length);
    await page.locator('#nav-watch').click();
    await assertOnly(page, 'two');
    assert.equal(await page.evaluate(() => history.length), before);
  }));

  test('a stored tab that is not registered opens the first source', () => withPage({ plugin, saved: 'gone' }, async page => {
    await assertOnly(page, 'one');
  }));

  test('an unknown tab address opens the last tab, else the first source', async () => {
    await withPage({ plugin, hash: '#/watch/nope', saved: 'link' }, page => assertOnly(page, 'link'));
    await withPage({ plugin, hash: '#/watch/nope' }, page => assertOnly(page, 'one'));
  });

  test('blocked storage: the page works, and the tab lasts for the visit', () => withPage({
    plugin, init: () => Object.defineProperty(window, 'localStorage', { get() { throw new DOMException('no', 'SecurityError'); } }),
  }, async page => {
    await assertOnly(page, 'one');
    await tab(page, 'two').click();
    await assertOnly(page, 'two');
    await page.locator('#nav-settings').click();
    await page.waitForFunction(() => !document.getElementById('settings-view').hidden);
    await page.locator('#nav-watch').click();
    await assertOnly(page, 'two');
  }));

  test('signing in keeps a bookmarked tab and drops any other address', async () => {
    for (const [hash, kept] of [['#/watch/two', '#/watch/two'], ['#/settings', '#/']]) {
      await withPage({ plugin, hash }, async page => {
        await page.evaluate(() => window.BW.unauthorized());
        assert.equal(await hashOf(page), kept);
      });
    }
  });
});

describe('switching tabs', () => {
  const plugin = { script: `
    window.views = [];
    document.addEventListener("bw:view", function (e) { window.views.push(e.detail); });
    ${sourceScript('one')}
    window.BW.registerSource({ id: "two", label: "two", mount: function (side) {
      var i = document.createElement("input"); i.id = "two-side"; i.type = "text"; side.appendChild(i);
    } });` };

  test('typed text survives, and bw:view names the tab', () => withPage({ plugin }, async page => {
    await tab(page, 'link').click();
    await page.locator('#url').fill('https://example.test/a');
    await tab(page, 'two').click();
    await page.locator('#two-side').fill('abc');
    await tab(page, 'link').click();
    assert.equal(await page.locator('#url').inputValue(), 'https://example.test/a');
    await tab(page, 'two').click();
    assert.equal(await page.locator('#two-side').inputValue(), 'abc');
    await page.locator('#nav-settings').click();
    await page.waitForFunction(() => window.views.length === 6);
    assert.deepEqual(await page.evaluate(() => window.views), [
      ...['one', 'link', 'two', 'link', 'two'].map(id => ({ view: 'watch', tab: id })), { view: 'settings' }]);
  }));

  test('focus stays on the tab link, and Back never leaves it in a hidden panel', () => withPage({ plugin, hash: '#/watch/link' }, async page => {
    const focused = () => page.evaluate(() => document.activeElement.getAttribute('href'));
    await tab(page, 'two').focus();
    await page.keyboard.press('Enter');
    await atTab(page, 'two');
    assert.equal(await focused(), '#/watch/two');
    await page.locator('#two-side').focus();
    await page.goBack();
    await atTab(page, 'link');
    assert.equal(await focused(), '#/watch/link');
  }));

  test('a tab opened from far down a long one starts at its top', () => withPage({
    plugin: { script: ['one', 'two'].map(id => sourceScript(id) + `
      document.addEventListener("bw:signedin", function () { document.getElementById("${id}-main").style.height = "4000px"; });`).join('\n') },
  }, async page => {
    await page.evaluate(() => scrollTo(0, 3000));
    await tab(page, 'two').click();
    await atTab(page, 'two');
    const top = await page.evaluate(() => document.getElementById('two-side').getBoundingClientRect().top);
    assert.ok(top > 56 && top < 200, `two starts at ${top}`);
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
    assert.deepEqual(await page.locator(TABS).evaluateAll(links => links.map(a => a.getAttribute('href'))), ['#/watch/link', '#/watch/dup']);
    await tab(page, 'link').click();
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
    await assertOnly(page, 'slow');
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

  const kinds = { appletv: 'Apple TV', chromecast: 'Chromecast', firetv: 'Fire TV', roku: 'Roku', other: 'TV' };
  const tvs = Object.keys(kinds).map(kind => ({ id: kind, name: 'My ' + kind, kind }));

  test('each kind shows its own icon beside its words, and an unknown kind shows the plain TV', () => withPage({ tvs }, async page => {
    for (const [kind, words] of Object.entries(kinds)) {
      const icon = '#i-' + (kind === 'other' ? 'tv' : kind);
      await page.locator('#tv-target-button').click();
      const option = page.locator(`#picker-list [data-id="${kind}"]`);
      assert.equal(await option.locator('.tv-kind-icon use').getAttribute('href'), icon, kind);
      assert.equal(await option.locator('.tv-kind-icon').getAttribute('aria-hidden'), 'true', kind);
      assert.equal((await option.locator('.tv-kind').textContent()).split(' \u00b7 ')[0], words);
      await option.click();
      assert.equal(await page.locator('#tv-target-icon').getAttribute('href'), icon, kind);
      assert.equal(await page.locator('#tv-target-kind').textContent(), words);
    }
    assert.deepEqual(await page.locator('.kind-option .tv-kind-icon use').evaluateAll(uses => uses.map(u => u.getAttribute('href'))),
      ['#i-appletv', '#i-chromecast', '#i-firetv', '#i-roku']);
  }));

  test('the TV list in Settings shows the same icons beside the same words', () => withPage({ tvs }, async page => {
    await page.route('http://beamos.test/api/tvs', route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ tvs }) }));
    await page.locator('#nav-settings').click();
    for (const [kind, words] of Object.entries(kinds)) {
      const host = page.locator(`#tv-list [data-id="${kind}"] .tv-host`);
      assert.equal(await host.textContent(), words);
      assert.equal(await host.locator('use').getAttribute('href'), '#i-' + (kind === 'other' ? 'tv' : kind), kind);
      assert.equal(await host.locator('svg').getAttribute('aria-hidden'), 'true', kind);
    }
  }));

  test('every kind icon is as wide as the others, so the names line up', () => withPage({ tvs }, async page => {
    await page.locator('#tv-target-button').click();
    const lefts = await page.locator('.picker-option-name').evaluateAll(names => names.map(n => n.getBoundingClientRect().left));
    assert.equal(lefts.length, tvs.length);
    assert.equal(new Set(lefts).size, 1, lefts.join(', '));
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

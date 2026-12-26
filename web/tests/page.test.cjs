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
async function open({ plugin = null, tvs, width = 1280, hash = '', init, saved, before } = {}) {
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  const page = await context.newPage();
  if (init) await page.addInitScript(init);
  if (saved !== undefined) {
    await page.addInitScript(id => { if (!localStorage.length) localStorage.setItem('beamos.watchTab', id); }, saved);
  }
  await page.route('http://beamos.test/**', serve(plugin, tvs));
  if (before) await before(page); // a later route wins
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

test('a status reply that says nothing new rewrites no text and no class', () => withPage({}, async page => {
  const reply = () => page.waitForResponse('http://beamos.test/api/status');
  await reply();
  await page.evaluate(() => {
    window.changes = [];
    new MutationObserver(list => list.forEach(m => window.changes.push(`${m.type} ${m.target.id} ${m.attributeName || ''}`)))
      .observe(document.body, { subtree: true, childList: true, characterData: true, attributeFilter: ['class'] });
  });
  await reply();
  await reply();
  await sleep(200);
  assert.deepEqual(await page.evaluate(() => window.changes), []);
}));

test('no TVs: Watch says to add one, and Cast says so too', async () => {
  const context = await browser.newContext();
  try {
    const page = await context.newPage();
    await page.route('http://beamos.test/**', serve(null, []));
    await page.route('http://beamos.test/api/session', route => route.fulfill({ status: 200, contentType: 'application/json',
      body: JSON.stringify({ authenticated: true, csrfToken: 'x', tvs: [], canSave: true, allowNoTvs: true }) }));
    await page.goto('http://beamos.test/');
    await page.waitForFunction(() => document.getElementById('status-title')?.textContent === 'Add your TV');
    assert.match(await detail(page), /Settings/);
    await page.fill('#url', 'https://example.com/show');
    await page.click('#link-cast');
    assert.equal(await page.locator('#link-error').textContent(), 'Add a TV in Settings first.');
  } finally {
    await context.close();
  }
});

test('a notice of the app shows until it is gone', () => withPage({}, async page => {
  let notice = '<b>Downloading</b>: 30%.';
  await page.route('http://beamos.test/api/status', route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
    cast: { phase: 'idle' }, relay: { reachable: true, state: 'idle', streamId: null, error: null }, notice }) }));
  await page.waitForSelector('#app-notice', { state: 'visible' });
  assert.equal(await page.locator('#app-notice').textContent(), notice);
  notice = undefined;
  await page.waitForSelector('#app-notice', { state: 'hidden' });
}));

// What a screen reader adds to the name of the Reload button.
async function describes(page) {
  const cdp = await page.context().newCDPSession(page);
  const { root } = await cdp.send('DOM.getDocument');
  const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: '#updated-reload' });
  const { nodes } = await cdp.send('Accessibility.getPartialAXTree', { nodeId, fetchRelatives: false });
  return nodes[0].description?.value || '';
}

test('a tab from before an update says so, once, and Reload loads the new page', async () => {
  let served = 'old', now = 'old';
  const page = async (page) => {
    await page.route('http://beamos.test/', route => route.fulfill({ status: 200, contentType: 'text/html', headers: { 'Content-Security-Policy': CSP },
      body: fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8').replace('<html ', `<html data-page="${served}" `) }));
    await page.route('http://beamos.test/api/status', route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
      cast: { phase: 'idle' }, relay: { reachable: true, state: 'idle', streamId: null, error: null }, page: now }) }));
  };
  await withPage({ before: page }, async page => {
    const polls = async n => { for (let i = 0; i < n; i++) await page.waitForResponse('http://beamos.test/api/status'); };
    const notice = page.locator('#updated');
    await polls(1);
    assert.equal(await notice.isVisible(), false);
    now = undefined; // an older server, after a rollback
    await polls(1);
    assert.equal(await notice.isVisible(), false);
    await page.evaluate(() => {
      window.read = [];
      new MutationObserver(() => window.read.push(document.getElementById('updated-text').textContent)).observe(document.getElementById('updated-text'), { childList: true, characterData: true, subtree: true });
    });
    await page.locator('#url').focus();
    now = 'new';
    await notice.waitFor();
    await polls(2);
    assert.deepEqual(await page.evaluate(() => window.read), ['Beamos was updated.']);
    assert.equal(await describes(page), '');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'url');
    await page.locator('#nav-settings').click();
    assert.equal(await notice.isVisible(), true);
    served = 'new';
    await page.locator('#updated-reload').click();
    await page.waitForFunction(() => document.documentElement.dataset.page === 'new');
    await polls(1);
    assert.equal(await notice.isVisible(), false);
    assert.equal(new URL(page.url()).hash, '#/settings');
  });
});

test('Updates in Settings: only in the app, plain text, and only the three wishes', async () => {
  const context = await browser.newContext();
  try {
    const page = await context.newPage();
    const asked = [];
    let app = true;
    let view = { installed: '1.0.0', auto: true, lastCheck: 1798178216, phase: 'available', percent: 0, error: '', version: '1.1.0', notes: '- <b>Faster</b>' };
    const json = (route, status, body) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
    await page.route('http://beamos.test/**', serve(null));
    await page.route('http://beamos.test/api/session', route => json(route, 200, { authenticated: true, csrfToken: 'x', tvs: [], canSave: true, app }));
    await page.route('http://beamos.test/api/app/update**', route => json(route, 200, view));
    await page.route('http://beamos.test/api/app/update/*', route => {
      asked.push(`${route.request().method()} ${new URL(route.request().url()).pathname.split('/').pop()} ${route.request().postData()}`);
      return json(route, 202, {});
    });
    const text = id => page.locator(id).textContent();
    const status = want => page.waitForFunction(t => document.getElementById('updates-status').textContent === t, want);
    await page.goto('http://beamos.test/#/settings');
    await page.waitForSelector('#updates', { state: 'visible' });
    assert.match(await text('#url-kept'), /kept on this computer/);
    await status('Beamos 1.1.0 is available.');
    assert.match(await text('#updates-installed'), /^Beamos 1\.0\.0\. Last checked /);
    assert.equal(await text('#updates-notes'), '- <b>Faster</b>');
    assert.equal(await page.locator('#updates-notes b').count(), 0);
    await page.click('#updates-install');
    await page.click('#updates-check');
    await page.uncheck('#updates-auto');
    await page.waitForFunction(() => document.getElementById('updates-auto').checked, null, { timeout: 5000 }); // the app decides
    assert.deepEqual(asked, ['POST install {}', 'POST check {}', 'PUT auto {"on":false}']);

    view = { ...view, phase: 'downloading', percent: 40 };
    await status('Downloading…');
    assert.equal(await page.locator('#updates-progress').evaluate(bar => bar.value), 40);
    assert.equal(await page.locator('#updates-install').isVisible(), false);
    assert.equal(await page.locator('#updates-check').isDisabled(), true);
    view = { ...view, phase: 'waiting' };
    await status('Beamos installs the update when playback stops.');
    await page.click('#updates-cancel');
    assert.equal(asked.at(-1), 'POST cancel {}');
    view = { ...view, phase: 'available', error: 'It was not installed.' };
    await page.waitForSelector('#updates-error', { state: 'visible' });
    assert.equal(await text('#updates-error'), 'It was not installed.');
    assert.equal(await page.locator('#updates-cancel').isVisible(), false);
    view = { ...view, phase: 'idle', error: '', version: null, notes: null };
    await status('Beamos is up to date.');
    assert.equal(await page.locator('#updates-notes').isVisible(), false);

    app = false; // a server
    let calls = 0;
    page.on('request', request => { if (request.url().includes('/api/app/')) calls++; });
    await page.reload();
    await page.waitForSelector('#add-tv', { state: 'visible' });
    await sleep(1300);
    assert.equal(await page.locator('#updates').isVisible(), false);
    assert.equal(calls, 0);
  } finally {
    await context.close();
  }
});

test('the app has no password form, password section or Sign out', async () => {
  const context = await browser.newContext();
  try {
    const page = await context.newPage();
    let signedIn = true;
    await page.route('http://beamos.test/**', serve(null));
    await page.route('http://beamos.test/api/session', route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(
      signedIn ? { authenticated: true, csrfToken: 'x', tvs: [{ id: 'a', name: 'Den', kind: 'appletv' }], canSave: true, app: true } : { authenticated: false, app: true }) }));
    await page.goto('http://beamos.test/#/settings');
    await page.waitForSelector('#add-tv', { state: 'visible' });
    for (const part of ['#password-form', '#password-title', '#sign-out', '#account-title']) assert.equal(await page.locator(part).isVisible(), false, part);
    signedIn = false;
    await page.reload();
    await page.waitForSelector('#login-app', { state: 'visible' });
    assert.equal(await page.locator('#login-form').isVisible(), false);
  } finally {
    await context.close();
  }
});

test('a change of view with the keyboard focuses the heading without a ring, and the next control has one', () => withPage({}, async page => {
  const focused = () => page.evaluate(() => [document.activeElement.tagName, getComputedStyle(document.activeElement).outlineStyle]);
  for (const view of ['plugins', 'settings', 'watch']) {
    await page.focus('#nav-' + view);
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.activeElement.tagName === 'H1');
    assert.deepEqual(await focused(), ['H1', 'none'], view);
    await page.keyboard.press('Tab');
    const [tag, ring] = await focused();
    assert.notEqual(tag, 'H1', view);
    assert.equal(ring, 'solid', view);
  }
}));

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

test('a cast that waits for a browser says so, also while its TV is checked', () => withPage({}, async page => {
  let phase = 'checking_tv', waitingFor = 'browser', kind = 'appletv';
  await page.route('http://beamos.test/api/status', route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
    cast: { phase, tv: { id: 'a', name: 'Den', kind }, streamId: 's1', error: null, waitedSeconds: 0, screen: null, waitingFor },
    relay: { reachable: true, state: 'starting', streamId: 's1', error: null } }) }));
  for (phase of ['checking_tv', 'waiting_for_stream']) {
    await page.waitForFunction(() => document.getElementById('status-title').textContent === 'Getting a browser for this page…');
    assert.equal(await detail(page), 'This happens once. The video then starts on Den by itself. You can close this page.');
    assert.equal(await page.locator('#status-seconds').textContent(), '');
    assert.equal(await page.locator('#stop').isVisible(), true);
  }
  kind = 'firetvapp';
  await page.waitForFunction(() => document.getElementById('status-detail').textContent === "This happens once. If the video doesn't start by itself then, cast again. You can close this page.");
  waitingFor = null;
  await page.waitForFunction(() => document.getElementById('status-title').textContent === 'Waiting for the stream…');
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
  test('the kinds register in order, each with its label, icon, playing text, setup and symbol', () => withPage({}, async page => {
    const devices = await page.evaluate(() => window.BW.devices.map(d => ({
      kind: d.kind, label: d.label, icon: d.icon, playing: d.playing, setup: typeof d.setup,
      symbol: document.getElementById('i-' + d.icon) !== null
    })));
    assert.deepEqual(devices.map(d => d.kind), ['appletv', 'roku', 'chromecast', 'firetv', 'firetvapp']);
    for (const d of devices) {
      for (const key of ['label', 'icon', 'playing']) {
        assert.equal(typeof d[key], 'string', `${d.kind} ${key}`);
        assert.ok(d[key].length > 0, `${d.kind} ${key}`);
      }
      assert.equal(d.setup, 'function', d.kind);
      assert.equal(d.symbol, true, d.kind);
    }
  }));

  const kinds = { appletv: 'Apple TV', chromecast: 'Chromecast', firetv: 'Fire TV', firetvapp: 'Fire TV', roku: 'Roku', other: 'TV' };
  const iconOf = kind => '#i-' + ({ other: 'tv', firetvapp: 'firetv' }[kind] || kind);
  const tvs = Object.keys(kinds).map(kind => ({ id: kind, name: 'My ' + kind, kind }));

  test('each kind shows its own icon beside its words, and an unknown kind shows the plain TV', () => withPage({ tvs }, async page => {
    for (const [kind, words] of Object.entries(kinds)) {
      const icon = iconOf(kind);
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
      assert.equal(await host.locator('use').getAttribute('href'), iconOf(kind), kind);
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

describe('saved and recent links', () => {
  const PATH = 'http://beamos.test/api/links';
  const REASON = { cast_in_progress: 'A cast is already in progress.' };

  // A server that keeps the lists, as app.py does. `server` can be changed by a test while the page is open.
  async function withLinks({ saved = [], recent = [], canSave = true, ...opts }, fn) {
    const server = { saved, recent, canSave, phase: 'idle', signedIn: true, requests: [], casts: [], refuseCast: null, fail: null };
    let next = 100;
    const { page, context } = await open({ ...opts, before: async page => {
      const reply = (route, status, body) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
      const refuse = (route, status, code, message) => reply(route, status, { error: { code, message } });
      const lists = () => ({ saved: server.saved, recent: server.recent });
      const cast = () => ({ phase: server.phase, tv: null, streamId: null, error: null, waitedSeconds: 0 });
      const remember = url => {
        if (server.saved.some(l => l.url === url)) return;
        const known = server.recent.find(l => l.url === url) || { id: String(next++), url };
        server.recent = [known, ...server.recent.filter(l => l.url !== url)];
      };
      await page.route('http://beamos.test/api/session', route => reply(route, 200, server.signedIn
        ? { authenticated: true, csrfToken: 'x', tvs: [{ id: 'a', name: 'Den', kind: 'appletv' }], canSave: server.canSave } : { authenticated: false }));
      await page.route('http://beamos.test/api/status', route => server.signedIn
        ? reply(route, 200, { cast: cast(), relay: { reachable: true, state: 'idle', streamId: null, error: null } }) : refuse(route, 401, 'unauthorized', 'Sign in again.'));
      await page.route('http://beamos.test/api/cast', route => {
        const body = route.request().postDataJSON();
        server.casts.push(body);
        if (server.refuseCast) return refuse(route, 409, server.refuseCast, REASON[server.refuseCast]);
        if (body.remember === true) remember(body.url);
        server.phase = 'checking_tv';
        return reply(route, 202, { cast: cast() });
      });
      await page.route(/\/api\/links/, async route => {
        const req = route.request();
        const id = decodeURIComponent(new URL(req.url()).pathname.split('/')[3] || '');
        server.requests.push(`${req.method()} ${id}`.trim());
        if (server.fail) return refuse(route, ...server.fail);
        if (req.method() !== 'GET') assert.equal(req.headers()['x-csrf-token'], 'x');
        if (req.method() === 'POST') {
          const { name, url } = req.postDataJSON();
          if (server.saved.some(l => l.url === url)) return refuse(route, 409, 'link_exists', 'That link is already saved.');
          server.saved = [...server.saved, { id: String(next++), name, url }];
          server.recent = server.recent.filter(l => l.url !== url);
        } else if (req.method() === 'PUT') {
          server.saved = server.saved.map(l => l.id === id ? { ...l, name: req.postDataJSON().name } : l);
        } else if (id === 'recent') {
          server.recent = [];
        } else if (req.method() === 'DELETE') {
          if (![...server.saved, ...server.recent].some(l => l.id === id)) return refuse(route, 404, 'link_not_found', 'That link is no longer in the list.');
          server.saved = server.saved.filter(l => l.id !== id);
          server.recent = server.recent.filter(l => l.id !== id);
        }
        return reply(route, 200, lists());
      });
    } });
    try {
      await fn(page, server);
    } finally {
      await context.close();
    }
  }

  const button = (page, name) => page.getByRole('button', { name, exact: true });
  const names = (page, list) => page.locator(`#${list}-list .tv-name`).allTextContents();
  const show = (page, list, want) => page.waitForFunction(([id, w]) => JSON.stringify([...document.querySelectorAll(`#${id}-list .tv-name`)].map(n => n.textContent)) === w,
    [list, JSON.stringify(want)]);
  const A = { id: '1', url: 'https://a.example.com/live.m3u8?token=abc' };
  const B = { id: '2', url: 'https://b.example.com/' };
  const FILM = { id: '3', name: 'Film night', url: 'https://c.example.com/film' };

  test('empty lists do not show, and the help says links are kept on the server', () => withLinks({}, async page => {
    await page.waitForLoadState('networkidle');
    assert.equal(await page.locator('#saved-links').isVisible(), false);
    assert.equal(await page.locator('#recent-links').isVisible(), false);
    assert.match(await page.locator('#url-help').innerText(), /kept on the server/);
    assert.equal(await button(page, 'Save link').isVisible(), true);
  }));

  test('no state directory: no lists, no Save, no request, and the form still casts', () => withLinks({ canSave: false, recent: [A] }, async (page, server) => {
    assert.equal(await page.locator('#link-save').isVisible(), false);
    assert.equal(await page.locator('#url-help').innerText(), 'A webpage or .m3u8 link.');
    await page.fill('#url', B.url);
    await button(page, 'Cast to Den').click();
    await page.waitForFunction(() => document.getElementById('status-title').textContent.startsWith('Checking'));
    assert.equal(await page.locator('#recent-links').isVisible(), false);
    assert.equal(server.casts.length, 1);
    assert.deepEqual(server.requests, []);
  }));

  test('a link cast from the form becomes the first recent one; a refused cast adds nothing', () => withLinks({ recent: [A] }, async (page, server) => {
    await show(page, 'recent', ['a.example.com']);
    server.refuseCast = 'cast_in_progress';
    await page.fill('#url', B.url);
    await button(page, 'Cast to Den').click();
    await page.waitForFunction(() => document.getElementById('link-error').textContent === 'A cast is already in progress.');
    assert.deepEqual(await names(page, 'recent'), ['a.example.com']);
    server.refuseCast = null;
    await button(page, 'Cast to Den').click();
    await show(page, 'recent', ['b.example.com', 'a.example.com']);
    assert.deepEqual(server.casts.at(-1), { tv: 'a', url: B.url, remember: true });
  }));

  test('a plugin cast is not marked to be remembered', () => withLinks({ hash: '#/watch/link', plugin: { script: sourceScript('demo') } }, async (page, server) => {
    await page.evaluate(url => window.BW.startCast({ url }, { button: document.createElement('button'), error: document.createElement('p') }), B.url);
    assert.deepEqual(server.casts, [{ tv: 'a', url: B.url }]);
    assert.deepEqual(server.recent, []);
  }));

  test('Cast in a row acts as the form does: busy, then blocked, or an error in the row', () => withLinks({ saved: [FILM], recent: [A] }, async (page, server) => {
    const cast = button(page, 'Cast Film night');
    server.refuseCast = 'cast_in_progress';
    await cast.press('Enter');
    await page.getByText('A cast is already in progress.').waitFor();
    assert.equal(await page.locator('#saved-list .tv-error').innerText(), 'A cast is already in progress.');
    assert.equal(await cast.isEnabled(), true);
    await page.waitForFunction(() => document.activeElement.getAttribute('aria-label') === 'Cast Film night');
    server.refuseCast = null;
    let release;
    const held = new Promise(resolve => { release = resolve; });
    await page.route('http://beamos.test/api/cast', async route => { await held; await route.fallback(); });
    await cast.click();
    assert.equal(await cast.getAttribute('aria-busy'), 'true');
    assert.equal(await page.locator('#link-cast').isDisabled(), true);
    assert.equal(await page.locator('#recent-list [data-action="cast"]').isDisabled(), true);
    release();
    await page.waitForFunction(() => document.getElementById('status-title').textContent.startsWith('Checking'));
    await page.waitForFunction(() => document.activeElement.id === 'status-title');
    assert.equal(await cast.getAttribute('aria-busy'), 'false');
    assert.equal(await cast.isDisabled(), true);
    assert.equal(await page.locator('#saved-list .tv-error').isVisible(), false);
    assert.deepEqual(server.casts.at(-1), { tv: 'a', url: FILM.url, remember: true });
    server.phase = 'idle';
    await page.waitForFunction(() => !document.querySelector('#saved-list [data-action="cast"]').disabled);
  }));

  test('saving a recent link with the keyboard moves it to Saved under its name', () => withLinks({ recent: [A, B] }, async page => {
    const save = button(page, 'Save a.example.com/live.m3u8?token=abc');
    await save.focus();
    await page.keyboard.press('Enter');
    const input = page.getByRole('textbox', { name: 'Name for a.example.com/live.m3u8?token=abc' });
    assert.equal(await input.evaluate(n => n === document.activeElement), true);
    await page.keyboard.press('Escape');
    assert.equal(await save.evaluate(n => n === document.activeElement), true);
    await page.keyboard.press('Enter');
    await page.keyboard.press('Enter');
    await page.getByText('Enter a name.').waitFor();
    await page.keyboard.type('Match');
    await page.keyboard.press('Enter');
    await show(page, 'saved', ['Match']);
    assert.deepEqual(await names(page, 'recent'), ['b.example.com']);
    await page.waitForFunction(() => document.activeElement.getAttribute('aria-label') === 'Rename Match');
    assert.equal(await page.locator('#links-result').textContent(), 'Saved Match.');
  }));

  test('the address in the field can be saved without casting it, once', () => withLinks({}, async (page, server) => {
    await button(page, 'Save link').click();
    assert.equal(await page.locator('#url-error').innerText(), 'Enter a full http or https link.');
    await page.fill('#url', B.url);
    for (const list of [['One'], ['One']]) {
      await button(page, 'Save link').click();
      await page.getByRole('textbox', { name: 'Name for the new link' }).fill('One');
      await button(page, 'Save name for the new link').click();
      await show(page, 'saved', list);
    }
    await page.getByText('That link is already saved.').waitFor();
    await button(page, 'Cancel naming the new link').click();
    assert.equal(await button(page, 'Save link').isVisible(), true);
    assert.equal(server.casts.length, 0);
    assert.equal(await page.inputValue('#url'), B.url);
  }));

  test('rename, and remove after a question', () => withLinks({ saved: [FILM, { ...FILM, id: '4', name: 'Aquarium', url: B.url }] }, async page => {
    await show(page, 'saved', ['Aquarium', 'Film night']);
    await button(page, 'Rename Film night').click();
    const input = page.getByRole('textbox', { name: 'Name for Film night' });
    assert.equal(await input.inputValue(), 'Film night');
    assert.equal(await input.getAttribute('maxlength'), '80');
    await input.fill('A film');
    await input.press('Enter');
    await show(page, 'saved', ['A film', 'Aquarium']);
    await button(page, 'Remove A film').click();
    await page.getByText('Remove A film? You will need the link to save it again.').waitFor();
    await page.keyboard.press('Escape');
    assert.equal(await button(page, 'Remove A film').evaluate(n => n === document.activeElement), true);
    await button(page, 'Remove A film').click();
    await button(page, 'Remove A film').click();
    await show(page, 'saved', ['Aquarium']);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'saved-title');
  }));

  test('remove one recent link, then clear them all', () => withLinks({ recent: [A, B, { id: '5', url: 'https://d.example.com/x' }] }, async page => {
    await button(page, 'Remove b.example.com').click();
    await show(page, 'recent', ['a.example.com', 'd.example.com']);
    await button(page, 'Clear recent').click();
    await page.locator('#recent-links').waitFor({ state: 'hidden' });
    assert.equal(await page.evaluate(() => document.activeElement.id), 'link-save');
  }));

  test('clearing the last list while the new link is being named moves the focus to its name', () => withLinks({ recent: [A] }, async page => {
    await page.fill('#url', B.url);
    await button(page, 'Save link').click();
    await button(page, 'Clear recent').click();
    await page.locator('#recent-links').waitFor({ state: 'hidden' });
    assert.equal(await page.evaluate(() => document.activeElement.id), 'link-name-new');
  }));

  test('a cast accepted during a change still shows up under Recent', () => withLinks({ recent: [A] }, async (page, server) => {
    let release;
    const held = new Promise(resolve => { release = resolve; });
    await page.route(/\/api\/links\/1$/, async route => {
      await held;
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ saved: [], recent: [] }) });
      server.recent = server.recent.filter(l => l.id !== '1');
    });
    await page.locator('#recent-list [data-action="remove"]').click();
    await page.fill('#url', B.url);
    await button(page, 'Cast to Den').click();
    await page.waitForFunction(() => document.getElementById('status-title').textContent.startsWith('Checking'));
    release();
    await show(page, 'recent', ['b.example.com']);
  }));

  for (const [name, method, act] of [
    ['read', 'GET', page => page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))],
    ['change', 'DELETE', page => page.locator('#recent-list [data-action="remove"]').click()],
  ]) {
    for (const status of [200, 503]) {
      test(`an answer (${status}) to a ${name} that arrives after sign-out shows nothing`, () => withLinks({ saved: [FILM], recent: [A] }, async (page, server) => {
        await show(page, 'recent', ['a.example.com']);
        let release, asked;
        const held = new Promise(resolve => { release = resolve; });
        const sent = new Promise(resolve => { asked = resolve; });
        await page.route(/\/api\/links/, async route => {
          assert.equal(route.request().method(), method);
          asked();
          await held;
          await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(status === 200
            ? { saved: [FILM], recent: [A] } : { error: { code: 'state_unavailable', message: 'Late message' } }) });
        });
        await act(page);
        await sent;
        server.signedIn = false;
        await page.locator('#login-view').waitFor();
        const answered = page.waitForResponse(/\/api\/links/);
        release();
        await (await answered).finished();
        await sleep(100);
        assert.equal(await page.locator('#link-panel li').count(), 0);
        assert.equal(await page.locator('#links-error').textContent(), '');
        assert.equal(await page.locator('#recent-error').textContent(), '');
        assert.equal(await page.locator('#links-result').textContent(), '');
      }));
    }
  }

  test('a failed change keeps the list and says why; a failed read says so', () => withLinks({ saved: [FILM], recent: [A] }, async (page, server) => {
    await show(page, 'saved', ['Film night']);
    server.fail = [503, 'state_unavailable', "Settings can't be saved on this server."];
    await button(page, 'Clear recent').click();
    await page.waitForFunction(() => document.getElementById('recent-error').textContent === "Settings can't be saved on this server.");
    await button(page, 'Rename Film night').click();
    await page.getByRole('textbox', { name: 'Name for Film night' }).fill('Other');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.querySelector('.link-name .field-error').textContent !== '');
    assert.equal(await page.getByRole('textbox', { name: 'Name for Film night' }).inputValue(), 'Other');
    assert.deepEqual([await names(page, 'saved'), await names(page, 'recent')], [['Film night'], ['a.example.com']]);
    await page.reload();
    await page.getByText("Couldn't load your links. Reload the page to try again.").waitFor();
  }));

  test('a link removed on another device goes from the list, and the page says so', () => withLinks({ recent: [A, B] }, async (page, server) => {
    await show(page, 'recent', ['a.example.com', 'b.example.com']);
    server.recent = [B];
    await button(page, 'Remove a.example.com/live.m3u8?token=abc').click();
    await page.getByText('That link is no longer in the list.').waitFor();
    assert.deepEqual(await names(page, 'recent'), ['b.example.com']);
  }));

  test('coming back to the page reads the lists again and keeps an open form and its text', () => withLinks({ saved: [FILM], recent: [A] }, async (page, server) => {
    await button(page, 'Rename Film night').click();
    await page.keyboard.type('Half ty');
    server.recent = [B, A];
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await show(page, 'recent', ['b.example.com', 'a.example.com']);
    assert.equal(await page.evaluate(() => document.activeElement.value), 'Half ty');
  }));

  test('markup in a name or an address is shown as text', () => withLinks({
    saved: [{ ...FILM, name: '<img src=x onerror=alert(1)>' }], recent: [{ id: '1', url: 'https://a.example.com/#<b>x</b>' }],
  }, async page => {
    await show(page, 'saved', ['<img src=x onerror=alert(1)>']);
    await page.locator('#saved-list [data-action="remove"]').click();
    assert.equal(await page.locator('#link-panel img, #link-panel b').count(), 0);
  }));

  test('signing out clears the lists, open forms and messages', () => withLinks({ saved: [FILM], recent: [A] }, async (page, server) => {
    await page.fill('#url', B.url);
    await button(page, 'Save link').click();
    await page.getByRole('textbox', { name: 'Name for the new link' }).fill('Private name');
    await button(page, 'Rename Film night').click();
    server.signedIn = false;
    await page.locator('#login-view').waitFor();
    const html = await page.locator('#link-panel').innerHTML();
    for (const secret of ['Film night', 'c.example.com', 'a.example.com', 'token=abc', 'Private name']) assert.equal(html.includes(secret), false, secret);
    assert.equal(await page.locator('#link-panel li, #link-panel .link-name').count(), 0);
    assert.equal(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage])), '[{},{}]');
  }));

  test('320 and 390: long names and addresses never scroll the page sideways, and controls stay 44 px tall', async () => {
    const long = 'W'.repeat(80);
    for (const width of [320, 390]) {
      await withLinks({ width, saved: [{ ...FILM, name: long }], recent: [{ id: '1', url: `https://${'a'.repeat(60)}.example.com/${'b'.repeat(500)}` }] }, async page => {
        await show(page, 'saved', [long]);
        await page.locator('#recent-list [data-action="name"]').click();
        const sizes = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth,
          Math.min(...[...document.querySelectorAll('#link-panel button')].filter(b => b.offsetParent).map(b => b.getBoundingClientRect().height))]);
        assert.ok(sizes[0] <= sizes[1], `${sizes}`);
        assert.ok(sizes[2] >= 44, `${sizes}`);
      });
    }
  });
});

describe('Video buffer', () => {
  const RELAY = { megabytes: null, inUse: 256, automatic: 256, min: 64, max: 512, automaticSeconds: 120, maxSeconds: 1800, bitsPerSecond: null, unlistedSeconds: null };
  const about = page => page.locator('#buffer-about').textContent();
  const settled = (page, id) => page.waitForFunction(i => { const n = document.getElementById(i); return !n.hidden && n.textContent; }, id);

  // server: { canSave, view: the GET reply, put: [status, body] or a function of the body that gives it }
  async function withBuffer(server, fn, width = 1280) {
    const puts = [];
    await withPage({ width, before: async page => {
      const reply = (route, status, body) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
      await page.route('http://beamos.test/api/session', route => reply(route, 200, { authenticated: true, csrfToken: 'x', tvs: [], canSave: server.canSave !== false }));
      await page.route('http://beamos.test/api/settings/buffer', route => {
        if (route.request().method() === 'GET') return reply(route, 200, server.view);
        assert.equal(route.request().headers()['x-csrf-token'], 'x');
        puts.push(route.request().postDataJSON());
        return reply(route, ...server.put(puts.at(-1)));
      });
    } }, async page => {
      await page.locator('#nav-settings').click();
      await page.waitForFunction(() => !document.getElementById('settings-view').hidden);
      await fn(page, puts);
    });
  }
  const view = (over = {}, relay = {}) => ({ megabytes: null, applied: true, supported: true, relay: { ...RELAY, ...relay }, ...over });
  const saves = ({ megabytes }) => [200, view({ megabytes }, { megabytes, inUse: megabytes || 256 })];

  test('Automatic or a size, each with about how long it is, and Save says so', () => withBuffer({ view: view(), put: saves }, async (page, puts) => {
    await page.locator('#buffer-form').waitFor();
    assert.deepEqual(await page.locator('#buffer-size option').allTextContents(), ['Automatic', '64 MB', '128 MB', '256 MB', '512 MB']);
    assert.equal(await about(page), 'About 2 minutes for HD video at 6 Mbit/s, as nothing is playing to measure. Uses up to 256 MB.');
    await page.getByLabel('Memory to use').selectOption('512 MB');
    assert.equal(await about(page), 'About 12 minutes for HD video at 6 Mbit/s, as nothing is playing to measure.');
    await page.locator('#buffer-submit').click();
    await settled(page, 'buffer-result');
    assert.equal(await page.locator('#buffer-result').textContent(), 'Saved.');
    await page.getByLabel('Memory to use').selectOption('Automatic');
    assert.equal(await page.locator('#buffer-result').textContent(), '');
    await page.locator('#buffer-submit').click();
    await settled(page, 'buffer-result');
    assert.deepEqual(puts, [{ megabytes: 512 }, { megabytes: null }]);
  }));

  test('the minutes follow the current stream, stop at 30, and a short window warns about the Apple TV', async () => {
    await withBuffer({ view: view({ megabytes: 64 }, { bitsPerSecond: 12e6, unlistedSeconds: 12 }) }, async page => {
      await page.locator('#buffer-form').waitFor();
      assert.equal(await about(page), "About 30 seconds at the quality of the current stream. An Apple TV can't pause with so little.");
    });
    await withBuffer({ view: view({}, { bitsPerSecond: 20e6, unlistedSeconds: 24 }) }, async page => {
      await page.locator('#buffer-form').waitFor();
      assert.equal(await about(page), "About 80 seconds at the quality of the current stream. Uses up to 256 MB. An Apple TV can't pause with so little.");
    });
    await withBuffer({ view: view({ megabytes: 512 }, { bitsPerSecond: 1e6, unlistedSeconds: 24 }) }, async page => {
      await page.locator('#buffer-form').waitFor();
      assert.equal(await about(page), 'About 30 minutes at the quality of the current stream. Beamos never keeps more than that.');
    });
  });

  test('saved but not told, no longer allowed, refused', async () => {
    await withBuffer({ view: view(), put: ({ megabytes }) => [200, { megabytes, applied: false, supported: true, relay: null }] }, async page => {
      await page.getByLabel('Memory to use').selectOption('128 MB');
      await page.locator('#buffer-submit').click();
      await settled(page, 'buffer-warning');
      assert.equal(await page.locator('#buffer-warning').textContent(), "Saved, but the streaming service didn't answer. Beamos tells it before the next cast.");
      assert.equal(await page.locator('#buffer-size').inputValue(), '128');
    });
    await withBuffer({ view: view({ megabytes: 1024, applied: false }), put: () => [400, { error: { code: 'invalid_buffer', message: "That size isn't available on this server. Choose another one." } }] }, async page => {
      await settled(page, 'buffer-warning');
      assert.equal(await page.locator('#buffer-warning').textContent(), 'This server no longer allows 1 GB. Choose another size.');
      await page.locator('#buffer-submit').click();
      await settled(page, 'buffer-error');
      assert.equal(await page.locator('#buffer-error').textContent(), "That size isn't available on this server. Choose another one.");
    });
  });

  test('no place to save, an older relay, no answer: a sentence instead of the form', async () => {
    for (const [server, id, text] of [
      [{ canSave: false }, 'buffer-off', "This server has no place to save settings, so this can't be changed."],
      [{ view: view({ supported: false, relay: null }) }, 'buffer-off', 'The streaming service is an older version without this setting. Update it to choose a size.'],
      [{ view: view({ relay: null, applied: false }) }, 'buffer-load-error', "The streaming service didn't answer. Reload the page to try again."],
    ]) {
      await withBuffer(server, async page => {
        await settled(page, id);
        assert.equal(await page.locator(`#${id}`).textContent(), text);
        assert.equal(await page.locator('#buffer-form').isVisible(), false);
      });
    }
  });

  test('320: fits, and the controls are 44 px tall', () => withBuffer({ view: view() }, async page => {
    await page.locator('#buffer-form').waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    for (const id of ['#buffer-size', '#buffer-submit']) assert.ok((await page.locator(id).boundingBox()).height >= 44, id);
  }, 320));
});

describe('pairing', () => {
  const tvs = [{ id: 'a', name: 'Den', kind: 'appletv', host: '192.168.1.20' }, { id: 'r', name: 'Hall', kind: 'roku', host: '192.168.1.21' }];
  // starts: the protocol of each POST /api/pairing. next: whether a second PIN follows the first.
  async function withPairing(protocol, next, fn) {
    const { page, context } = await open({ hash: '#/settings', before: async page => {
      const json = (body, status = 200) => ({ status, contentType: 'application/json', body: JSON.stringify(body) });
      await page.route('**/api/session', route => route.fulfill(json({ authenticated: true, csrfToken: 'x', tvs, canSave: true })));
      await page.route('**/api/tvs', route => route.fulfill(json({ tvs })));
      await page.route('**/api/pairing', route => route.fulfill(json({ pairing: { id: 'p1', expiresIn: 120, protocol } }, 201)));
      await page.route('**/api/pairing/*/pin', route => {
        const more = next && route.request().url().includes('p1');
        return route.fulfill(json({ tvs, ...(more ? { pairing: { id: 'p2', expiresIn: 120, protocol: 'airplay' } } : {}) }));
      });
    } });
    try { await fn(page); } finally { await context.close(); }
  }
  const step = page => page.evaluate(() => ['pair-step2-title', 'pair-step2-count', 'pair-accepted', 'pair-pin-label'].map(id => {
    const node = document.getElementById(id);
    return node.offsetParent ? node.textContent : null;
  }));
  const pin = async page => { await page.locator('#pair-pin').fill('1234'); await page.locator('#pair-submit').click(); };

  test('an Apple TV says before the first PIN that two follow, counts them, and says when the first was right', () => withPairing('companion', true, async page => {
    await page.locator('#add-tv').click();
    await page.locator('#find-manual').click();
    await page.locator('#pair-start').click();
    assert.equal(await page.locator('#pair-appletv-note').isVisible(), true);
    assert.equal(await page.locator('#pair-step1-count').isVisible(), false);
    await page.locator('#pair-name').fill('Office');
    await page.locator('#pair-host').fill('192.168.1.30');
    await page.locator('#pair-show-pin').click();
    await page.locator('#pair-pin').waitFor();
    assert.deepEqual(await step(page), ['Enter the first PIN', 'PIN 1 of 2', null, 'Enter the 4-digit PIN shown on Office. A second one follows.']);
    await pin(page);
    await page.locator('#pair-accepted').waitFor();
    assert.deepEqual(await step(page), ['Enter the second PIN', 'PIN 2 of 2', 'First PIN accepted.', 'Office now shows another PIN, for AirPlay. Enter it to finish.']);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'pair-pin');
    await pin(page);
    await page.waitForFunction(() => document.getElementById('pair-panel').hidden);
  }));

  test('Pair again counts two PINs, and one PIN when only AirPlay is missing or the TV is a Roku', async () => {
    const again = (page, id) => page.locator(`[data-id="${id}"] [data-action="again"]`).click().then(() => page.locator('#pair-pin').waitFor());
    await withPairing('companion', true, async page => {
      await again(page, 'a');
      assert.deepEqual((await step(page)).slice(0, 3), ['Enter the first PIN', 'PIN 1 of 2', null]);
    });
    await withPairing('airplay', false, async page => {
      await again(page, 'a');
      assert.deepEqual((await step(page)).slice(0, 3), ['Enter the AirPlay PIN', null, null]);
    });
    await withPairing('companion', false, async page => {
      await again(page, 'r');
      assert.deepEqual((await step(page)).slice(0, 3), ['Enter the PIN', null, null]);
    });
  });

  test('a Roku keeps its two steps', () => withPairing('companion', false, async page => {
    await page.locator('#add-tv').click();
    await page.locator('#find-manual').click();
    await page.locator('#roku-start').click();
    assert.equal(await page.locator('#pair-appletv-note').isVisible(), false);
    assert.equal(await page.locator('#pair-step1-count').textContent(), 'Step 1 of 2');
    await page.locator('#pair-name').fill('Office');
    await page.locator('#pair-host').fill('192.168.1.30');
    await page.locator('#pair-show-pin').click();
    await page.locator('#pair-pin').waitFor();
    assert.deepEqual((await step(page)).slice(0, 3), ['Enter the PIN', 'Step 2 of 2', null]);
  }));
});

describe('this device', () => {
  const TV = { id: 'a', name: 'Den', kind: 'appletv' };
  const FIXTURES = path.join(__dirname, '..', '..', 'fixtures', 'tvplayer');
  const LIVE = ['starting', 'ready', 'recovering'];
  const idle = { state: 'idle', streamId: null, error: null, screen: null };

  // A server with one stream for a browser, as device.py keeps it. `server` can be changed by a test while the page is open.
  async function withDevice({ tvs = [TV], allowNoTvs, app, device = { ...idle }, phase = 'idle', ...opts }, fn) {
    const server = { device, phase, signedIn: true, posts: [], stops: [], casts: [], next: 1, hold: null };
    const from = Date.now();
    const { page, context } = await open({ ...opts, before: async page => {
      const reply = (route, status, body) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
      const refuse = (route, status, code, message) => reply(route, status, { error: { code, message } });
      const cast = () => ({ phase: server.phase, tv: server.phase === 'idle' ? null : TV, streamId: null, error: null, waitedSeconds: 0 });
      await page.route('http://beamos.test/api/session', route => reply(route, 200, server.signedIn ? { authenticated: true, csrfToken: 'x', tvs, canSave: false, allowNoTvs, app } : { authenticated: false }));
      await page.route('http://beamos.test/api/logout', route => { server.signedIn = false; return reply(route, 200, { authenticated: false }); });
      await page.route('http://beamos.test/api/status', route => server.signedIn
        ? reply(route, 200, { cast: cast(), relay: { reachable: true, state: 'idle', streamId: null, error: null }, device: server.device }) : refuse(route, 401, 'unauthorized', 'Sign in again.'));
      await page.route('http://beamos.test/api/cast', route => { server.casts.push(route.request().postDataJSON()); server.phase = 'checking_tv'; return reply(route, 202, { cast: cast() }); });
      await page.route('http://beamos.test/api/device', async route => {
        const body = route.request().postDataJSON();
        server.posts.push(body);
        if (server.hold) await server.hold;
        if (LIVE.includes(server.device.state) && body.replace !== server.device.streamId) return refuse(route, 409, 'device_busy', 'Something else is playing on another device.');
        server.device = { ...idle, state: 'ready', streamId: 's' + server.next++ };
        return reply(route, 202, { device: server.device });
      });
      await page.route('http://beamos.test/api/device/stop', route => {
        server.stops.push(route.request().postDataJSON().streamId);
        server.device = { ...idle };
        return reply(route, 200, { device: server.device });
      });
      await page.route(/\/api\/device\/[^/]+\/[^/]+$/, route => {
        const [, , , id, name] = new URL(route.request().url()).pathname.split('/');
        if (id !== server.device.streamId) return refuse(route, 404, 'stream_not_found', 'That stream has ended.');
        if (name !== 'live.m3u8') return route.fulfill({ status: 200, contentType: 'video/mp2t', body: fs.readFileSync(path.join(FIXTURES, String(parseInt(name, 10) % 20).padStart(2, '0') + '.ts')) });
        const last = 8 + Math.floor((Date.now() - from) / 1000);
        const lines = ['#EXTM3U', '#EXT-X-VERSION:3', '#EXT-X-TARGETDURATION:1', '#EXT-X-MEDIA-SEQUENCE:0'];
        for (let n = 0; n < last; n++) lines.push(...(n && n % 20 === 0 ? ['#EXT-X-DISCONTINUITY'] : []), '#EXTINF:1.000,', n + '.ts');
        return route.fulfill({ status: 200, contentType: 'application/vnd.apple.mpegurl', body: lines.join('\n') + '\n' });
      });
    } });
    try {
      await fn(page, server);
    } finally {
      await context.close();
    }
  }

  const choose = async page => {
    await page.locator('#tv-target-button').click();
    await page.locator('[data-id="@device"]').click();
  };
  const play = async (page, url = 'https://example.com/live') => {
    await page.locator('#url').fill(url);
    await page.locator('#link-cast').click();
  };
  const moving = page => page.waitForFunction(() => { const v = document.getElementById('player-video'); return !v.paused && v.currentTime > 1; });
  const heading = (page, text) => page.waitForFunction(t => !document.getElementById('player').hidden && document.getElementById('player-title').textContent === t, text);
  const focusIs = (page, id) => page.waitForFunction(i => document.activeElement.id === i, id);
  const other = { ...idle, state: 'ready', streamId: 'else' };

  test('the player library is the one the relay serves', () => {
    const dist = path.join(__dirname, '..', '..', 'node_modules', 'hls.js');
    assert.ok(fs.readFileSync(path.join(STATIC, 'hls.light.min.js')).equals(fs.readFileSync(path.join(dist, 'dist', 'hls.light.min.js'))));
    assert.ok(fs.readFileSync(path.join(STATIC, 'hls.light-LICENSE.txt')).equals(fs.readFileSync(path.join(dist, 'LICENSE'))));
  });

  test('it is first in Cast to, and not offered with an older streaming service', async () => {
    await withDevice({ tvs: [TV, { id: 'b', name: 'Attic', kind: 'roku' }] }, async page => {
      await page.locator('#tv-target-button').click();
      assert.deepEqual(await page.locator('#picker-list .picker-option-name').allTextContents(), ['This device', 'Attic', 'Den']);
    });
    await withDevice({ device: null }, async (page, server) => {
      assert.equal(await page.locator('#tv-target').isVisible(), false);
      server.device = { ...idle };
      await page.locator('#tv-target').waitFor();
      await choose(page);
      assert.equal(await page.locator('#link-cast-label').textContent(), 'Play on this device');
      server.device = null; // the service was put back to the old version
      await page.locator('#tv-target').waitFor({ state: 'hidden' });
      assert.equal(await page.locator('#link-cast-label').textContent(), 'Cast to Den');
    });
  });

  test('without a TV it is the target, and nothing asks for a TV first', () => withDevice({ tvs: [], allowNoTvs: true }, async (page, server) => {
    await page.waitForFunction(() => document.getElementById('link-cast-label').textContent === 'Play on this device');
    assert.equal(await detail(page), 'Paste a stream link. It plays on this device. To cast to a TV, add one in Settings.');
    await play(page);
    await moving(page);
    assert.equal(server.posts.length, 1);
  }));

  test('the notice of an update says that reloading stops what plays here', () => withDevice({ init: () => document.addEventListener('DOMContentLoaded', () => { document.documentElement.dataset.page = 'old'; }) }, async page => {
    await choose(page);
    await play(page);
    await moving(page);
    const status = await page.evaluate(async () => (await fetch('/api/status')).json());
    await page.route('http://beamos.test/api/status', route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ...status, page: 'new' }) }));
    await page.waitForFunction(() => document.getElementById('updated-plays').textContent);
    assert.equal(await describes(page), 'Reloading stops what plays on this device.');
    assert.equal(await page.evaluate(() => document.getElementById('player-video').paused), false);
    await page.locator('#player-stop').click();
    await page.waitForFunction(() => !document.getElementById('updated-plays').textContent);
    assert.equal(await describes(page), '');
    assert.equal(await page.locator('#updated').isVisible(), true);
  }));

  test('it plays while a TV does, and a plugin sees the target as free', () => withDevice({
    plugin: { script: sourceScript('demo') + 'window.seen = []; document.addEventListener("bw:cast", e => window.seen.push(e.detail.active));' }, hash: '#/watch/link',
  }, async (page, server) => {
    server.phase = 'checking_tv';
    await page.waitForFunction(() => document.getElementById('link-cast').disabled);
    await choose(page);
    assert.deepEqual(await page.evaluate(() => [window.BW.castActive(), window.BW.selectedTv().name, window.BW.tvs.length, window.seen.at(-1)]), [false, 'This device', 1, false]);
    await play(page);
    await moving(page);
    assert.deepEqual(server.casts, []);
    assert.deepEqual(server.posts, [{ url: 'https://example.com/live', remember: true }]);
    await page.waitForFunction(() => document.getElementById('stop').textContent.trim() === 'Stop on Den');
  }));

  test('keys: Space, arrows, M; Stop watching hides it and stops that stream only', () => withDevice({}, async (page, server) => {
    await choose(page);
    await play(page);
    await moving(page);
    const video = expr => page.evaluate(e => { const v = document.getElementById('player-video'); return e === 'time' ? v.currentTime : v[e]; }, expr);
    await page.locator('#player-video').focus();
    await page.keyboard.press('Space');
    assert.equal(await video('paused'), true);
    const at = await video('time');
    await page.keyboard.press('ArrowLeft');
    assert.ok(await video('time') < at);
    await page.keyboard.press('m');
    assert.equal(await video('muted'), true);
    await page.waitForFunction(() => document.getElementById('player-mute').getAttribute('aria-label') === 'Unmute');
    await page.locator('#player-stop').click();
    await page.locator('#player').waitFor({ state: 'hidden' });
    await focusIs(page, 'status-title');
    await page.waitForTimeout(2500); // a later status must not bring it back
    assert.equal(await page.locator('#player').isVisible(), false);
    assert.deepEqual(server.stops, ['s1']);
  }));

  test('the position stays at the end while live, and never goes back while it plays behind live', () => withDevice({}, async page => {
    await choose(page);
    await play(page);
    await moving(page);
    const watch = () => page.evaluate(() => new Promise(done => {
      const video = document.getElementById('player-video'), at = document.getElementById('player-position'), seen = [];
      const note = () => setTimeout(() => seen.push([at.value / at.max, document.getElementById('player-behind').textContent]));
      video.addEventListener('timeupdate', note);
      setTimeout(() => { video.removeEventListener('timeupdate', note); done(seen); }, 6000);
    }));
    const shown = () => page.evaluate(() => { const at = document.getElementById('player-position'); return [at.max - at.value, document.getElementById('player-behind').textContent, at.getAttribute('aria-valuetext')]; });
    const live = await watch();
    assert.ok(live.length > 10);
    assert.ok(live.every(([at, text]) => at === 1 && text === ''), JSON.stringify(live));

    await page.locator('#player-position').focus();
    const before = await page.evaluate(() => document.getElementById('player-video').currentTime);
    for (let i = 0; i < 3; i++) await page.keyboard.press('ArrowLeft');
    assert.deepEqual(await shown(), [3, '\u22120:03', '0:03 behind live']);
    assert.ok(await page.evaluate(() => document.getElementById('player-video').currentTime) < before - 1.5);
    const behind = await watch();
    assert.ok(behind.length > 10);
    assert.ok(behind.every(([at, text], i) => text === '\u22120:03' && (!i || at >= behind[i - 1][0])), JSON.stringify(behind));

    await page.keyboard.press('End');
    assert.deepEqual(await shown(), [0, '', 'Live']);
    await page.locator('#player-back').click();
    assert.match((await shown())[2], /^0:\d\d behind live$/);
    await page.locator('#player-live').click();
    assert.deepEqual(await shown(), [0, '', 'Live']);
  }));

  test('in the app the screen stays on while it plays, and only then', async () => {
    const init = () => {
      window.locks = 0;
      Object.defineProperty(navigator, 'wakeLock', { value: { request: async kind => {
        if (kind === 'screen') window.locks++;
        return { release: async () => { window.locks--; } };
      } } });
    };
    const locks = (page, want) => page.waitForFunction(w => window.locks === w, want);
    await withDevice({ app: true, init }, async page => {
      await choose(page);
      await play(page);
      await moving(page);
      await locks(page, 1);
      await page.locator('#player-play').click();
      await locks(page, 0);
      await page.locator('#player-play').click();
      await locks(page, 1);
      await page.locator('#player-stop').click();
      await locks(page, 0);
    });
    await withDevice({ init }, async page => {
      await choose(page);
      await play(page);
      await moving(page);
      await locks(page, 0);
    });
  });

  test('a stream that fails or was stopped elsewhere says so, and Play again starts it', () => withDevice({}, async (page, server) => {
    await choose(page);
    await play(page);
    await moving(page);
    server.device = { ...server.device, state: 'failed', error: 'The stream ended.' };
    await page.waitForFunction(() => document.getElementById('player-cover-title').textContent === 'The stream stopped');
    assert.equal(await page.locator('#player-cover-detail').textContent(), 'The stream ended.');
    await page.locator('#player-retry').click();
    await moving(page);
    await focusIs(page, 'player-play');
    server.device = { ...idle };
    await page.waitForFunction(() => document.getElementById('player-cover-title').textContent === 'The stream was stopped');
    await focusIs(page, 'player-retry');
    assert.equal(server.posts.length, 2);
  }));

  test('another device plays: watch it here, or stop it', () => withDevice({ device: other }, async (page, server) => {
    await heading(page, 'Playing on another device');
    await page.locator('#player-yes').click();
    await moving(page);
    await focusIs(page, 'player-play');
    assert.deepEqual(server.posts, []);
  }));

  test('something else needs a yes before it replaces what another device plays', () => withDevice({ device: other }, async (page, server) => {
    await choose(page);
    await play(page);
    await heading(page, 'Something else is playing on another device');
    await focusIs(page, 'player-title');
    await page.locator('#player-no').click();
    await heading(page, 'Playing on another device');
    assert.equal(server.device.streamId, 'else');
    await play(page);
    await heading(page, 'Something else is playing on another device');
    await page.locator('#player-yes').click();
    await moving(page);
    await focusIs(page, 'player-play');
    assert.equal(server.posts.at(-1).replace, 'else');
    server.device = { ...other, streamId: 'third' }; // and the other way round
    await heading(page, 'Playing on another device');
    assert.equal(await page.evaluate(() => document.getElementById('player-video').paused), true);
  }));

  test('what another device starts afterwards replaces the notice that ours is over', () => withDevice({}, async (page, server) => {
    await choose(page);
    await play(page);
    await moving(page);
    await page.locator('#player-play').focus();
    server.device = { ...other }; // taken over
    await heading(page, 'Playing on another device');
    await focusIs(page, 'player-title');
    server.device = { ...idle };
    await page.locator('#player').waitFor({ state: 'hidden' });
    await focusIs(page, 'status-title');
    await play(page);
    await moving(page);
    server.device = { ...idle };
    await page.waitForFunction(() => document.getElementById('player-cover-title').textContent === 'The stream was stopped');
    server.device = { ...other };
    await heading(page, 'Playing on another device');
    assert.equal(await page.locator('#player-frame').isVisible(), false);
  }));

  test('a refused replacement leaves the focus on the status', () => withDevice({ device: other }, async (page, server) => {
    await choose(page);
    await play(page);
    await heading(page, 'Something else is playing on another device');
    await page.route('http://beamos.test/api/device', route => { server.device = { ...idle }; return route.fulfill({ status: 502, contentType: 'application/json', body: '{"error":{"code":"x","message":"No."}}' }); });
    await page.locator('#player-yes').focus();
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.getElementById('link-error').textContent === 'No.');
    await page.locator('#player').waitFor({ state: 'hidden' });
    await focusIs(page, 'status-title');
  }));

  test('leaving Watch while it starts keeps it silent, and Stop watching while the next one starts wins', () => withDevice({}, async (page, server) => {
    let go;
    const hold = () => { server.hold = new Promise(resolve => { go = resolve; }); };
    await choose(page);
    hold();
    await play(page);
    while (server.posts.length < 1) await sleep(20);
    await page.locator('#nav-settings').click();
    go();
    await page.waitForFunction(() => document.getElementById('player-video').readyState >= 2);
    await sleep(500);
    assert.equal(await page.evaluate(() => document.getElementById('player-video').paused), true);
    await page.locator('#nav-watch').click();
    await page.locator('#player-play').click();
    await moving(page);
    hold();
    await play(page, 'https://example.com/next');
    while (server.posts.length < 2) await sleep(20);
    await page.locator('#player-stop').click();
    go();
    while (!server.stops.includes('s2')) await sleep(20);
    await sleep(2500);
    assert.equal(await page.locator('#player').isVisible(), false);
  }));

  test('without a connection it says Reconnecting, and plays on after', () => withDevice({}, async (page, server) => {
    await choose(page);
    await play(page);
    await moving(page);
    await page.context().setOffline(true);
    await page.route(/\/api\/(status|device)/, route => route.abort());
    const line = text => page.waitForFunction(t => document.getElementById('player-text').textContent === t, text);
    await line('Reconnecting…');
    await page.unroute(/\/api\/(status|device)/);
    await page.context().setOffline(false);
    await line('');
    server.device = { ...server.device, screen: 'reconnecting' };
    await line('Reconnecting…');
  }));

  test('a wait for a browser is shown, and a video that may not start by itself then shows Play', () => withDevice({ init: () => {
    HTMLMediaElement.prototype.play = () => Promise.reject(new DOMException('no', 'NotAllowedError'));
  } }, async (page, server) => {
    await choose(page);
    await play(page);
    await page.waitForFunction(() => window.BW.player.shown());
    const line = text => page.waitForFunction(t => document.getElementById('player-text').textContent === t, text);
    server.device = { ...server.device, state: 'starting', waitingFor: 'browser' };
    await line('Getting a browser for this page. This happens once…');
    server.device = { ...server.device, state: 'ready', waitingFor: null };
    await line('');
    assert.equal(await page.locator('#player-play').getAttribute('aria-label'), 'Play');
    assert.equal(await page.locator('#player-cover').isVisible(), false);
    assert.equal(await page.locator('#player-error').isVisible(), false);
  }));

  test('a browser that blocks sound plays muted and offers it', () => withDevice({ init: () => {
    const real = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function () { return this.muted ? real.call(this) : Promise.reject(new DOMException('', 'NotAllowedError')); };
  } }, async page => {
    await choose(page);
    await play(page);
    await moving(page);
    await page.locator('#player-sound').click();
    assert.equal(await page.evaluate(() => document.getElementById('player-video').muted), false);
    await focusIs(page, 'player-play');
    await page.locator('#player-sound').waitFor({ state: 'hidden' });
  }));

  test('signing out ends it, also while it starts', async () => {
    const signOut = async page => {
      await page.locator('#nav-settings').click();
      await page.locator('#sign-out').click();
      await page.locator('#login-submit').waitFor();
    };
    const silent = page => page.evaluate(() => [document.getElementById('player').hidden, document.getElementById('player-video').paused, document.getElementById('player-video').currentSrc]);
    await withDevice({}, async page => {
      await choose(page);
      await play(page);
      await moving(page);
      await signOut(page);
      assert.deepEqual((await silent(page)).slice(0, 2), [true, true]);
    });
    await withDevice({}, async (page, server) => {
      let go;
      server.hold = new Promise(resolve => { go = resolve; });
      await choose(page);
      await play(page);
      while (!server.posts.length) await sleep(20);
      await signOut(page);
      go();
      await page.waitForTimeout(500);
      assert.deepEqual(await silent(page), [true, true, '']);
    });
  });

  test('a browser that cannot play it says so and starts nothing', () => withDevice({ init: () => { delete window.MediaSource; delete window.ManagedMediaSource; delete window.WebKitMediaSource; } }, async (page, server) => {
    await choose(page);
    await play(page);
    await page.waitForFunction(() => /iOS 17\.1/.test(document.getElementById('link-error').textContent));
    assert.deepEqual(server.posts, []);
  }));

  test('320 and 390: nothing is wider than the screen, and the controls are 44 px tall', async () => {
    for (const width of [320, 390]) {
      await withDevice({ width }, async page => {
        await choose(page);
        await play(page);
        await moving(page);
        const bad = await page.evaluate(() => [
          document.documentElement.scrollWidth - innerWidth,
          ...[...document.querySelectorAll('#player button')].filter(b => b.offsetParent && (b.offsetHeight < 44 || b.scrollWidth > b.clientWidth + 1)).map(b => b.id)]);
        assert.deepEqual(bad, [0], `${width}`);
      });
    }
  });
});

describe('adding a TV', () => {
  test('a search that macOS holds back says what to allow, and goes on by itself', async () => {
    const { page, context } = await open({ hash: '#/settings', before: async page => {
      const json = body => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
      await page.route('**/api/session', route => route.fulfill(json({ authenticated: true, csrfToken: 'x', tvs: [], canSave: true, app: true })));
      await page.route('**/api/tvs', route => route.fulfill(json({ tvs: [] })));
      let reads = 0;
      await page.route('**/api/discovery', route => {
        const view = { networks: [{ network: '192.168.1.0/24', saved: true }], tvs: [], partial: false };
        return route.fulfill(json(++reads < 3 ? { ...view, state: 'searching', blocked: true } : { ...view, state: 'done' }));
      });
    } });
    try {
      await page.locator('#add-tv').click();
      const says = text => page.waitForFunction(t => document.getElementById('find-status').textContent.includes(t), text);
      await says('Choose Allow');
      assert.match(await page.locator('#find-status').textContent(), /System Settings . Privacy & Security . Local Network/);
      assert.equal(await page.locator('#find-spinner').isVisible(), true);
      assert.equal(await page.locator('#find-tips').isVisible(), false);
      await says('No TVs found');
      assert.equal(await page.locator('#find-tips').isVisible(), true);
    } finally {
      await context.close();
    }
  });

  const HOST = '192.168.1.40';
  const SAVED = [{ id: 's', name: 'Bedroom', kind: 'appletv', host: '192.168.1.9' }];
  const KINDS = [
    { kind: 'appletv', panel: 'pair-panel', start: 'pair-start', name: 'pair-name', host: 'pair-host', submit: 'pair-show-pin', error: 'pair-error1' },
    { kind: 'roku', panel: 'pair-panel', start: 'roku-start', name: 'pair-name', host: 'pair-host', submit: 'pair-show-pin', error: 'pair-error1' },
    { kind: 'chromecast', panel: 'cc-panel', start: 'cc-start', name: 'cc-name', host: 'cc-host', submit: 'cc-submit', error: 'cc-error' },
    { kind: 'firetv', panel: 'fire-panel', start: 'fire-start', name: 'fire-name', host: 'fire-host', submit: 'fire-connect', error: 'fire-error1' },
  ];
  const fail = (status, code, message) => ({ status, body: { error: { code, message } } });
  const SILENT = fail(502, 'tv_unreachable', "Can't reach a TV at that address. Check that it is on.");

  // results: what the search finds; a function gives one list per read. server.answer: the reply to every add; server.sent: their bodies.
  async function withFind(results, fn) {
    const server = { answer: SILENT, sent: [], hold: null };
    const { page, context } = await open({ hash: '#/settings', before: async page => {
      const reply = (route, status, body) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
      const add = async route => {
        server.sent.push(route.request().postDataJSON());
        await server.hold;
        return reply(route, server.answer.status, server.answer.body);
      };
      let reads = 0;
      await page.route('**/api/session', route => reply(route, 200, { authenticated: true, csrfToken: 'x', tvs: SAVED, canSave: true }));
      await page.route('**/api/tvs', route => route.request().method() === 'POST' ? add(route) : reply(route, 200, { tvs: SAVED }));
      await page.route('**/api/pairing', add);
      await page.route('**/api/pairing/*/pin', add);
      await page.route('**/api/pairing/*/approval', route => reply(route, 202, { pairing: { state: 'waiting' } }));
      await page.route('**/api/discovery', route => {
        const now = typeof results === 'function' ? results(++reads) : { tvs: results };
        return reply(route, 200, { networks: [{ network: '192.168.1.0/24', saved: true }], partial: false, state: 'done', ...now });
      });
    } });
    try { await fn(page, server); } finally { await context.close(); }
  }
  const one = kind => [{ kind, name: 'Lounge', host: HOST, saved: null, possible: false }];
  const pick = async page => { await page.locator('#add-tv').click(); await page.locator('.find-option').first().click(); };
  const byHand = async (page, k) => {
    await page.locator('#add-tv').click();
    await page.locator('#find-manual').click();
    await page.locator('#' + k.start).click();
  };
  const focus = page => page.evaluate(() => document.activeElement.id);
  const text = (page, id) => page.locator('#' + id).textContent();

  for (const k of KINDS) {
    test(`${k.kind} from the search: no address on the page, and every error under the buttons`, () => withFind(one(k.kind), async (page, server) => {
      await pick(page);
      const refused = async (answer, expected) => {
        server.answer = answer;
        await page.locator('#' + k.submit).click();
        await page.waitForFunction(([id, t]) => document.getElementById(id).textContent === t, [k.error, expected]);
        assert.equal(await page.locator('#' + k.error).isVisible(), true);
        assert.equal(await focus(page), k.submit);
        assert.equal(await text(page, k.host + '-error'), '');
        assert.equal((await page.locator('#' + k.panel).innerText()).includes(HOST), false);
      };
      assert.equal(await page.locator(`label[for="${k.host}"]`).isVisible(), false);
      assert.equal(await page.locator('#' + k.host).isVisible(), false);
      assert.equal(await page.locator(`#${k.host}-help`).isVisible(), false);
      assert.equal(await page.locator('#pair-roku-note').isVisible(), k.kind === 'roku');
      assert.equal(await focus(page), k.submit);
      await refused(SILENT, k.kind === 'firetv'
        ? "The TV didn't answer. Check that it is on and that ADB Debugging is turned on, then search again."
        : "The TV didn't answer. Check that it is on, then search again.");
      assert.equal(server.sent[0].host, HOST);
      const invalid = fail(400, 'invalid_tv', 'Check the TV name and address.');
      await refused(invalid, "Beamos couldn't add this TV. Check its name, or search again.");
      await page.locator('#' + k.host).evaluate(node => { node.value = '192.168.1.9'; });
      await refused(invalid, 'This TV is already saved as Bedroom.');
      await page.locator('#' + k.host).evaluate(node => { node.value = 'fe80::1'; });
      await page.locator('#' + k.submit).click();
      assert.equal(await text(page, k.error), "Beamos can't use this TV's address. Search again.");
      assert.equal(await focus(page), k.submit);

      await page.keyboard.press('Escape');
      await byHand(page, k);
      assert.equal(await page.locator('#' + k.host).isVisible(), true);
      assert.equal(await page.locator('#' + k.host).inputValue(), '');
      assert.equal(await page.locator('#' + k.name).inputValue(), '');
      assert.equal(await text(page, k.error), '');
    }));

    test(`${k.kind} by hand: the address field, and its error beside it`, () => withFind([], async (page, server) => {
      await byHand(page, k);
      await page.locator('#' + k.name).fill('Lounge');
      await page.locator('#' + k.host).fill('lounge');
      await page.locator('#' + k.submit).click();
      assert.match(await text(page, k.host + '-error'), /^Enter an IPv4 address like/);
      assert.equal(await focus(page), k.host);
      await page.locator('#' + k.host).fill(HOST);
      await page.locator('#' + k.submit).click();
      // An Apple TV has no text of its own: the server's goes under the buttons, as before.
      const where = k.kind === 'appletv' ? k.error : k.host + '-error';
      await page.waitForFunction(id => document.getElementById(id).textContent, where);
      assert.equal((await text(page, where)).includes(k.kind === 'appletv' ? 'at that address' : HOST), true);
      server.answer = fail(400, 'invalid_tv', 'Check the TV name and address.');
      await page.locator('#' + k.host).fill('192.168.1.9');
      await page.locator('#' + k.submit).click();
      await page.waitForFunction(id => document.getElementById(id).textContent === '192.168.1.9 is already saved as Bedroom.', k.host + '-error');
      assert.equal(await focus(page), k.host);
    }));
  }

  test('a Chromecast from the search is connected to by its name', () => withFind(one('chromecast'), async (page, server) => {
    let release;
    server.hold = new Promise(resolve => { release = resolve; });
    await pick(page);
    await page.locator('#cc-submit').click();
    assert.match(await text(page, 'cc-progress'), /^Connecting to Lounge… /);
    release();
    await page.waitForFunction(() => document.getElementById('cc-error').textContent);
  }));

  test('a result shows its address only while another one looks the same', () => {
    const tv = (kind, name, last, more) => ({ kind, name, host: '192.168.1.' + last, saved: null, possible: false, ...more });
    const first = [tv('firetv', 'Fire TV', 40, { possible: true }), tv('appletv', 'Lounge', 20), tv('roku', 'Lounge', 21)];
    return withFind(reads => reads < 2 ? { state: 'searching', tvs: first }
      : { tvs: [...first, tv('firetv', 'Fire TV', 41, { possible: true })] }, async page => {
      const lines = () => page.locator('#find-list .help').allTextContents();
      await page.locator('#add-tv').click();
      await page.locator('.find-option').first().waitFor();
      assert.deepEqual(await lines(), ['Possible Fire TV', 'Apple TV', 'Roku']);
      await page.waitForFunction(() => document.querySelectorAll('#find-list li').length === 4);
      assert.deepEqual(await lines(), ['Possible Fire TV · 192.168.1.40', 'Apple TV', 'Roku', 'Possible Fire TV · 192.168.1.41']);
    });
  });

  test('approving on a Fire TV does not claim that the question shows, and says what to do without one', () => withFind(one('firetv'), async (page, server) => {
    server.answer = { status: 201, body: { pairing: { id: 'p1', expiresIn: 90, protocol: 'adb' } } };
    await pick(page);
    await page.locator('#fire-connect').click();
    await page.locator('#fire-step2').waitFor();
    assert.equal(await text(page, 'fire-ask'), 'Lounge should now ask “Allow USB debugging?”.');
    assert.equal(await page.getByText('No question on the TV? Turn ADB Debugging off and on again in Settings › My Fire TV › Developer Options, then start again.').isVisible(), true);
  }));

  const APP = { status: 201, body: { pairing: { id: 'p1', expiresIn: 300, protocol: 'firetvapp' } } };
  const typeCode = async (page, code) => { await page.locator('#pair-pin').fill(code); await page.keyboard.press('Enter'); };

  test('a Fire TV with the app open is added with its code, and a wrong code can be typed again', () => withFind(one('firetvapp'), async (page, server) => {
    await pick(page);
    assert.deepEqual([await text(page, 'pair-step1-title'), await text(page, 'pair-show-pin-text')], ['Add Fire TV', 'Continue']);
    assert.equal(await page.locator('#pair-host').isVisible(), false);
    const closed = "The Beamos app on the TV doesn't answer. Open it there, then try again.";
    server.answer = fail(502, 'tv_unreachable', closed);
    await page.locator('#pair-show-pin').click();
    await page.waitForFunction(t => document.getElementById('pair-error1').textContent === t, closed);
    server.answer = APP;
    await page.locator('#pair-show-pin').click();
    await page.locator('#pair-pin').waitFor();
    assert.deepEqual([await text(page, 'pair-step2-title'), await text(page, 'pair-pin-label')], ['Enter the code', 'Enter the code shown on Lounge.']);
    assert.equal(await page.getByText('No code on the TV? Choose Connect another Beamos there.').isVisible(), true);
    assert.equal(await focus(page), 'pair-pin');
    const sent = server.sent.length;
    await typeCode(page, ' ');
    assert.equal(await text(page, 'pair-pin-error'), 'Enter the code shown on the TV.');
    assert.equal(server.sent.length, sent);
    for (const code of ['bad_pin', 'wrong_code', 'code_expired', 'too_many_tries']) {
      server.answer = fail(409, code, 'Try ' + code);
      await typeCode(page, 'k7mp 4xqq');
      await page.waitForFunction(t => document.getElementById('pair-pin-error').textContent === t, 'Try ' + code);
      assert.equal(await focus(page), 'pair-pin');
      assert.equal(await page.locator('#pair-pin').inputValue(), 'k7mp 4xqq');
    }
    assert.deepEqual(server.sent.at(-1), { pin: 'k7mp 4xqq' });
    server.answer = { status: 200, body: { tvs: [...SAVED, { id: 'n', name: 'Lounge', kind: 'firetvapp', host: HOST }] } };
    await typeCode(page, 'k7mp 4xqr');
    await page.waitForFunction(() => document.getElementById('pair-panel').hidden);
    assert.equal(await page.getByText('Paired Lounge.').isVisible(), true);

    await byHand(page, KINDS[1]); // the shared panel is a PIN panel again
    assert.equal(await text(page, 'pair-show-pin-text'), 'Show PIN on TV');
    server.answer = { status: 201, body: { pairing: { id: 'p2', expiresIn: 120, protocol: 'roku' } } };
    await page.locator('#pair-name').fill('Hall');
    await page.locator('#pair-host').fill('192.168.1.50');
    await page.locator('#pair-show-pin').click();
    await page.locator('#pair-pin').waitFor();
    assert.equal(await page.locator('#pair-code-help').isVisible(), false);
    assert.deepEqual(await page.locator('#pair-pin').evaluate(n => [n.maxLength, n.inputMode, n.className, n.value]), [4, 'numeric', 'pin-input', '']);
  }));

  test('a saved Fire TV switches to the app from the search', () => withFind(
    [{ kind: 'firetvapp', name: 'Bedroom', host: '192.168.1.9', saved: null, possible: false, switch: 's' }], async (page, server) => {
      await page.locator('#add-tv').click();
      const row = page.locator('.find-option');
      await row.waitFor();
      assert.deepEqual([await row.locator('.help').textContent(), await row.locator('.find-add').textContent()], ['Switch to the Beamos app', 'Switch']);
      assert.equal(await page.getByText('Found 1 TV you can add.').count(), 0);
      server.answer = fail(409, 'tv_in_use', 'Stop the cast on this TV first.');
      await row.click();
      await page.getByText('Stop the cast on this TV first.').waitFor();
      server.answer = APP;
      await page.locator('#add-tv').click();
      await row.click();
      await page.locator('#pair-pin').waitFor();
      assert.deepEqual(server.sent.at(-1), { id: 's', kind: 'firetvapp' });
      assert.equal(await text(page, 'pair-pin-label'), 'Enter the code shown on Bedroom.');
      server.answer = { status: 200, body: { tvs: [{ ...SAVED[0], kind: 'firetvapp' }] } };
      await typeCode(page, 'K7MP4XQR');
      await page.getByText('Bedroom now uses the Beamos app. You can turn off ADB Debugging on the TV.').waitFor();
    }));
});

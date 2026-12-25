const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const STATIC = path.join(__dirname, '..', 'beamos_web', 'static');
// The policy the real server sends, so these tests run under it.
const CSP = fs.readFileSync(path.join(__dirname, '..', 'beamos_web', 'app.py'), 'utf8')
  .match(/^CSP = \(\n([\s\S]*?)^\)/m)[1].match(/"[^"]*"/g).map(part => part.slice(1, -1)).join('');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const TYPES = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css' };
const DEVICE_PAGE = 'https://github.com/login/device';

// Fake plugins: the public example is `hello` by octo/hello. The second one is broken.
const SAMPLE = { name: 'sample', title: 'Sample', description: 'Ships with the image.', source: 'built-in',
  repo: null, commit: null, installedAt: null, private: false, loaded: true, error: null };
const HELLO = { name: 'hello', title: 'Hello', description: 'Says hello.', source: 'installed',
  repo: 'https://github.com/octo/hello', commit: 'a'.repeat(40), installedAt: '2026-01-01T00:00:00Z',
  private: false, loaded: true, error: null };
const BROKEN = { name: 'broken', title: 'Broken one', description: '', source: 'installed',
  repo: 'https://github.com/octo/broken/tree/dev', commit: 'b'.repeat(40), installedAt: '2026-01-02T00:00:00Z',
  private: true, loaded: false, error: 'Could not start.' };
const CHECK = { checkId: 'c1', name: 'hello', title: 'Hello', description: 'Says hello.',
  repo: 'https://github.com/octo/hello', commit: 'a'.repeat(40), replaces: null };

let browser;
before(async () => {
  browser = await chromium.launch({ headless: true });
});
after(async () => {
  await browser?.close();
});

function fakeState(overrides = {}) {
  return Object.assign({
    canInstall: true,
    github: { available: true, signedIn: false, login: null, chooseReposUrl: null },
    plugins: [SAMPLE, HELLO, BROKEN],
    listFailures: 0,
    checkAnswer: () => ({ status: 200, body: CHECK }),
    updateAnswer: () => ({ status: 200, body: { upToDate: true } }),
    installAnswer: () => ({ status: 200, body: listBody() }),
    removeAnswer: () => ({ status: 200, body: listBody() }),
    githubAnswers: ['pending'],
    githubStarts: 0,
    githubCancels: 0,
    seen: [],
  }, overrides);
}

function listBody(state) {
  return { canInstall: state.canInstall, plugins: state.plugins, github: state.github };
}

// Routes every request of the page. `state` is the fake server; it changes as the page calls it.
function serve(state) {
  return async route => {
    const req = route.request();
    const p = new URL(req.url()).pathname;
    const method = req.method();
    const json = (status, body, headers) => route.fulfill({ status, contentType: 'application/json', headers,
      body: JSON.stringify(body) });
    if (p === '/') {
      const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
      return route.fulfill({ status: 200, contentType: 'text/html', headers: { 'Content-Security-Policy': CSP }, body: html });
    }
    if (p.startsWith('/static/')) {
      const file = path.join(STATIC, p.slice('/static/'.length));
      if (!fs.existsSync(file) || !fs.statSync(file).isFile()) return json(404, { error: { code: 'not_found', message: 'Not found.' } });
      return route.fulfill({ status: 200, contentType: TYPES[path.extname(file)] || 'application/octet-stream', body: fs.readFileSync(file) });
    }
    state.seen.push(`${method} ${p}`);
    if (p === '/api/session') return json(200, { authenticated: true, csrfToken: 'x', tvs: [], canSave: false });
    if (p === '/api/status') return json(200, { cast: { phase: 'idle' }, relay: { reachable: true, state: 'idle', streamId: null, error: null } });
    if (p === '/api/plugins' && method === 'GET') {
      if (state.listFailures > 0) {
        state.listFailures -= 1;
        return json(500, { error: { code: 'server_error', message: 'Beamos hit a problem.' } });
      }
      return json(200, listBody(state));
    }
    if (p === '/api/plugins/check' && method === 'POST') {
      const a = state.checkAnswer(req.postDataJSON());
      return json(a.status, a.body, a.headers);
    }
    let m = p.match(/^\/api\/plugins\/([^/]+)\/check$/);
    if (m && method === 'POST') {
      const a = state.updateAnswer(decodeURIComponent(m[1]));
      return json(a.status, a.body, a.headers);
    }
    if (p === '/api/plugins/install' && method === 'POST') {
      if (state.installDelay) await sleep(state.installDelay);
      const a = state.installAnswer(req.postDataJSON());
      return json(a.status, a.body, a.headers);
    }
    if (p === '/api/plugins/github' && method === 'POST') {
      state.githubStarts += 1;
      return json(200, { userCode: 'ABCD-2345', verificationUri: DEVICE_PAGE, expiresIn: 900 });
    }
    if (p === '/api/plugins/github' && method === 'GET') {
      const next = state.githubAnswers.length > 1 ? state.githubAnswers.shift() : state.githubAnswers[0];
      if (next === 'signed_in') {
        state.github = { ...state.github, signedIn: true, login: 'octo' };
      }
      return json(200, { state: next, error: next === 'denied' ? "You didn't allow Beamos on GitHub." : null });
    }
    if (p === '/api/plugins/github' && method === 'DELETE') {
      if (state.githubDeleteFails) {
        return json(503, { error: { code: 'github_error', message: 'GitHub is not answering.' } });
      }
      state.githubCancels += 1;
      return route.fulfill({ status: 204, body: '' });
    }
    m = p.match(/^\/api\/plugins\/([^/]+)$/);
    if (m && method === 'DELETE') {
      const a = state.removeAnswer(decodeURIComponent(m[1]));
      return json(a.status, a.body, a.headers);
    }
    return json(404, { error: { code: 'not_found', message: 'Not found.' } });
  };
}

// Opens the plugins view at the given width and waits until its list has loaded.
async function open(state, { width = 1280, hash = '#/plugins' } = {}) {
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  const page = await context.newPage();
  await page.route('http://beamos.test/**', serve(state));
  await page.goto('http://beamos.test/' + hash);
  await page.waitForFunction(() => !document.getElementById('plugins-view').hidden
    && document.getElementById('plugins-loading').hidden && document.getElementById('plugins-load-failed').hidden);
  return { page, context };
}

async function withPlugins(state, opts, fn) {
  const { page, context } = await open(state, opts);
  try {
    await fn(page);
  } finally {
    await context.close();
  }
}

const visible = (page, id) => page.locator('#' + id).isVisible();
const text = (page, id) => page.locator('#' + id).textContent();
const activeName = page => page.evaluate(() => {
  const a = document.activeElement;
  if (a.getAttribute('aria-label')) return a.getAttribute('aria-label');
  if (a.id) return a.id;
  return a.tagName === 'BUTTON' ? a.textContent.trim() : a.className || a.tagName;
});
const rowFor = (page, name) => page.locator(`#plugin-list [data-name="${name}"]`);

// Fills the link and checks it, so the review shows.
async function reviewHello(page) {
  await page.fill('#plugin-link', 'https://github.com/octo/hello');
  await page.click('#plugin-check');
  await page.waitForFunction(() => !document.getElementById('plugin-review').hidden);
}

describe('navigation and states', () => {
  test('the nav has Plugins between Watch and Settings, and the deep link opens it', async () => {
    await withPlugins(fakeState(), {}, async page => {
      const names = await page.locator('.app-nav a').allTextContents();
      assert.deepEqual(names, ['Watch', 'Plugins', 'Settings']);
      assert.equal(await page.locator('#nav-plugins').getAttribute('aria-current'), 'page');
      assert.equal(await page.title(), 'Plugins · Beamos');
    });
  });

  test('an unknown hash goes to Watch', async () => {
    const state = fakeState();
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    await page.route('http://beamos.test/**', serve(state));
    try {
      await page.goto('http://beamos.test/#/nope');
      await page.waitForFunction(() => document.getElementById('status-title')?.textContent === 'Ready');
      assert.equal(await page.evaluate(() => location.hash), '#/');
      assert.equal(await visible(page, 'plugins-view'), false);
    } finally {
      await context.close();
    }
  });

  test('empty list, and the off note with the add form hidden when installing is not set up', async () => {
    await withPlugins(fakeState({ plugins: [] }), {}, async page => {
      assert.equal(await visible(page, 'plugins-empty'), true);
    });
    await withPlugins(fakeState({ canInstall: false }), {}, async page => {
      assert.equal(await visible(page, 'plugins-off'), true);
      assert.equal(await visible(page, 'plugin-add'), false);
      assert.equal(await rowFor(page, 'hello').locator('[data-action="remove"]').count(), 0);
    });
  });

  test('a failed list shows the error and Try again loads it', async () => {
    const state = fakeState({ listFailures: 1 });
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    await page.route('http://beamos.test/**', serve(state));
    try {
      await page.goto('http://beamos.test/#/plugins');
      await page.waitForFunction(() => !document.getElementById('plugins-load-failed').hidden);
      assert.equal(await text(page, 'plugins-load-error'), 'Beamos hit a problem.');
      await page.click('#plugins-retry');
      await page.waitForFunction(() => document.querySelectorAll('#plugin-list li').length > 0);
      assert.equal(await rowFor(page, 'hello').count(), 1);
    } finally {
      await context.close();
    }
  });
});

describe('rows', () => {
  test('built-in, working and broken plugins are shown as their state says', () => withPlugins(fakeState(), {}, async page => {
    assert.equal(await rowFor(page, 'sample').locator('.tv-host').textContent(),
      "Part of this server's image. It can't be removed here.");
    assert.equal(await rowFor(page, 'sample').locator('[data-action="remove"]').count(), 0);
    assert.match(await rowFor(page, 'hello').locator('.tv-host').textContent(), /^octo\/hello · aaaaaaa/);
    assert.equal(await rowFor(page, 'hello').locator('.plugin-state').textContent(), 'Working');
    assert.equal(await rowFor(page, 'hello').locator('.tv-host a').first().getAttribute('target'), '_blank');
    const broken = rowFor(page, 'broken');
    assert.match(await broken.locator('.tv-host').textContent(), /octo\/broken · dev · bbbbbbb · Private/);
    assert.equal(await broken.locator('.plugin-state').textContent(), 'Not working. Could not start.');
    assert.equal(await broken.locator('.plugin-state.is-failed').count(), 1);
    assert.equal(await broken.locator('[data-action="update"]').count(), 1);
  }));

  test('markup in a title, description or error is shown as text', () => withPlugins(fakeState({
    plugins: [{ ...HELLO, title: '<b>Bold</b>', description: '<i>x</i>', error: '<img src=x>' }],
  }), {}, async page => {
    assert.equal(await page.locator('#plugin-list b').count(), 0);
    assert.equal(await page.locator('#plugin-list i').count(), 0);
    assert.equal(await page.locator('#plugin-list img').count(), 0);
    assert.equal(await rowFor(page, 'hello').locator('.tv-name').textContent(), '<b>Bold</b>');
  }));
});

describe('adding a plugin', () => {
  test('check, review, install with one press, reload, result shown once', () => {
    const bodies = [];
    const state = fakeState({
      plugins: [SAMPLE],
      installAnswer: body => {
        bodies.push(body);
        state.plugins = [SAMPLE, HELLO];
        return { status: 200, body: listBody(state) };
      },
    });
    return withPlugins(state, {}, async page => {
      await reviewHello(page);
      assert.equal(await text(page, 'plugin-add-title'), 'Install Hello?');
      assert.equal(await activeName(page), 'plugin-add-title');
      assert.equal(await page.locator('#plugin-review-commit').textContent(), 'a'.repeat(40));
      assert.equal(await page.locator('#plugins-view input[type="password"], #plugins-view [autocomplete="username"]').count(), 0);
      await page.keyboard.press('Enter'); // focus is on the heading, so this installs nothing
      await Promise.all([page.waitForNavigation(), page.click('#plugin-install')]);
      await page.waitForFunction(() => document.getElementById('plugins-result').textContent !== '');
      assert.equal(await text(page, 'plugins-result'), 'Installed Hello.');
      assert.deepEqual(bodies, [{ checkId: 'c1' }]);
      assert.equal(await activeName(page), 'page-title');
      assert.equal(await rowFor(page, 'hello').count(), 1);
      await page.reload();
      await page.waitForFunction(() => document.getElementById('plugins-loading').hidden);
      assert.equal(await text(page, 'plugins-result'), '');
    });
  });

  test('a plugin that installs but is not working says so', () => {
    const state = fakeState({
      plugins: [SAMPLE],
      installAnswer: () => {
        state.plugins = [SAMPLE, { ...HELLO, loaded: false, error: 'Broke on start.' }];
        return { status: 200, body: listBody(state) };
      },
    });
    return withPlugins(state, {}, async page => {
      await reviewHello(page);
      await Promise.all([page.waitForNavigation(), page.click('#plugin-install')]);
      await page.waitForFunction(() => document.getElementById('plugins-result').textContent !== '');
      assert.equal(await text(page, 'plugins-result'), "Installed Hello, but it isn't working. See below.");
    });
  });

  test('pressing Install twice installs once', () => {
    const state = fakeState({
      plugins: [SAMPLE],
      installDelay: 300,
      installAnswer: () => {
        state.plugins = [SAMPLE, HELLO];
        return { status: 200, body: listBody(state) };
      },
    });
    return withPlugins(state, {}, async page => {
      await reviewHello(page);
      await Promise.all([page.waitForNavigation(), page.dblclick('#plugin-install')]);
      await page.waitForFunction(() => document.getElementById('plugins-result').textContent !== '');
      assert.equal(await text(page, 'plugins-result'), 'Installed Hello.');
      assert.equal(state.seen.filter(x => x === 'POST /api/plugins/install').length, 1);
    });
  });

  test('cancel installs nothing, keeps the link and puts focus on it', () => {
    const state = fakeState({ plugins: [SAMPLE] });
    return withPlugins(state, {}, async page => {
      await reviewHello(page);
      await page.click('#plugin-cancel');
      assert.equal(state.seen.includes('POST /api/plugins/install'), false);
      assert.equal(await visible(page, 'plugin-form'), true);
      assert.equal(await page.inputValue('#plugin-link'), 'https://github.com/octo/hello');
      assert.equal(await activeName(page), 'plugin-link');
    });
  });

  test('a bad link shows at the field; a missing repository offers sign-in when signed out', () => {
    const state = fakeState({
      plugins: [SAMPLE],
      checkAnswer: () => ({ status: 404, body: { error: { code: 'repo_not_found', message: 'No plugin at that link.' } } }),
    });
    return withPlugins(state, {}, async page => {
      await page.click('#plugin-check');
      assert.equal(await text(page, 'plugin-link-error'), "Paste the plugin's GitHub link.");
      await page.fill('#plugin-link', 'https://github.com/octo/nope');
      await page.click('#plugin-check');
      await page.waitForFunction(() => !document.getElementById('plugin-form-error').hidden);
      assert.equal(await text(page, 'plugin-form-error'), 'No plugin at that link.');
      assert.equal(await visible(page, 'plugin-access-sign-in'), true);
      assert.equal(await visible(page, 'plugin-access-repos'), false);
      assert.equal(await page.inputValue('#plugin-link'), 'https://github.com/octo/nope');
    });
  });

  test('a missing repository offers repositories when signed in', () => {
    const state = fakeState({
      plugins: [SAMPLE],
      github: { available: true, signedIn: true, login: 'octo', chooseReposUrl: 'https://github.com/settings/installations/1' },
      checkAnswer: () => ({ status: 404, body: { error: { code: 'repo_not_found', message: 'No plugin at that link.' } } }),
    });
    return withPlugins(state, {}, async page => {
      await page.fill('#plugin-link', 'https://github.com/octo/nope');
      await page.click('#plugin-check');
      await page.waitForFunction(() => !document.getElementById('plugin-access').hidden);
      assert.equal(await visible(page, 'plugin-access-sign-in'), false);
      assert.equal(await page.getAttribute('#plugin-access-repos', 'href'), 'https://github.com/settings/installations/1');
    });
  });

  test('the different repository note shows for an update from another repository', () => {
    const state = fakeState({
      checkAnswer: () => ({ status: 200, body: { ...CHECK, repo: 'https://github.com/other/hello',
        commit: 'c'.repeat(40), replaces: { commit: 'a'.repeat(40) } } }),
    });
    return withPlugins(state, {}, async page => {
      await reviewHello(page);
      assert.equal(await text(page, 'plugin-add-title'), 'Update Hello?');
      assert.equal(await visible(page, 'plugin-replaces'), true);
      assert.equal(await text(page, 'plugin-replaces-commit'), 'aaaaaaa');
      assert.equal(await text(page, 'plugin-other-repo'),
        'The installed Hello came from octo/hello. This one comes from another repository.');
    });
  });
});

describe('updating and removing', () => {
  test('up to date keeps focus on the row button', () => withPlugins(fakeState(), {}, async page => {
    await rowFor(page, 'hello').locator('[data-action="update"]').click();
    await page.waitForFunction(() => document.querySelector('#plugin-list [data-name="hello"] [role="status"]').textContent === 'Up to date.');
    assert.equal(await activeName(page), 'Check Hello for an update');
  }));

  test('an update shows the review with the old commit and the first form hidden', () => {
    const state = fakeState({
      updateAnswer: () => ({ status: 200, body: { ...CHECK, commit: 'c'.repeat(40), replaces: { commit: 'a'.repeat(40) } } }),
    });
    return withPlugins(state, {}, async page => {
      await rowFor(page, 'hello').locator('[data-action="update"]').click();
      await page.waitForFunction(() => !document.getElementById('plugin-review').hidden);
      assert.equal(await text(page, 'plugin-add-title'), 'Update Hello?');
      assert.equal(await visible(page, 'plugin-form'), false);
      await page.click('#plugin-cancel');
      assert.equal(await activeName(page), 'Check Hello for an update');
    });
  });

  test('an update installs from the review with one press', () => {
    const newer = { ...HELLO, commit: 'c'.repeat(40) };
    const state = fakeState({
      updateAnswer: () => ({ status: 200, body: { ...CHECK, commit: newer.commit, replaces: { commit: HELLO.commit } } }),
      installAnswer: () => {
        state.plugins = [SAMPLE, newer, BROKEN];
        return { status: 200, body: listBody(state) };
      },
    });
    return withPlugins(state, {}, async page => {
      await rowFor(page, 'hello').locator('[data-action="update"]').click();
      await page.waitForFunction(() => !document.getElementById('plugin-review').hidden);
      assert.equal(await activeName(page), 'plugin-add-title');
      await Promise.all([page.waitForNavigation(), page.click('#plugin-install')]);
      await page.waitForFunction(() => document.getElementById('plugins-result').textContent !== '');
      assert.equal(await text(page, 'plugins-result'), 'Updated Hello.');
    });
  });

  test('remove asks inline and Escape keeps the plugin', () => withPlugins(fakeState(), {}, async page => {
    await rowFor(page, 'hello').locator('[data-action="remove"]').click();
    assert.equal(await rowFor(page, 'hello').locator('.tv-confirm').isVisible(), true);
    assert.equal(await rowFor(page, 'hello').locator('.tv-confirm p').textContent(),
      'Remove Hello? What it adds to Beamos goes away at once.');
    assert.equal(await activeName(page), 'Keep');
    await page.keyboard.press('Escape');
    assert.equal(await rowFor(page, 'hello').locator('.tv-confirm').isVisible(), false);
    assert.equal(await activeName(page), 'Remove Hello');
  }));
});

describe('GitHub', () => {
  test('signed out card: sign-in shows the code, then signed in', () => {
    const state = fakeState({ githubAnswers: ['pending', 'signed_in'] });
    return withPlugins(state, {}, async page => {
      assert.equal(await visible(page, 'github-card'), true);
      await page.click('#github-sign-in');
      await page.waitForFunction(() => !document.getElementById('github-pending').hidden);
      assert.equal(await text(page, 'github-code'), 'ABCD-2345');
      assert.equal(await page.locator('#github-open').getAttribute('href'), DEVICE_PAGE);
      assert.equal(await text(page, 'github-wait'), 'Waiting for GitHub. The code works for 15 minutes.');
      assert.equal(await activeName(page), 'github-pending-title');
      await page.waitForFunction(() => !document.getElementById('github-in').hidden, null, { timeout: 10000 });
      await page.waitForFunction(() => document.getElementById('github-signed-in').textContent === 'Signed in as octo'); // the name comes with the list
    });
  });

  test('denied shows the error with the sign-in button', () => withPlugins(fakeState({ githubAnswers: ['denied'] }), {}, async page => {
    await page.click('#github-sign-in');
    await page.waitForFunction(() => !document.getElementById('github-error').hidden, null, { timeout: 10000 });
    assert.equal(await text(page, 'github-error'), "You didn't allow Beamos on GitHub.");
    assert.equal(await activeName(page), 'github-sign-in');
  }));

  test('cancel ends the pending sign-in and focuses the sign-in button', () => {
    const state = fakeState();
    return withPlugins(state, {}, async page => {
      await page.click('#github-sign-in');
      await page.waitForFunction(() => !document.getElementById('github-pending').hidden);
      await page.click('#github-cancel');
      await page.waitForFunction(() => !document.getElementById('github-out').hidden);
      assert.equal(state.githubCancels, 1);
      assert.equal(await activeName(page), 'github-sign-in');
    });
  });

  test('the code can be copied by hand when the clipboard is missing', () => withPlugins(fakeState(), {}, async page => {
    await page.click('#github-sign-in');
    await page.waitForFunction(() => !document.getElementById('github-pending').hidden);
    await page.click('#github-copy');
    assert.equal(await text(page, 'github-hint'), 'The code is selected. Copy it from here.');
  }));
});

describe('sign-out and layout', () => {
  test('signing out clears the link, review and code', () => withPlugins(fakeState({ githubAnswers: ['pending'] }), {}, async page => {
    await reviewHello(page);
    await page.click('#github-sign-in');
    await page.waitForFunction(() => !document.getElementById('github-pending').hidden);
    await page.evaluate(() => BW.unauthorized());
    assert.equal(await page.inputValue('#plugin-link'), '');
    assert.equal(await page.evaluate(() => document.getElementById('plugin-review').hidden), true);
    assert.equal(await text(page, 'github-code'), '');
    assert.equal(await page.locator('#plugin-list li').count(), 0);
  }));

  test('no horizontal scroll with long text in every state at 320, 390 and 1280 px', async () => {
    const longTitle = 'x'.repeat(40);
    const longText = 'word '.repeat(60);
    const longError = 'e'.repeat(160);
    const state = fakeState({
      plugins: [{ ...HELLO, title: longTitle, description: longText, error: longError, loaded: false }],
      checkAnswer: () => ({ status: 200, body: { ...CHECK, title: longTitle, description: longText } }),
    });
    for (const width of [320, 390, 1280]) {
      await withPlugins(state, { width }, async page => {
        const fits = () => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
        assert.equal(await fits(), true, `list at ${width}`);
        await page.fill('#plugin-link', 'https://github.com/octo/hello');
        await page.click('#plugin-check');
        await page.waitForFunction(() => !document.getElementById('plugin-review').hidden);
        assert.equal(await fits(), true, `review at ${width}`);
        await page.click('#plugin-cancel');
        await page.evaluate(() => { document.getElementById('plugin-form-error').textContent = 'f'.repeat(160); document.getElementById('plugin-form-error').hidden = false; });
        assert.equal(await fits(), true, `form error at ${width}`);
        await page.click('#github-sign-in');
        await page.waitForFunction(() => !document.getElementById('github-pending').hidden);
        assert.equal(await fits(), true, `github at ${width}`);
      });
    }
  });

  test('keyboard only: Enter checks the link and Enter installs', () => {
    const state = fakeState({
      plugins: [SAMPLE],
      installAnswer: () => {
        state.plugins = [SAMPLE, HELLO];
        return { status: 200, body: listBody(state) };
      },
    });
    return withPlugins(state, {}, async page => {
      await page.focus('#plugin-link');
      await page.keyboard.type('https://github.com/octo/hello');
      await page.keyboard.press('Enter');
      await page.waitForFunction(() => !document.getElementById('plugin-review').hidden);
      assert.equal(await activeName(page), 'plugin-add-title');
      // The review's repository and commit links come before Install.
      for (let i = 0; i < 5 && await page.evaluate(() => document.activeElement.id) !== 'plugin-install'; i++) {
        await page.keyboard.press('Tab');
      }
      assert.equal(await activeName(page), 'plugin-install');
      await Promise.all([page.waitForNavigation(), page.keyboard.press('Enter')]);
      await page.waitForFunction(() => document.getElementById('plugins-result').textContent !== '');
      assert.equal(await text(page, 'plugins-result'), 'Installed Hello.');
    });
  });
});

describe('review fixes', () => {
  test('an installed plugin with no saved source says so, with no link or commit', () => withPlugins(fakeState({
    plugins: [{ ...HELLO, repo: null, commit: null }],
  }), {}, async page => {
    assert.equal(await rowFor(page, 'hello').locator('.tv-host').textContent(), 'Source unknown');
    assert.equal(await rowFor(page, 'hello').locator('.tv-host a').count(), 0);
    assert.equal(await rowFor(page, 'hello').locator('[data-action="update"]').count(), 0);
  }));

  test('an update with no old commit hides Replaces and still says Update', () => withPlugins(fakeState({
    checkAnswer: () => ({ status: 200, body: { ...CHECK, replaces: { commit: null } } }),
  }), {}, async page => {
    await reviewHello(page);
    assert.equal(await text(page, 'plugin-add-title'), 'Update Hello?');
    assert.equal(await visible(page, 'plugin-replaces'), false);
    assert.equal(await page.locator('#plugin-install span').first().textContent(), 'Update');
  }));

  test('signing in from the card shows no "check the link again" line', () => withPlugins(fakeState({ githubAnswers: ['signed_in'] }), {}, async page => {
    await page.click('#github-sign-in');
    await page.waitForFunction(() => !document.getElementById('github-in').hidden, null, { timeout: 10000 });
    assert.equal(await visible(page, 'plugin-progress'), false);
  }));

  test('signing in from the form offer shows the "check the link again" line', () => withPlugins(fakeState({
    githubAnswers: ['signed_in'],
    checkAnswer: () => ({ status: 404, body: { error: { code: 'repo_not_found', message: 'No plugin at that link.' } } }),
  }), {}, async page => {
    await page.fill('#plugin-link', 'https://github.com/octo/nope');
    await page.click('#plugin-check');
    await page.waitForFunction(() => !document.getElementById('plugin-access').hidden);
    await page.click('#plugin-access-sign-in');
    await page.waitForFunction(() => !document.getElementById('plugin-progress').hidden, null, { timeout: 10000 });
    assert.equal(await text(page, 'plugin-progress'), 'Signed in. Check the link again.');
    assert.equal(await visible(page, 'plugin-access'), false);
    assert.equal(await visible(page, 'plugin-form-error'), false);
    assert.equal(await page.inputValue('#plugin-link'), 'https://github.com/octo/nope');
  }));

  test('signing in clears the "sign in first" error on a row, and no other error', () => {
    const state = fakeState({
      plugins: [HELLO, { ...HELLO, name: 'other', title: 'Other' }],
      githubAnswers: ['signed_in'],
      updateAnswer: name => name === 'hello'
        ? { status: 404, body: { error: { code: 'repo_not_found', message: 'Sign in to GitHub first.' } } }
        : { status: 504, body: { error: { code: 'github_timeout', message: 'GitHub took too long.' } } },
      checkAnswer: () => ({ status: 422, body: { error: { code: 'no_manifest', message: 'Not a plugin.' } } }),
    });
    return withPlugins(state, {}, async page => {
      await page.fill('#plugin-link', 'https://github.com/octo/nope');
      await page.click('#plugin-check');
      await page.waitForFunction(() => !document.getElementById('plugin-form-error').hidden);
      for (const name of ['other', 'hello']) {
        await rowFor(page, name).locator('[data-action="update"]').click();
        await rowFor(page, name).locator('.field-error:visible').waitFor();
      }
      await rowFor(page, 'hello').locator('[data-action="sign-in"]').click();
      await page.waitForFunction(() => !document.getElementById('github-in').hidden, null, { timeout: 10000 });
      await rowFor(page, 'hello').locator('.field-error').waitFor({ state: 'hidden', timeout: 3000 });
      assert.equal(await rowFor(page, 'hello').locator('[data-action="sign-in"]').count(), 0);
      assert.equal(await rowFor(page, 'other').locator('.field-error').textContent(), 'GitHub took too long.');
      assert.equal(await text(page, 'plugin-form-error'), 'Not a plugin.');
      assert.equal(await visible(page, 'plugin-form-error'), true);
      assert.equal(await page.inputValue('#plugin-link'), 'https://github.com/octo/nope');
    });
  });

  test('a failed install from a link goes back to the form with the message there', () => {
    const state = fakeState({
      plugins: [SAMPLE],
      installAnswer: () => ({ status: 500, body: { error: { code: 'plugin_failed', message: 'Could not install.' } } }),
    });
    return withPlugins(state, {}, async page => {
      await reviewHello(page);
      await page.click('#plugin-install');
      await page.waitForFunction(() => !document.getElementById('plugin-form-error').hidden);
      assert.equal(await text(page, 'plugin-form-error'), 'Could not install.');
      assert.equal(await visible(page, 'plugin-form'), true);
      assert.equal(await visible(page, 'plugin-review'), false);
      assert.equal(await activeName(page), 'plugin-link');
      assert.equal(await page.inputValue('#plugin-link'), 'https://github.com/octo/hello');
    });
  });

  test('a failed install from an update puts the message under its row and focuses that row after the reload', () => {
    const state = fakeState({
      updateAnswer: () => ({ status: 200, body: { ...CHECK, commit: 'c'.repeat(40), replaces: { commit: 'a'.repeat(40) } } }),
      installAnswer: () => ({ status: 500, body: { error: { code: 'plugin_failed', message: 'Could not install.' } } }),
    });
    return withPlugins(state, {}, async page => {
      await rowFor(page, 'hello').locator('[data-action="update"]').click();
      await page.waitForFunction(() => !document.getElementById('plugin-review').hidden);
      await page.click('#plugin-install');
      await page.waitForFunction(() => document.querySelector('#plugin-list [data-name="hello"] .tv-error')?.textContent === 'Could not install.');
      assert.equal(await visible(page, 'plugin-form-error'), false);
      assert.equal(await visible(page, 'plugin-form'), true);
      assert.equal(await visible(page, 'plugin-review'), false);
      assert.equal(await activeName(page), 'Check Hello for an update');
    });
  });
});

describe('focus, busy controls and GitHub errors', () => {
  test('a rate-limited check leaves focus on Check link', () => withPlugins(fakeState({
    checkAnswer: () => ({ status: 429, headers: { 'Retry-After': '120' },
      body: { error: { code: 'rate_limited', message: 'Too many checks. Wait a bit.' } } }),
  }), {}, async page => {
    await page.fill('#plugin-link', 'https://github.com/octo/hello');
    await page.click('#plugin-check');
    await page.waitForFunction(() => document.getElementById('plugin-form-error').textContent !== '');
    assert.equal(await text(page, 'plugin-form-error'), 'Too many checks. Wait a bit.');
    assert.equal(await activeName(page), 'plugin-check');
  }));

  test('a GitHub-signed-out failure on a row keeps focus on that row after the list loads again', () => {
    const state = fakeState({
      updateAnswer: () => ({ status: 403, body: { error: { code: 'github_signed_out', message: 'Sign in to GitHub first.' } } }),
    });
    return withPlugins(state, {}, async page => {
      await rowFor(page, 'hello').locator('[data-action="update"]').click();
      await page.waitForFunction(() => document.querySelector('#plugin-list [data-name="hello"] .tv-error')?.textContent === 'Sign in to GitHub first.');
      await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Check Hello for an update');
      // The reload was requested; give its answer time to be drawn, then focus must still be on the row.
      await page.waitForTimeout(300);
      assert.equal(state.seen.filter(x => x === 'GET /api/plugins').length, 2);
      assert.equal(await activeName(page), 'Check Hello for an update');
    });
  });

  test('Cancel is off while an install runs and on again when something is playing', () => {
    const state = fakeState({
      plugins: [SAMPLE],
      installDelay: 800,
      installAnswer: () => ({ status: 409, body: { error: { code: 'casting', message: 'Something is playing.' } } }),
    });
    return withPlugins(state, {}, async page => {
      await reviewHello(page);
      await page.click('#plugin-install');
      assert.equal(await page.locator('#plugin-cancel').isDisabled(), true);
      await page.waitForFunction(() => !document.getElementById('plugin-review-error').hidden);
      assert.equal(await text(page, 'plugin-review-error'), 'Something is playing.');
      assert.equal(await visible(page, 'plugin-review'), true);
      assert.equal(await page.locator('#plugin-cancel').isDisabled(), false);
    });
  });

  test('a failed GitHub sign-out keeps the signed-in panel, with the error and focus on sign-out', () => withPlugins(fakeState({
    github: { available: true, signedIn: true, login: 'octo', chooseReposUrl: null },
    githubDeleteFails: true,
  }), {}, async page => {
    await page.click('#github-sign-out');
    await page.waitForFunction(() => !document.getElementById('github-error').hidden);
    assert.equal(await text(page, 'github-error'), 'GitHub is not answering.');
    assert.equal(await visible(page, 'github-in'), true);
    assert.equal(await visible(page, 'github-out'), false);
    assert.equal(await activeName(page), 'github-sign-out');
  }));

  test('a failed Cancel while pending keeps the pending panel', () => withPlugins(fakeState({ githubDeleteFails: true }), {}, async page => {
    await page.click('#github-sign-in');
    await page.waitForFunction(() => !document.getElementById('github-pending').hidden);
    await page.click('#github-cancel');
    await page.waitForFunction(() => !document.getElementById('github-error').hidden);
    assert.equal(await visible(page, 'github-pending'), true);
    assert.equal(await visible(page, 'github-out'), false);
  }));
});


const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { checkUrl, resolvesPublic } = require('./relay-net.cjs');
const { filterPort } = require('./relay-filter.cjs');

const CHROME_ARGS = ['--disable-quic', '--force-webrtc-ip-handling-policy=disable_non_proxied_udp', '--webrtc-ip-handling-policy=disable_non_proxied_udp', '--disable-background-networking', '--disable-component-update', '--disable-domain-reliability', '--no-pings', '--disable-dev-shm-usage', '--js-flags=--max-old-space-size=512', '--autoplay-policy=no-user-gesture-required'];
// Playwright passes process.env to Chromium by default; an allowlist keeps BEAMOS_TOKEN and other secrets out of the browser.
const BROWSER_ENV = ['PATH', 'HOME', 'TMPDIR', 'TMP', 'TEMP', 'LANG', 'LANGUAGE', 'LC_ALL', 'LC_CTYPE', 'TZ', 'FONTCONFIG_PATH', 'FONTCONFIG_FILE', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_RUNTIME_DIR', 'SYSTEMROOT', 'USERPROFILE', 'LOCALAPPDATA'];

function browserEnv(env = process.env) {
  return Object.fromEntries(BROWSER_ENV.filter(key => env[key] !== undefined).map(key => [key, env[key]]));
}

// Containerfile.chrome sets BEAMOS_BROWSER_CHANNEL=chrome, and the desktop app sets chromium: the complete Chromium, where unset means Playwright's
// headless shell. Any other value fails closed.
function browserChannel(env = process.env) {
  const channel = env.BEAMOS_BROWSER_CHANNEL;
  if (channel === undefined || channel === '') return undefined;
  if (channel !== 'chrome' && channel !== 'chromium') throw coded('browser_unavailable');
  return channel;
}

// Playwright writes the marker after it has unpacked everything.
function unpacked(browserType) {
  return fs.existsSync(browserType.executablePath().replace(/([\\/](chromium|firefox)-\d+)[\\/].*/, '$1/INSTALLATION_COMPLETE'));
}

// The desktop app downloads Firefox when a page first needs it. The file BEAMOS_BROWSER_WANTED asks the app for it, also after a restart.
async function waitForFirefox(firefox, { signal, diag, wanted = process.env.BEAMOS_BROWSER_WANTED, limitMs = 600000, everyMs = 500 }) {
  if (unpacked(firefox)) return;
  if (!wanted) throw coded('browser_unavailable');
  try {
    fs.writeFileSync(wanted, '');
  } catch {
    throw coded('browser_unavailable');
  }
  const over = diag?.wait?.('browser');
  try {
    for (const end = Date.now() + limitMs; !unpacked(firefox); await new Promise(resolve => setTimeout(resolve, everyMs))) {
      if (signal?.aborted) throw coded('source_error');
      if (Date.now() > end) throw coded('browser_missing');
    }
  } finally {
    over?.();
  }
}

// What a page can use to put a window of the operating system on the screen, although the browser itself is headless.
const SYSTEM_UI = 'WebShare,EyeDropperAPI,GetDisplayMedia,WebBluetooth';

// The complete Chromium lets every page open the computer's mail program, without a click. A web handler for mailto:, as webmail sites register it,
// comes before that, so its profile gets one that leads nowhere. Pages run in the profile's own context: with a page in a context of its own Chromium
// does not end when a crash of the relay closes its control pipe. Each launch has a new profile, so nothing is shared between casts.
const NOWHERE = 'https://handler.beamos.invalid/', BLANK = 'blank';
const profiles = new Set();
process.once('exit', () => { for (const profile of profiles) try { fs.rmSync(profile, { recursive: true, force: true, maxRetries: 5 }); } catch { /* it is in the temporary folder */ } });

// After a crash the profile stays, with the cookies and cache of the page. Its name holds the id of the relay's process: one that still runs keeps its own.
function removeLeftProfiles(dir = os.tmpdir()) {
  fs.readdir(dir, (_error, names = []) => {
    for (const name of names) {
      const pid = Number(/^beamos-browser-(\d+)-/.exec(name)?.[1]);
      if (!pid) continue;
      try { process.kill(pid, 0); } catch (error) {
        if (error.code === 'ESRCH') fs.rm(path.join(dir, name), { recursive: true, force: true, maxRetries: 5 }, () => {});
      }
    }
  });
}

const CAUGHT = ['web+beamos', 'mailto'];
async function launchWithProfile(browserType, files, options) {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), `beamos-browser-${process.pid}-`));
  profiles.add(profile);
  for (const [name, text] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(path.join(profile, name)), { recursive: true });
    fs.writeFileSync(path.join(profile, name), text);
  }
  const context = await browserType.launchPersistentContext(profile, options);
  // Firefox still writes to its profile after this event, and makes the folder again. So it is removed again later, and at the end of the relay.
  context.once('close', () => {
    for (const ms of [0, 1000, 5000]) setTimeout(() => fs.rm(profile, { recursive: true, force: true, maxRetries: 5 }, error => { if (!error && ms === 5000) profiles.delete(profile); }), ms).unref();
  });
  return context;
}

function launchComplete(chromium, options) {
  return launchWithProfile(chromium, { 'Default/Preferences': JSON.stringify({ custom_handlers: { enabled: true, registered_protocol_handlers:
    CAUGHT.map(protocol => ({ protocol, url: `${NOWHERE}?u=%s`, default: true, is_confirmed: true, is_allowed_in_incognito: true, last_modified: '0', security_level: 0 })) } }) }, options);
}

// What Firefox gets beside the settings in Playwright's own playwright.cfg, which already switch off its updates, telemetry and other services.
const FIREFOX_PREFS = {
  // The filter is the only way out. Without the last three, Firefox reaches loopback directly, and its own requests go around a proxy that fails.
  'network.proxy.type': 1, 'network.proxy.http': '127.0.0.1', 'network.proxy.ssl': '127.0.0.1', 'network.proxy.no_proxies_on': '',
  'network.proxy.allow_hijacking_localhost': true, 'network.proxy.failover_direct': false, 'network.proxy.allow_bypass': false,
  // What does not use a proxy, or looks names up by itself.
  'media.peerconnection.enabled': false, 'network.webtransport.enabled': false, 'network.http.http3.enable': false, 'network.http.altsvc.enabled': false,
  'network.trr.mode': 5, 'network.dns.disablePrefetch': true,
  // No scheme opens a program, or a dialog that nobody sees. mailto: has a setting of its own, and handlers.json takes it, also without a click.
  'network.protocol-handler.external-default': false, 'network.protocol-handler.external.web+beamos': true, 'network.protocol-handler.prompt-without-user-activation': false,
  // What reaches the computer or the person in front of it, although nobody sees the browser.
  'dom.webshare.enabled': false, 'media.navigator.enabled': false, 'dom.webnotifications.enabled': false, 'geo.enabled': false, 'security.webauth.webauthn': false,
  'media.webspeech.synth.enabled': false, 'dom.webserial.enabled': false, 'dom.webmidi.enabled': false, 'print.enabled': false,
  'dom.forms.html_color_picker.enabled': true, 'widget.macos.allow-native-select': false, // Firefox's own panels instead of the system's
  'media.volume_scale': '0.0', 'media.hardwaremediakeys.enabled': false, 'media.video-wakelock': false, 'dom.screenwakelock.enabled': false,
};
const FIREFOX_WITHOUT = ['RTCPeerConnection', 'WebTransport', 'Notification', 'PublicKeyCredential', 'speechSynthesis', 'share', 'mediaDevices', 'geolocation', 'serial', 'requestMIDIAccess', 'wakeLock'];

// Playwright's own option for settings applies them only after the start, when Firefox may already have opened connections.
function launchFirefox(firefox, port, options) {
  const prefs = { ...FIREFOX_PREFS, 'network.proxy.http_port': port, 'network.proxy.ssl_port': port };
  return launchWithProfile(firefox, {
    'user.js': Object.entries(prefs).map(([name, value]) => `user_pref(${JSON.stringify(name)}, ${JSON.stringify(value)});\n`).join(''),
    'handlers.json': JSON.stringify({ defaultHandlersVersion: {}, mimeTypes: {}, schemes: Object.fromEntries(CAUGHT.map(scheme => [scheme, { action: 2, handlers: [{ name: 'nowhere', uriTemplate: `${NOWHERE}?u=%s` }] }])) }),
  }, options);
}

// The filter refuses its own address; without the proxy Firefox would reach the same port directly and get another error.
async function proveFilter(page, port) {
  const answer = await page.goto(`https://127.0.0.1:${port}/`, { timeout: 15000 }).then(() => 'opened', error => /\w+_ERROR_\w+/.exec(error.message)?.[0] ?? 'timeout');
  if (answer !== 'NS_ERROR_PROXY_FORBIDDEN') throw new Error(`filter ${answer}`);
}

async function proveWithout(page) {
  await page.goto(NOWHERE + BLANK); // some of them exist only on an https page
  const found = await page.evaluate(names => names.filter(name => name in window || name in navigator), FIREFOX_WITHOUT);
  if (found.length) throw new Error(`features ${found.join()}`);
}

// The harmless scheme goes first: without the handler, trying mailto: would itself open the mail program.
async function proveHandler(page) {
  for (const link of ['web+beamos:x', 'mailto:x']) {
    // The answer 204 ends the request as failed. Before that it is not over, and whoever gets the page would still see it end.
    const caught = page.waitForEvent('requestfailed', { predicate: request => request.url() === `${NOWHERE}?u=${encodeURIComponent(link)}`, timeout: 15000 });
    await Promise.all([caught, page.evaluate(url => { location.href = url; }, link)]);
  }
}

// BEAMOS_BROWSER_FILTER=1 sends every connection of the browser through relay-filter.cjs, for a relay that runs without the container's egress firewall.
// Any other value fails closed.
function browserFilter(env = process.env) {
  const value = env.BEAMOS_BROWSER_FILTER;
  if (value === undefined || value === '') return undefined;
  if (value !== '1') throw coded('browser_unavailable');
  return filterPort;
}

function coded(code) {
  return Object.assign(new Error(code), { code });
}

// Counts what the page received for start_failed: playlist and media replies by HTTP status, from any frame.
function countReply(diag, response, isMedia) {
  try {
    const path = new URL(response.url()).pathname.toLowerCase(), type = (response.headers()['content-type'] || '').toLowerCase(), status = response.status();
    if (path.endsWith('.m3u8') || type.includes('mpegurl')) diag.playlists[status] = (diag.playlists[status] || 0) + 1;
    else if (type.startsWith('video/') || type.startsWith('audio/') || /\.(ts|m4s|mp4|aac)$/.test(path) || isMedia()) diag.media[status] = (diag.media[status] || 0) + 1;
  } catch {}
}

// Nobody awaits this loop, so a slow or failing read cannot delay a failure.
function watchVideo(frame, diag, done) {
  const read = async () => {
    if (done()) return;
    try {
      const v = await frame.evaluate(videoState);
      if (v && !done()) diag.video = { paused: v.paused === true, readyState: Number.isInteger(v.readyState) && v.readyState >= 0 && v.readyState <= 4 ? v.readyState : null, currentTime: Number.isFinite(v.currentTime) ? v.currentTime : null };
    } catch {}
    if (!done()) setTimeout(read, 1000).unref?.();
  };
  read();
}

function videoState() {
  const v = document.querySelector('.jwplayer video') || document.querySelector('video');
  return v && { paused: v.paused, readyState: v.readyState, currentTime: v.currentTime };
}

async function allowRequest(url, { mainNavigation = false, navigateHosts, resolve = resolvesPublic } = {}) {
  if (url.startsWith('data:') || url.startsWith('blob:')) return true;
  const converted = url.replace(/^wss:/i, 'https:');
  if (checkUrl(converted)) return false;
  const { hostname } = new URL(converted);
  if (navigateHosts && mainNavigation && !navigateHosts.includes(hostname)) return false;
  try {
    return await resolve(hostname);
  } catch {
    return false;
  }
}

async function launchGuarded({ browser: name, chromium, firefox, navigateHosts, resolve = resolvesPublic, signal, diag, filter = browserFilter() }) {
  if (name !== undefined) {
    if (name !== 'firefox') throw coded('browser_unavailable');
    firefox ??= require('playwright').firefox;
    await waitForFirefox(firefox, { signal, diag });
  }
  const pendingLookups = new Map();
  const resolvePending = hostname => {
    let pending = pendingLookups.get(hostname);
    if (!pending) {
      pending = Promise.resolve().then(() => resolve(hostname)).finally(() => pendingLookups.delete(hostname));
      pendingLookups.set(hostname, pending);
    }
    return pending;
  };
  const contextOptions = { serviceWorkers: 'block', acceptDownloads: false };
  let browser, context, port, complete = false, check = 'start';
  const unavailable = error => {
    if (filter && !signal?.aborted) process.stdout.write(`${JSON.stringify({ event: 'browser_unavailable', browser: firefox ? 'firefox' : 'chromium', check, ...(check !== 'start' && { reason: String(error?.message).split('\n')[0].slice(0, 200) }) })}\n`);
    return coded('browser_unavailable');
  };
  try {
    let channel = browserChannel();
    if (channel === 'chromium' && !firefox && !unpacked(chromium)) channel = undefined; // an app that had the shell keeps using it until then
    complete = channel === 'chromium' && !firefox;
    if (filter && firefox && !unpacked(firefox)) throw coded('browser_unavailable'); // the app may be unpacking it now
    if (filter) port = await filter();
    // <-loopback> also sends loopback and link-local addresses to the filter, which Chromium would otherwise reach directly.
    const args = filter ? [...CHROME_ARGS, `--proxy-server=http://127.0.0.1:${port}`, '--proxy-bypass-list=<-loopback>'] : CHROME_ARGS;
    if (complete) context = await launchComplete(chromium, { ...contextOptions, headless: true, chromiumSandbox: true, args: [...args, '--autofill-server-url=https://localhost/', `--disable-blink-features=${SYSTEM_UI}`], env: browserEnv(), channel });
    else if (firefox && filter) context = await launchFirefox(firefox, port, { ...contextOptions, headless: true, env: browserEnv() });
    browser = context ? context.browser() : firefox
      ? await firefox.launch({ headless: true, env: browserEnv(), firefoxUserPrefs: { 'media.peerconnection.enabled': false } })
      : await chromium.launch({ headless: true, chromiumSandbox: true, args, env: browserEnv(), ...(channel && { channel }) });
  } catch (error) {
    throw unavailable(error);
  }
  if (signal?.aborted) {
    await browser.close().catch(() => {});
    throw coded('source_error');
  }
  signal?.addEventListener('abort', () => browser.close().catch(() => {}), { once: true });
  try {
    let page = context?.pages()[0];
    if (firefox && filter) {
      check = 'filter';
      await proveFilter(page, port);
      page.on('filechooser', () => {}); // with a listener Playwright takes the file dialog, which would be the system's
    }
    context ??= await browser.newContext(contextOptions);
    // Playwright does not call route handlers for redirect hops and Chrome re-resolves DNS, so this guard is best-effort and the container egress firewall, or the filter, is the real boundary.
    await context.route('**/*', async route => {
      const req = route.request();
      if (req.url() === NOWHERE + BLANK) return route.fulfill({ contentType: 'text/html', body: '<!doctype html>' }).catch(() => {});
      if (req.url().startsWith(NOWHERE)) return route.fulfill({ status: 204 }).catch(() => {}); // the page stays as it is
      let mainNavigation = false;
      if (req.isNavigationRequest()) {
        try { mainNavigation = req.frame() === page?.mainFrame(); } catch { mainNavigation = false; }
      }
      const ok = await allowRequest(req.url(), { mainNavigation, navigateHosts, resolve: resolvePending });
      await (ok ? route.continue() : route.abort('blockedbyclient')).catch(() => {});
    });
    await context.routeWebSocket(() => true, async ws => {
      if (await allowRequest(ws.url(), { resolve: resolvePending })) ws.connectToServer();
      else await ws.close().catch(() => {});
    });
    page ??= await context.newPage();
    if (firefox && filter) {
      check = 'features';
      await proveWithout(page);
      check = 'handler';
      await proveHandler(page);
      await page.goto('about:blank');
    }
    if (complete) {
      check = 'handler';
      await proveHandler(page);
      await (await context.newCDPSession(page)).send('WebAuthn.enable'); // passkeys use a virtual device that is empty, not a dialog of the system
    }
    context.on('page', p => { if (p !== page) p.close().catch(() => {}); });
    diag?.mark?.('browser');
    return { browser, context, page, close: async () => { await browser.close().catch(() => {}); } };
  } catch (error) {
    await browser.close().catch(() => {});
    throw unavailable(error);
  }
}

const PROBE_LIMITS = { frames: 16, scan: 64, videos: 8, sources: 8, urlLength: 2048, depth: 4, nodes: 10000, shadowRoots: 32, shadowScan: 32 };
const DISCOVERY = { maxSeen: 32, maxNetwork: 24, maxFrames: 4, maxCandidates: 8, maxClicks: 3, settleMs: 3000 };
const AD_URL = /(^|[/._-])(ads?|adserver|advert\w*|doubleclick|imasdk|preroll|vast|vpaid)([/._-]|$)/i;

function adUrl(u) {
  try { const x = new URL(u); return AD_URL.test(x.hostname + x.pathname); } catch { return false; }
}

// Runs inside each frame: reports each of the largest few videos (light DOM and open shadow roots) with its visible area, an ad hint
// and the HLS URLs it names, and starts each visible, non-ended paused light-DOM video once, muted, through the standard media API (source-less lazy players included).
// It reports how many such players are waiting, and when limits.clicks > 0 it may also press the big Play button of a recognised player (video.js, JW Player, Plyr, MediaElement) once,
// and only if the player holds exactly one visible video that is not playing, exactly one enabled button that is not ad, consent or
// gate UI, and the button's centre is not covered by anything else. These are heuristics on page-controlled markup, so a hostile page can
// still dress an ad or gate as a player; popups it opens are closed by launchGuarded. The page can tamper with anything here, so Node revalidates every value it returns and caps clicks itself.
// shortcut: this runs in the page's main world, so a page that overrides builtins can defeat the in-page caps and send a large result; Chromium's 512 MB heap bounds it. Use an isolated world if Playwright exposes one.
function probeFrame(limits) {
  try {
    const played = Symbol.for('beamos.played');
    const pressed = Symbol.for('beamos.pressed');
    const PLAYERS = [['.video-js', '.vjs-big-play-button'], ['.jwplayer', '.jw-display-icon-display'], ['.plyr', '.plyr__control--overlaid'], ['.mejs__container', '.mejs__overlay-button']];
    const AD = /(^|[-_])(ads?|advert\w*|preroll|ima)([-_]|$)/i;
    const GATE = /\b(consent|cookies?|accept|agree|privacy|age|adults?|confirm|verify|log ?in|sign ?(in|up)|subscribe|register|captcha|premium|unlock|ads?|advert\w*|skip)\b/i;
    const area = el => {
      const r = el.getBoundingClientRect();
      const s = getComputedStyle(el);
      return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && Number(s.opacity) !== 0 ? r.width * r.height : 0;
    };
    const adHint = el => {
      // Crosses shadow boundaries, so a video inside a shadow root inherits its host's ad classes.
      for (let e = el, i = 0; e && i < 4; e = e.parentElement || e.getRootNode().host, i++) {
        if (String(e.id + ' ' + (e.getAttribute('class') || '')).split(/\s+/).some(t => AD.test(t))) return true;
      }
      return false;
    };
    const light = document.querySelectorAll('video');
    const scanned = [];
    for (let i = 0; i < light.length && i < limits.scan; i++) scanned.push({ v: light[i], shadow: false });
    // Videos inside open shadow roots (nested too), breadth first within a node, root and video budget of their own, so neither
    // a huge page nor many hidden shadow videos can starve the light DOM scan. Closed roots are not reachable and are not attempted.
    // A tree walker visits one element at a time, so the node budget bounds the work and nothing page-sized is materialised.
    const roots = [document];
    let nodes = 0, shadowVideos = 0;
    // Its own guard: a page whose shadowRoot getter throws or returns a non-node loses only the shadow scan, not the light videos.
    try {
      for (let r = 0; r < roots.length && nodes < limits.nodes; r++) {
        const walker = document.createTreeWalker(roots[r], NodeFilter.SHOW_ELEMENT);
        for (let el = walker.nextNode(); el && nodes < limits.nodes; el = walker.nextNode(), nodes++) {
          if (el.shadowRoot && roots.length <= limits.shadowRoots) roots.push(el.shadowRoot);
          if (r > 0 && el.tagName === 'VIDEO' && shadowVideos < limits.shadowScan) { shadowVideos++; scanned.push({ v: el, shadow: true }); }
        }
      }
    } catch {}
    // Rank the bounded scan before keeping the top few, so hidden videos early in the DOM cannot starve a visible one.
    for (const e of scanned) e.area = e.v.ended ? 0 : area(e.v);
    // Every HLS URL an element names: the selected resource, the src attribute (currentSrc can mask it with a fallback), and the
    // lazy-loading data-src and data-hls attributes, resolved against the element's base URL. A lazy attribute counts only when its
    // URL looks like a playlist (.m3u8); the type attribute vouches only for the real source. Node rechecks every URL.
    const hlsUrls = (el, out) => {
      const mpegurl = String(el.getAttribute('type') || '').toLowerCase().includes('mpegurl');
      for (const [raw, lazy] of [[el.currentSrc, false], [el.getAttribute('src'), false], [el.getAttribute('data-src'), true], [el.getAttribute('data-hls'), true]]) {
        if (out.length > limits.sources) return;
        const value = String(raw || '').trim();
        if (!value || value.length > limits.urlLength) continue;
        let url;
        try { url = new URL(value, el.baseURI).href; } catch { continue; }
        if (url.length <= limits.urlLength && (/\.m3u8(?:$|[?#])/i.test(url) || (mpegurl && !lazy)) && !out.includes(url)) out.push(url);
      }
    };
    const videos = [];
    for (const { v, area: a, shadow } of scanned.sort((x, y) => y.area - x.area).slice(0, limits.videos)) {
      const srcs = [];
      for (const el of [v, ...Array.from(v.querySelectorAll('source')).slice(0, limits.sources)]) hlsUrls(el, srcs);
      videos.push({ area: a, ad: adHint(v), srcs });
      // Shadow-root videos are read only, never started.
      if (a > 0 && !shadow && v.paused && !v[played]) {
        v[played] = true;
        v.muted = true;
        try { v.play()?.catch(() => {}); } catch {}
      }
    }
    let clicked = 0, waiting = 0;
    for (const [box, button] of PLAYERS) {
      for (const player of Array.from(document.querySelectorAll(box)).slice(0, limits.videos)) {
        if (player[pressed]) continue;
        const vs = player.querySelectorAll('video');
        const bs = player.querySelectorAll(button);
        if (vs.length !== 1 || bs.length !== 1) continue; // ambiguous player
        const v = vs[0], b = bs[0];
        if ((!v.paused && v.currentSrc) || v.ended || !area(v) || !area(player) || !area(b)) continue;
        if (b.disabled || b.getAttribute('aria-disabled') === 'true' || b.closest('a, form, dialog, [role="dialog"], [aria-modal="true"]')) continue;
        if (adHint(player) || adHint(b) || GATE.test(String(b.textContent || '') + ' ' + String(b.getAttribute('aria-label') || '') + ' ' + String(b.getAttribute('title') || ''))) continue;
        const r = b.getBoundingClientRect();
        const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        if (!hit || !b.contains(hit)) continue; // covered by an overlay, or outside the viewport
        if (clicked >= limits.clicks) { waiting++; continue; }
        player[pressed] = true;
        clicked++;
        b.click();
      }
    }
    return { videos, clicked, waiting };
  } catch {
    return { videos: [], clicked: 0, waiting: 0 };
  }
}

function clean(n) {
  return typeof n === 'number' && Number.isFinite(n) && n > 0 ? n : 0;
}

// Runs in a parent frame on an iframe element: its visible area, and whether its centre is really this iframe (not covered).
function iframeView(el) {
  const r = el.getBoundingClientRect();
  const s = getComputedStyle(el);
  const area = r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && Number(s.opacity) !== 0 ? r.width * r.height : 0;
  return { area, hit: area > 0 && document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2) === el };
}

// A frame's content is only as visible as the iframes holding it: the smallest ancestor iframe area caps it, and a hidden one zeroes it.
// `hit` is true only when every ancestor iframe's centre is uncovered; player controls are pressed only in such frames.
async function frameClip(frame) {
  let clip = Infinity, hit = true;
  try {
    for (let f = frame, depth = 0; f.parentFrame(); f = f.parentFrame()) {
      if (++depth > PROBE_LIMITS.depth) return { clip: 0, hit: false };
      const el = await f.frameElement();
      let view;
      try { view = await el.evaluate(iframeView); } finally { el.dispose().catch(() => {}); }
      clip = Math.min(clip, clean(view?.area));
      hit &&= view?.hit === true;
      if (!clip) return { clip: 0, hit: false };
    }
  } catch {
    return { clip: 0, hit: false };
  }
  return { clip, hit };
}

// Probes the first frames, including embedded player iframes. Returns the DOM candidates that pass the static URL check,
// each with its video's visible area, each frame's largest visible video area (for ranking playlists seen on the network),
// and how many player controls were pressed. At most `clicks` presses are allowed in this pass, one per frame, and only in uncovered
// frames listed in `waiting` (those whose previous probe found a pressable player), so frames without a player never use the budget.
// `waiting` is updated in place for the next pass.
async function probeFrames(page, { clicks = 0, waiting = new WeakSet() } = {}) {
  const frames = page.frames().slice(0, PROBE_LIMITS.frames);
  const clips = await Promise.all(frames.map(frameClip));
  let budget = clicks;
  const allowed = frames.map((f, i) => (clips[i].hit && waiting.has(f) && budget > 0 ? (budget--, 1) : 0));
  const raw = await Promise.all(frames.map((f, i) => f.evaluate(probeFrame, { ...PROBE_LIMITS, clicks: allowed[i] }).catch(() => null)));
  const clicked = raw.reduce((n, r, i) => n + Math.min(allowed[i], clean(r?.clicked) ? 1 : 0), 0);
  const results = raw.map(r => (Array.isArray(r?.videos) ? r.videos : []));
  raw.forEach((r, i) => { if (clean(r?.waiting)) waiting.add(frames[i]); else waiting.delete(frames[i]); });
  const found = [];
  const areas = new Map();
  results.forEach((list, i) => {
    let best = 0;
    for (const entry of list.slice(0, PROBE_LIMITS.videos)) {
      const area = Math.min(clean(entry?.area), clips[i].clip);
      best = Math.max(best, area);
      for (const url of Array.isArray(entry?.srcs) ? entry.srcs.slice(0, PROBE_LIMITS.sources + 1) : []) {
        if (typeof url === 'string' && url.length <= PROBE_LIMITS.urlLength && checkUrl(url) === null) found.push({ url, area, ad: entry.ad === true, frame: frames[i] });
      }
    }
    areas.set(frames[i], best);
  });
  return { found, areas, clicked };
}

// Collects playlist candidates from the network and the DOM of every frame until the deadline, or settleMs after the first one,
// and returns them deduplicated, largest visible player first, likely ads last. Node validates each before any media is used.
async function discoverCandidates({ url, chromium, timeoutMs = 30000, probeMs = 1000, settleMs = DISCOVERY.settleMs, resolve, signal, diag, onCandidate }) {
  const g = await launchGuarded({ chromium, resolve, signal, diag });
  const seen = new Map();
  let firstAt = 0, clicks = 0;
  const waiting = new WeakSet();
  // Largest area seen per URL and per frame across passes, so one pass where frames errored or navigated does not erase the ranking.
  const domArea = new Map(), frameArea = new Map();
  // Network playlists may fill only part of the set, so a flood of requests cannot crowd out URLs named by a visible video.
  const add = (u, { frame = null, ad = false, network = false } = {}) => {
    let c = seen.get(u);
    if (!c) {
      if (seen.size >= (network ? DISCOVERY.maxNetwork : DISCOVERY.maxSeen)) return;
      c = { order: seen.size, frames: new Set(), ad: adUrl(u) };
      seen.set(u, c);
      firstAt ||= Date.now();
      diag?.mark?.('playlist');
      if (!c.ad && !ad) onCandidate?.(u);
    }
    if (frame && c.frames.size < DISCOVERY.maxFrames) c.frames.add(frame);
    c.ad ||= ad;
  };
  let over = false, timer, end;
  const stopped = new Promise(r => {
    end = () => { over = true; r(); };
    timer = setTimeout(end, timeoutMs);
    signal?.addEventListener('abort', end, { once: true });
  });
  const until = p => Promise.race([p, stopped]);
  try {
    if (signal?.aborted) return [];
    g.page.on('response', response => {
      try {
        if (response.url().length > PROBE_LIMITS.urlLength) return;
        const u = new URL(response.url());
        const status = response.status();
        if (checkUrl(response.url()) !== null || status < 200 || status > 299) return;
        const type = (response.headers()['content-type'] || '').toLowerCase();
        if (!u.pathname.toLowerCase().endsWith('.m3u8') && !type.includes('mpegurl')) return;
        let frame = null;
        try { frame = response.frame(); } catch {}
        add(response.url(), { frame, network: true });
      } catch {}
    });
    g.page.goto(url, { waitUntil: 'domcontentloaded', timeout: timeoutMs }).then(() => diag?.mark?.('page'), () => {});
    while (!over && !(firstAt && Date.now() - firstAt >= settleMs)) {
      await until(new Promise(r => setTimeout(r, firstAt ? Math.min(probeMs, Math.max(0, firstAt + settleMs - Date.now())) : probeMs)));
      if (over) break;
      const pass = await until(probeFrames(g.page, { clicks: DISCOVERY.maxClicks - clicks, waiting }).catch(() => null));
      if (!pass || over) continue;
      clicks += pass.clicked;
      for (const c of pass.found) {
        add(c.url, { ad: c.ad, frame: c.frame });
        if (seen.has(c.url)) domArea.set(c.url, Math.max(domArea.get(c.url) ?? 0, c.area));
      }
      // Bounded by the frames a page can churn through in the deadline: at most PROBE_LIMITS.frames per pass.
      for (const [f, a] of pass.areas) frameArea.set(f, Math.max(frameArea.get(f) ?? 0, a));
    }
    if (signal?.aborted) return [];
    return rank(seen, { found: [...domArea].map(([u, area]) => ({ url: u, area })), areas: frameArea });
  } finally {
    over = true;
    clearTimeout(timer);
    signal?.removeEventListener('abort', end);
    await g.close();
  }
}

// Scores each candidate by the probes' largest areas: its own video's area when the DOM names it, otherwise (a playlist seen only on the network)
// the largest video in the frame that loaded it. Candidates that look like ads sort after every other candidate, whatever their area.
function rank(seen, { found, areas }) {
  const dom = new Map();
  for (const c of found) dom.set(c.url, Math.max(dom.get(c.url) ?? 0, c.area));
  const scored = [...seen].map(([u, c]) => {
    let score = dom.get(u) ?? 0;
    let ad = c.ad;
    for (const f of c.frames) {
      if (!dom.has(u)) score = Math.max(score, areas.get(f) ?? 0);
      try { ad ||= adUrl(f.url()); } catch {}
    }
    return { u, order: c.order, score, ad };
  });
  return scored.sort((a, b) => a.ad - b.ad || b.score - a.score || a.order - b.order).slice(0, DISCOVERY.maxCandidates).map(c => c.u);
}

async function discoverHls(opts) {
  return (await discoverCandidates(opts))[0] ?? null;
}

module.exports = { FIREFOX_PREFS, waitForFirefox, removeLeftProfiles, allowRequest, launchGuarded, discoverHls, discoverCandidates, probeFrames, rank, PROBE_LIMITS, DISCOVERY, browserEnv, browserChannel, browserFilter, CHROME_ARGS, countReply, watchVideo };

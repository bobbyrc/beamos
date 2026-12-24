// Integration tests for beamos.yaml running in a real Home Assistant container.
// Run through run.sh, which starts fake-relay.cjs and the container.
'use strict';
const { test, before, beforeEach } = require('node:test');
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');

const HA = 'http://127.0.0.1:18123';
const RELAY = 'http://127.0.0.1:18799';
const CONTAINER = process.env.BEAMOS_HA_CONTAINER;
if (!CONTAINER) throw new Error('run via run.sh: BEAMOS_HA_CONTAINER (this run\'s container ID) is not set');
const LIVING = 'media_player.living_room';
const EXPECTED_VLC =
  'vlc-x-callback://x-callback-url/stream?url=' +
  'http%3A%2F%2F192.0.2.10%3A18763%2Fabc123%2Flive.m3u8';

let token;

async function ha(method, path, body) {
  const res = await fetch(HA + path, {
    method,
    headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await res.text();
  if (!res.ok) throw new Error(`${method} ${path} ${JSON.stringify(body)} -> ${res.status}: ${text}`);
  return text ? JSON.parse(text) : null;
}

async function callService(domain, service, data) {
  return ha('POST', `/api/services/${domain}/${service}`, data);
}

async function state(entityId) {
  return (await ha('GET', `/api/states/${entityId}`)).state;
}

async function getToken() {
  const onboard = await fetch(HA + '/api/onboarding/users', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      client_id: HA + '/',
      name: 't',
      username: 't',
      password: 't-password-123',
      language: 'en',
    }),
  });
  if (!onboard.ok) throw new Error(`onboarding failed: ${onboard.status} ${await onboard.text()}`);
  const { auth_code } = await onboard.json();
  const res = await fetch(HA + '/auth/token', {
    method: 'POST',
    body: new URLSearchParams({ grant_type: 'authorization_code', code: auth_code, client_id: HA + '/' }),
  });
  if (!res.ok) throw new Error(`token exchange failed: ${res.status}`);
  return (await res.json()).access_token;
}

// Some data (notifications, traces) is not in states; read it over the websocket API.
function wsRequest(payload) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(HA.replace('http', 'ws') + '/api/websocket');
    const timer = setTimeout(() => { ws.close(); reject(new Error('websocket timeout')); }, 10000);
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === 'auth_required') {
        ws.send(JSON.stringify({ type: 'auth', access_token: token }));
      } else if (msg.type === 'auth_invalid') {
        clearTimeout(timer); ws.close(); reject(new Error('websocket auth invalid'));
      } else if (msg.type === 'auth_ok') {
        ws.send(JSON.stringify({ id: 1, ...payload }));
      } else if (msg.id === 1) {
        clearTimeout(timer); ws.close();
        if (msg.success) resolve(msg.result);
        else reject(new Error(JSON.stringify(msg.error)));
      }
    };
    ws.onerror = () => { clearTimeout(timer); reject(new Error('websocket error')); };
  });
}

function notifications() {
  return wsRequest({ type: 'persistent_notification/get' });
}

async function notificationMessage() {
  const all = await notifications();
  return all.find((n) => n.notification_id === 'beamos')?.message ?? '';
}

async function waitNotification(pattern) {
  let last = '';
  for (let i = 0; i < 50; i++) {
    last = await notificationMessage();
    if (pattern.test(last)) return last;
    await new Promise((r) => setTimeout(r, 300));
  }
  assert.fail(`notification did not match ${pattern}; last was: ${JSON.stringify(last)}`);
}

async function relayCall(path, body) {
  const res = await fetch(RELAY + path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body ?? {}),
  });
  return res.json();
}

async function setScenario(name) {
  await relayCall('/_scenario', { name });
}

async function relayState() {
  return (await fetch(RELAY + '/_log')).json();
}

async function relayLog() {
  return (await relayState()).requests;
}

// HA's own status sensor polls GET /streams/current every 30 s, so "no relay requests"
// means no POST or DELETE; any GET seen during a refusal test comes from the sensor.
function castRequests(requests) {
  return requests.filter((r) => r.method !== 'GET');
}

// The scoped stop must name the stream in the query. HA's Jinja urlencode leaves "/" unencoded,
// so compare the decoded query value rather than the raw string.
function assertScopedStop(entry, id) {
  const url = new URL(entry.path, 'http://relay.invalid');
  assert.equal(url.pathname, '/streams/current');
  assert.equal(url.searchParams.get('streamId'), id, `DELETE path was ${entry.path}`);
  assert.equal(entry.status, 200);
  // The relay sees a literal "/" here (HTTP client normalises %2F in queries), so check HA's rendered URL in its log.
  const logged = spawnSync('podman', [
    'exec', CONTAINER, 'sh', '-c', 'grep "Calling delete" /config/home-assistant.log | tail -n 1',
  ], { encoding: 'utf8' }).stdout.trim();
  const query = logged.split('streamId=')[1]?.split(' ')[0];
  assert.equal(query, encodeURIComponent(id), `HA logged DELETE was: ${logged}`);
}

async function setUrl(value) {
  await callService('input_text', 'set_value', { entity_id: 'input_text.livestream_url', value });
}

async function setLastPlay(value) {
  await callService('input_text', 'set_value', { entity_id: 'input_text.last_play_media', value });
}

async function lastPlay() {
  return state('input_text.last_play_media');
}

async function setTvState(which, option) {
  await callService('input_select', 'select_option', { entity_id: `input_select.${which}_state`, option });
}

async function dismissNotification() {
  await callService('persistent_notification', 'dismiss', { notification_id: 'beamos' });
}

// The REST call returns when the script run finishes (script mode single, direct call).
async function runScript(player) {
  await callService('script', 'cast_livestream', { player });
}

before(async () => {
  for (let i = 0; i < 180; i++) {
    try {
      const res = await fetch(HA + '/api/onboarding');
      if (res.ok) break;
    } catch {}
    await new Promise((r) => setTimeout(r, 1000));
  }
  token = await getToken();
  for (let i = 0; i < 120; i++) {
    try {
      await state('input_select.office_state');
      await state('input_text.last_play_media');
      await state('script.cast_livestream');
      break;
    } catch {}
    await new Promise((r) => setTimeout(r, 1000));
  }
}, { timeout: 400000 });

beforeEach(async () => {
  await setLastPlay('none');
  await setTvState('living_room', 'idle');
  await setTvState('office', 'idle');
  await dismissNotification();
});

test('ready: plays the relay playlist in VLC on the player', { timeout: 60000 }, async () => {
  await setScenario('ready');
  await setUrl('https://example.com/watch/x');
  await runScript(LIVING);

  assert.equal(await lastPlay(), `url|${EXPECTED_VLC}`);
  const reqs = await relayLog();
  const post = reqs.find((r) => r.method === 'POST' && r.path === '/streams');
  assert.ok(post, 'POST /streams was sent');
  assert.deepEqual(post.body, { url: 'https://example.com/watch/x' });
  assert.equal(post.auth, 'Bearer test-token');
  assert.ok(!reqs.some((r) => r.method === 'DELETE'), 'no DELETE on success');
});

test('never ready: gives up after about 90 seconds, stops the relay, plays nothing', { timeout: 150000 }, async () => {
  await setScenario('never');
  await setUrl('https://example.com/watch/x');
  const t0 = Date.now();
  await runScript(LIVING);
  const elapsed = (Date.now() - t0) / 1000;

  assert.ok(elapsed >= 85 && elapsed <= 110, `script took ${elapsed} s`);
  assert.equal(await lastPlay(), 'none');
  const relay = await relayState();
  const last = castRequests(relay.requests).at(-1);
  assert.equal(last.method, 'DELETE');
  assert.equal(last.method, 'DELETE');
  assertScopedStop(last, relay.issued[0]);
  await waitNotification(/90 seconds/);
});

test('fail: relay reports source_unavailable, stream is stopped, nothing plays', { timeout: 60000 }, async () => {
  await setScenario('fail');
  await setUrl('https://example.com/watch/x');
  await runScript(LIVING);

  assert.equal(await lastPlay(), 'none');
  const relay = await relayState();
  const del = relay.requests.find((r) => r.method === 'DELETE');
  assert.ok(del, 'DELETE was sent');
  assertScopedStop(del, relay.issued[0]);
  await waitNotification(/source is unavailable/);
});

test('busy: relay already has a stream, cast is refused without stopping it', { timeout: 60000 }, async () => {
  await setScenario('busy');
  await setUrl('https://example.com/watch/x');
  await runScript(LIVING);

  await waitNotification(/already running/);
  const reqs = await relayLog();
  assert.ok(!reqs.some((r) => r.method === 'DELETE'), 'no DELETE sent');
  assert.equal(await lastPlay(), 'none', 'play_media was not called');
});

test('disallowed player: no relay requests, refused', { timeout: 60000 }, async () => {
  await setScenario('ready');
  await setUrl('https://example.com/watch/x');
  await runScript('media_player.kitchen');

  assert.equal(castRequests(await relayLog()).length, 0);
  await waitNotification(/not an allowed player/);
});

test('TV active: playing player is refused, no relay requests', { timeout: 60000 }, async () => {
  await setScenario('ready');
  await setUrl('https://example.com/watch/x');
  await setTvState('living_room', 'playing');
  await runScript(LIVING);

  assert.equal(castRequests(await relayLog()).length, 0);
  await waitNotification(/playing/);
});

test('empty URL: refused, no relay requests', { timeout: 60000 }, async () => {
  await setScenario('ready');
  await setUrl('');
  await runScript(LIVING);

  assert.equal(castRequests(await relayLog()).length, 0);
  await waitNotification(/empty/);
});

test('stop: beamos_stop sends DELETE to the relay', { timeout: 60000 }, async () => {
  await setScenario('ready');
  await callService('script', 'beamos_stop', {});

  const reqs = await relayLog();
  const del = reqs.find((r) => r.method === 'DELETE');
  assert.ok(del, 'DELETE was sent');
  assert.equal(del.path, '/streams/current', 'manual stop has no streamId query');
  assert.equal(del.auth, 'Bearer test-token');
  assert.equal(del.status, 200);
});

test('status sensor: ready state without playlist URL in attributes', { timeout: 60000 }, async () => {
  await setScenario('ready');
  await setUrl('https://example.com/watch/x');
  await runScript(LIVING);
  await callService('homeassistant', 'update_entity', { entity_id: 'sensor.beamos_status' });

  const sensor = await ha('GET', '/api/states/sensor.beamos_status');
  assert.equal(sensor.state, 'ready');
  const dump = JSON.stringify(sensor.attributes);
  assert.ok(!dump.includes('playlistUrl'), dump);
  assert.ok(!dump.includes('abc123'), dump);
});

test('relay rejects start with blocked_address: safe message, nothing plays, no DELETE', { timeout: 60000 }, async () => {
  await setScenario('rejectstart');
  await setUrl('https://example.com/watch/x');
  await runScript(LIVING);

  await waitNotification(/blocked address/);
  assert.equal(await lastPlay(), 'none');
  assert.ok(!(await relayLog()).some((r) => r.method === 'DELETE'), 'no DELETE sent');
});

test('relay error that is not a known code: shown as unknown error, free text not shown', { timeout: 60000 }, async () => {
  await setScenario('garbage');
  await setUrl('https://example.com/watch/x');
  await runScript(LIVING);

  const msg = await waitNotification(/unknown error/);
  assert.ok(!msg.includes('secret.example'), `notification leaked relay text: ${msg}`);
});

test('replaced during wait: script stops without touching the new stream', { timeout: 60000 }, async () => {
  await setScenario('replace');
  await setUrl('https://example.com/watch/x');
  await runScript(LIVING);

  await waitNotification(/stopped or replaced/);
  assert.equal(await lastPlay(), 'none', 'play_media was not called');
  const relay = await relayState();
  assert.ok(!relay.requests.some((r) => r.method === 'DELETE'), 'no DELETE at all');
  assert.equal(relay.streamId, 'replacement-B/1', 'relay still has the replacement stream');
  assert.equal(relay.state, 'ready');
});

test('TV becomes busy during wait: relay stream stopped by scoped DELETE, nothing plays', { timeout: 60000 }, async () => {
  await setScenario('slowready');
  await setUrl('https://example.com/watch/x');
  const cast = runScript(LIVING);
  await new Promise((r) => setTimeout(r, 2000));
  await setTvState('living_room', 'playing');
  await cast;
  await setTvState('living_room', 'idle');

  assert.equal(await lastPlay(), 'none', 'play_media was not called');
  const relay = await relayState();
  const del = relay.requests.find((r) => r.method === 'DELETE');
  assert.ok(del, 'DELETE was sent');
  assertScopedStop(del, relay.issued[0]);
  await waitNotification(/became playing/);
});

test('stream disappears during wait: script stops, nothing plays, no DELETE', { timeout: 60000 }, async () => {
  await setScenario('vanish');
  await setUrl('https://example.com/watch/x');
  await runScript(LIVING);

  await waitNotification(/stopped or replaced/);
  assert.equal(await lastPlay(), 'none', 'play_media was not called');
  assert.ok(!(await relayLog()).some((r) => r.method === 'DELETE'), 'no DELETE sent');
});

test('office player works: plays the relay playlist on Office', { timeout: 60000 }, async () => {
  await setScenario('ready');
  await setUrl('https://example.com/watch/x');
  await runScript('media_player.office');

  assert.equal(await lastPlay(), `url|${EXPECTED_VLC}`);
});

test('202 without a stream ID: refused, nothing plays, no DELETE', { timeout: 60000 }, async () => {
  await setScenario('noid');
  await setUrl('https://example.com/watch/x');
  await runScript(LIVING);

  await waitNotification(/stream ID/);
  assert.equal(await lastPlay(), 'none');
  assert.ok(!(await relayLog()).some((r) => r.method === 'DELETE'), 'no DELETE sent');
});

test('secrets hygiene: HA log and saved traces contain no token or playlist id', { timeout: 60000 }, async () => {
  const out = spawnSync('podman', [
    'exec', CONTAINER, 'sh', '-c',
    'cat /config/home-assistant.log; cat /config/.storage/trace.saved_traces 2>/dev/null',
  ], { encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 }).stdout ?? '';
  assert.ok(out.length > 0, 'could not read the HA log');
  assert.ok(!out.includes('test-token'), 'log contains the relay token');
  assert.ok(!out.includes('abc123'), 'log contains the playlist id');

  const traces = await wsRequest({ type: 'trace/list', domain: 'script' });
  const ids = traces.map((t) => t.item_id);
  console.log(`trace/list script: ${traces.length} traces, item_ids ${JSON.stringify(ids)}`);
  assert.ok(!ids.includes('cast_livestream'), `trace/list returned cast_livestream traces: ${JSON.stringify(ids)}`);
});

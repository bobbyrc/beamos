# Plugins

A plugin adds support for a source: the links it accepts, how it finds the stream, and any extra API routes. The relay core accepts only what plugins claim, so without a plugin it accepts no link at all (unless `BEAMOS_PUBLIC_HTTPS=1`, see below).

## 1. What a plugin is

A plugin is a directory. It is either built in (in the plugins directory, section 3) or installed from the Plugins tab (in the installed store, section 3):

```text
plugins/<name>/
  beamos-plugin.json  manifest: required to install from the Plugins tab (see Manifest)
  relay.cjs           relay half: loaded by the service (Node, CommonJS)
  relay/              helper files for relay.cjs
  web/plugin.py       web half: loaded by the web controller
```

- The name must match `^[a-z][a-z0-9-]{0,31}$`.
- Either half may be missing. A directory with only `web/plugin.py` is not loaded by the relay.

### Manifest

`beamos-plugin.json` sits at the plugin's root:

```json
{"name": "hello", "title": "Hello", "description": "One sentence.", "apiVersion": 1}
```

- `name` matches the name rule above and is the directory name.
- `title` is 1 to 40 characters. `description` is 0 to 200 characters. Neither may contain control characters.
- Unknown keys are ignored.
- The manifest is required to install a plugin from the Plugins tab. Built-in plugins do not need one.

## 2. Trust

A plugin is code you run. It runs with the full rights of the program that loads it. It is not sandboxed. The symlink check (section 3) catches mistakes, such as a link that points outside the directory. It does not stop a hostile plugin. The relay half runs in the relay and can read the relay token. The web half runs in the web program and can read the relay token, the saved TV credentials, the password hash and the GitHub sign-in. Anyone who is signed in can install code from the Plugins tab, without entering the password again. The password and every signed-in browser therefore protect code execution on the server, not only casting: use a strong password, and do not leave a signed-in browser open to others. Install only code you have read. The tab shows the exact commit it found, so read that commit first.

## 3. Loading

Two sources:

- **Built-in**: the service reads `BEAMOS_PLUGINS_DIR` if it is set (it must be an absolute path). Otherwise it reads `plugins/` beside `service.cjs`. In the image this is `/app/plugins`, layered into the image (section 6).
- **Installed**: `<BEAMOS_PLUGIN_STORE>/installed/<name>/`, put there from the Plugins tab (section 6). `BEAMOS_PLUGIN_STORE` must be an absolute path, read by both programs. Unset: no installed plugins, and the tab says that installing is not set up on this server.

Rules:

- Built-in plugins load once, at startup, in name order. Installed plugins load at startup too, and again on each reload (below).
- Order: built-in plugins first, then installed ones, each in name order. Core offers a link or a choice to them in that order.
- A built-in plugin with the same name as an installed one wins. The installed one is not loaded and is reported with the error `a built-in plugin has this name`. `GET /plugins` then lists both entries.
- Files directly in a plugins directory are ignored. Only directories are plugins.
- A missing plugins directory is fine: the service starts with no plugins.
- A directory with no `relay.cjs` is not loaded (web-only plugin). The symlinks of a built-in one are still checked, before any plugin code runs.
- A problem with a built-in plugin stops the service before it listens. It prints one line and exits with code 2:

```text
Plugin error: plugin "<name>": <reason>
```

  The reason is the first line of the error. Problems include a bad name, a symlink that leaves the plugins directory (a link into another plugin is allowed), a wrong or missing `apiVersion`, a `create` that throws or does not return an object, a bad route, and a route that clashes with a core route or another plugin's route.
- An installed plugin that fails to load never stops either program. It is skipped, and its error is shown in the Plugins tab and in `GET /plugins`. The error is one line, with no path outside the plugin and no secret. The relay logs `plugin_skipped` with `plugin` and `error`, and every other plugin loads. If the store cannot be read at all, the relay logs `plugins_unreadable` and runs without installed plugins.
- For an installed plugin the same checks apply. A symlink in an installed plugin must stay inside that plugin's own directory, and a route that clashes skips the plugin (section 4). The relay does not read the manifest; the web program checks it when it installs.
- This covers loading only. A plugin that later throws outside a call from core (a timer, an unhandled promise) or calls `process.exit` still ends the program, as any code in it would.

Reload (`POST /plugins/reload`, see [docs/relay.md](docs/relay.md#api)):

- The relay closes the installed plugins (`close()`, at most 5 seconds each, in parallel), drops their modules from Node's module cache, reads `installed/` again, and swaps link handling, choices and routes in one step. Requests for a stream or a plugin route wait for a running reload. Reloads never overlap; a second one waits. Built-in plugins are not reloaded.
- So `close()` must stop timers, sockets and browsers, because the program keeps running.
- Limit: only CommonJS code is dropped from the module cache. Code loaded with `import()`, and a changed `package.json` inside the plugin, need a relay restart.

## 4. Relay contract

`relay.cjs` exports `apiVersion: 1` and `create(core)`. `core` is the object in section 5. A plugin gets core only through that object. It does not require core files by path.

Minimal working example. It accepts one site's watch pages and relays the playlist the link points to:

```js
// plugins/example/relay.cjs
module.exports = {
  apiVersion: 1,
  create(core) {
    return {
      parseSource(url) {
        const u = new URL(url);
        if (u.hostname !== 'site.example' || !/^\/watch\/[a-z0-9-]{1,64}$/.test(u.pathname)) return null;
        return { kind: 'example', url: u.href };
      },
      open({ source, onSegment, onError, signal }) {
        return core.relayCandidates({ candidates: [source.url], fetch: core.fetch, onSegment, onError, signal });
      },
    };
  },
};
```

`create` returns an object (the instance). Each member is optional, but `parseSource` or `resolveChoice` needs `open`.

| Member | Called with | Must return |
| --- | --- | --- |
| `parseSource(url, { publicHttps })` | a link from a `POST /streams` with `url` | a source object, or `null`/`undefined` to let the next plugin, then the core rule, try it |
| `resolveChoice(id)` | the `choiceId` of a `POST /streams`, which core has checked to be 32 lowercase hex | a source object, or `null`/`undefined` |
| `open({ source, onSegment, onError, signal, diag })` | the source the plugin returned | a handle with `close()`, or a promise for one |
| `routes` | (see below) | an array of routes |
| `close()` | at shutdown (core waits a short time for it), and before a reload of installed plugins (core waits at most 5 seconds for each, in parallel) | anything |

Rules:

- `parseSource` and `resolveChoice` must answer synchronously. A promise would be taken for a source.
- Core checks the link before any plugin sees it: it must be a string of at most 2048 characters, `https:`, with no credentials and no port. Only then does a plugin get it.
- Core gates nothing on `BEAMOS_PUBLIC_HTTPS` for a plugin's own sources, choices or routes. The plugin decides, with `core.publicHttps`. The container isolation in [docs/relay.md](docs/relay.md#residual-risks-and-isolation-requirements) applies to every page or address a plugin opens.
- Core asks plugins in the order of section 3 and uses the first source returned. The source owns the stream: its `open` is called again on recovery, with the same source. Core never calls another plugin's `open` for it.
- Two streams can run at once, one for a TV and one for a browser. So `open` can be called while a handle from an earlier call is still in use, also with the same source. Keep the state of a stream in its own call, not in the instance.
- The source object is passed back to `open` as is, except three optional string fields: `provider`, `event` and `server`. Core removes them before `open` and uses them for logs only. Core cuts each to 80 characters and removes anything that looks like a URL or a host.
- `source.kind` is logged as is. It must be a short label, never a URL.
- A throw from `parseSource` or `resolveChoice` gets `400 unsupported_url`. A throw from `open`, or a rejected promise from it, gives the stream a failure with the thrown `code` (mapped as in the error list below), or `source_error` without one.

### `open`

- `source`: what the plugin returned.
- `onSegment({ bytes, duration, discontinuity, backlog })`: `bytes` is a Buffer of MPEG-TS, `duration` is in seconds, `discontinuity` is true at a break in the media, and `backlog` is true for media that was already listed when the source started. Core does not check the bytes; `core.isMpegTs` does. Backlog fills the playlist but is not evidence that the feed is live: only a new segment is. Core makes the stream ready after 3 segments with at least one new.
- `onError(code)`: ends this run. If the stream was ready, core recovers (calls `open` again with the same source). Otherwise the start fails with `code`.
- `signal`: aborts when the stream stops or restarts. Stop all work when it aborts.
- `diag` (optional object). Setting `diag.stage` (for example `'page'`, `'player'`, `'media'`) makes a failed start log one `start_failed` line with that stage, `playlists` and `media` (objects of HTTP status to count), `backlog`, `fresh` and `video`. Core sets `diag.done` when the stream is ready. Core makes a new `diag` for each run. Starts that do not set a stage log no `start_failed`. `diag.mark(name)` records when a start first reached a step, for the `start_timing` line in [docs/relay.md](docs/relay.md). A name is 1 to 20 lowercase letters or underscores, and a start keeps at most 16; core ignores any other. Never use text from a page. Core marks `segment` itself. Pass `diag` on to `launchGuarded`, `findCandidates` and `relayCandidates` to have them mark their steps.

Error codes for `onError` and for a thrown `code`. Any other code is reported as `source_error`:

`startup_timeout`, `stream_stale`, `source_error`, `source_unavailable`, `no_stream_found`, `encrypted_media`, `unsupported_media`, `not_live`, `blocked_address`, `browser_unavailable`, `browser_missing`.

### `routes`

A route is `{ method, path, handler }`:

- `method`: `'GET'` or `'POST'`.
- `path`: a string starting with `/`, or a RegExp without the `g` or `y` flag. A string must match the path exactly. A RegExp is tested against the whole path.
- `handler({ match, payload })`: `match` is the RegExp match array, or `null` for a string path. `payload` is the parsed JSON body of a POST, or `null` when the body is not valid JSON. Return, or resolve to, `{ status = 200, json, headers }` or `{ status = 200, body: Buffer, headers }`. For `body`, core adds `content-length`.
- A handler that throws or rejects drops the connection without a response, so catch what you expect to fail.

Core handles these itself, before any plugin route:

- 401: no or wrong bearer token. Every route needs the token, including plugin routes.
- 404: no route matches the path.
- 405: the path matches, but not for this method. The response has an `allow` header.
- 413: a POST body over 4 KiB. The connection is closed.
- 415: a POST whose content type is not JSON.

Clash rules. Built-in plugins are checked at startup. An installed plugin is checked when it loads, and is skipped with an error if it clashes:

- A plugin route may not match or overlap a core path (for example `/streams`, a player or playlist path of any stream, or `/plugins` and `/plugins/reload`, which no plugin can claim). Core checks its own routes first, so an overlap would not be served anyway, but it is refused.
- A route may not clash with a built-in plugin's route or an earlier installed plugin's route. Two plugins may not have the same method and an overlapping path. The same path with a different method is allowed. Two RegExp paths are compared by their text only, so patterns that differ in text but match the same path are not detected; the plugin first in load order then answers.

## 5. The `core` object

`createCore({ publicHttps })` returns this frozen object. Each row is what a plugin can rely on.

| Member | Arguments | Result and guarantees |
| --- | --- | --- |
| `publicHttps` | none | `true` when `BEAMOS_PUBLIC_HTTPS=1`. |
| `fetch(url, { maxBytes })` | a URL and a byte cap | Resolves `{ url, status, contentType, body }` (`body` a Buffer). One shared fetcher. Only `https:` on port 443, no credentials, public addresses only. The connection goes only to the address that passed the check. Each redirect is checked again, up to 3. Timeout 10 seconds. Rejects with `err.code`: `blocked_url`, `blocked_address`, `too_many_redirects`, `timeout`, `too_large`, `fetch_failed`, or `http_status` (with `err.status`). |
| `checkUrl(url)` | a URL | `null` when the URL is allowed, otherwise `'blocked_url'` or `'blocked_address'`. It checks the text only; it does not look up DNS. It allows only `https:` and port 443. Refuses `localhost`, single-label names and internal suffixes such as `.local`. |
| `isMpegTs(buffer)` | a Buffer | `true` when the buffer is a non-empty whole number of 188-byte packets, each starting with `0x47`. |
| `LIMITS` | none | `{ playlistBytes, segmentBytes, maxVariants, maxSegments, startSegments }`: playlist 1 MiB, segment 12 MiB, and the other caps of the HLS reader. |
| `SEGMENT_LIMIT` | none | 12: how many recent segments a source should hold at most. Core holds no more backlog than this. The playlist window is longer and belongs to core. |
| `passiveHls({ onSegment, onError })` | two callbacks | Returns a reader that is fed what the page's own player loads: `wantsPlaylist(url, frame)`, `playlist(url, frame, text)`, `wantsSegment(url, frame)`, `uniquePath(url, frame)`, `segment(url, frame, body)` and `close()`. The first valid unencrypted live playlist locks the source by exact URL and frame. Only segments that playlist lists are passed on, in media-sequence order, each once. Nothing is fetched by the reader. `frame` is any object, compared by identity. |
| `playwright()` | none | Returns the `playwright` module, loaded on first call. |
| `launchGuarded({ browser, chromium, firefox, navigateHosts, resolve, signal, diag })` | `browser: 'firefox'` or a browser module, optional hostnames, a resolver, an abort signal, an optional diag object | Starts Chromium (sandbox on) or Firefox (with `browser: 'firefox'`, or if `firefox` is given) with an allowlisted environment, so no secret reaches it. Every request and WebSocket goes through the address rules. Service workers, downloads and popups are blocked. If `navigateHosts` is an array, main-frame navigation to any other hostname is refused. Resolves `{ browser, context, page, close }`. Rejects with `browser_unavailable` if the browser does not start, or `source_error` if already aborted. Playwright does not check redirect hops inside the browser, so the container's network rules are the real limit. |
| `countReply(diag, response, isMedia)` | a diag object, a Playwright response, a function | Adds one playlist reply to `diag.playlists[status]`, or one media reply to `diag.media[status]`. Never throws. |
| `watchVideo(frame, diag, done)` | a frame, a diag object, a function returning true when finished | Reads the first video element once a second into `diag.video` (`paused`, `readyState`, `currentTime`) until `done()` is true. Not awaited. |
| `findCandidates({ url, chromium, discover, signal, timeoutMs, diag, onCandidate })` | a page URL and options | Loads the page once in the guarded browser and resolves the playlist URLs found, best first. Only URLs that pass `checkUrl`, no duplicates, at most 4. `chromium` defaults to Playwright's Chromium. The optional `onCandidate(url)` is called while the page is still being searched, for each playlist URL first seen that does not look like an ad; such a URL is not checked or ranked yet. Rejects with `source_error` if aborted. |
| `relayCandidates({ candidates, fetch, onSegment, onError, signal, stallMs, relay, diag })` | candidate playlist URLs, best first, and the callbacks | Reads all candidates at the same time and uses the best one that proves live. A candidate is used only after every better one has failed, and only after it showed 3 new segments, or 6 different ones with at least 1 new if it had been running for 2 minutes, or 1 new when no other is left. One that shows no different segment for `stallMs` (20 seconds by default) fails. Media from two candidates is never mixed. Resolves a handle, or rejects with `no_stream_found` (no candidates) or the first candidate's code. `fetch` defaults to a new fetcher, `relay` to the core HLS relay. A `relay` of your own is called once per candidate with `{ url, fetch, history, firstBody, onSegment, onError }`; it may ignore `history` (how many listed segments to start from) and `firstBody` (the playlist, if already read). Only the core relay marks a stream as already running, so candidates of your own `relay` always need 3 new segments while another is left. |
| `cancellable(handle, signal)` | a handle with `close()`, a signal | Closes the handle when the signal aborts. If already aborted, closes it and rejects with `source_error`. Returns the handle. |

Firefox: the opt-in Chrome image (`Containerfile.chrome`) also holds Playwright's own Firefox, as a second browser a plugin may use, because a plugin cannot install programs itself. The default image does not. The desktop app downloads it when a page first needs it. A plugin starts it with `core.launchGuarded({ browser: 'firefox', signal, diag })`:

- Firefox is there: it starts.
- In the desktop app, and not there: the call waits for the download. Pass `diag`, which tells the stream that it waits, so that the time does not count against the start. Pass `signal`, which ends the wait when the stream stops. After 10 minutes it rejects with `browser_missing`; the download goes on.
- In an image without Firefox: it rejects at once with `browser_unavailable`. An older core does the same, so one `catch` that falls back to Chromium covers both. Do not fall back after `source_error` or `browser_missing`.

A plugin can also check that `core.playwright().firefox.executablePath()` exists and pass `{ firefox: core.playwright().firefox }`. That never waits and never causes a download. In the desktop app it is refused with `browser_unavailable` until the download is complete.

## 6. Installing

### From the Plugins tab

Open the **Plugins** tab of the web page (top level, beside Watch and Settings). Paste a GitHub link. The tab shows what the plugin is and the exact commit it found, and you confirm by choosing Install. Update and remove are in the same tab. Installing needs no image rebuild, no container restart and no new sign-in. Installed plugins are kept in the store (section 3). Read the commit before you confirm: it is code with the full rights of the programs that load it (section 2).

For a private repository, sign in to GitHub in the Plugins tab and choose which repositories Beamos may read. The sign-in is saved by the web program in its state volume (`beamos-web-state`), not in the plugin store.

### By layering an image

Install a plugin by layering its relay half on a core image. Copy the plugin's `relay.cjs` and `relay/` into `/app/plugins/<name>`, owned by root and not writable by the runtime user (uid 10001). The core images contain no plugin.

Example `Containerfile.relay` for `plugins/<name>`, built on the core relay image:

```dockerfile
ARG BASE_IMAGE=localhost/beamos:latest
FROM ${BASE_IMAGE}
COPY --chown=0:0 relay.cjs /app/plugins/<name>/relay.cjs
COPY --chown=0:0 relay /app/plugins/<name>/relay
RUN chmod -R a+rX,go-w /app/plugins
```

Build it with the plugin directory as the context:

```sh
podman build -f plugins/<name>/Containerfile.relay --build-arg BASE_IMAGE=localhost/beamos:<tag> -t localhost/beamos:<tag>-<name> plugins/<name>
```

See `deploy/README.md` (section 4) for tagging and installing the image.

## Web half

The web controller's side of this contract is documented by the web project: see `web/README.md`.

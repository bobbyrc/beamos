# Plugins

A plugin adds support for a source: the links it accepts, how it finds the stream, and any extra API routes. The relay core accepts only what plugins claim, so without a plugin it accepts no link at all (unless `BEAMOS_PUBLIC_HTTPS=1`, see below).

## 1. What a plugin is

A plugin is a directory in the plugins directory:

```text
plugins/<name>/
  relay.cjs      relay half: loaded by the service (Node, CommonJS)
  relay/         helper files for relay.cjs
  web/plugin.py  web half: loaded by the web controller
```

- The name must match `^[a-z][a-z0-9-]{0,31}$`.
- Either half may be missing. A directory with only `web/plugin.py` is not loaded by the relay.

## 2. Trust

A plugin is code you run. It runs with the full rights of the program that loads it. It is not sandboxed. The symlink check (section 3) catches mistakes, such as a link that points outside the directory. It does not stop a hostile plugin. Install only code you have read.

## 3. Loading

- The service reads `BEAMOS_PLUGINS_DIR` if it is set (it must be an absolute path). Otherwise it reads `plugins/` beside `service.cjs`.
- Plugins load once, at startup, in name order.
- Files directly in the plugins directory are ignored. Only directories are plugins.
- A missing plugins directory is fine: the service starts with no plugins.
- A directory with no `relay.cjs` is not loaded (web-only plugin). Its symlinks are still checked, before any plugin code runs.
- Any problem stops the service before it listens. It prints one line and exits with code 2:

```text
Plugin error: plugin "<name>": <reason>
```

  The reason is the first line of the error. Problems include a bad name, a symlink that leaves the plugins directory (a link into another plugin is allowed), a wrong or missing `apiVersion`, a `create` that throws or does not return an object, a bad route, and a route that clashes with a core route or another plugin's route.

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
| `close()` | at shutdown | anything; core waits a short time for it |

Rules:

- `parseSource` and `resolveChoice` must answer synchronously. A promise would be taken for a source.
- Core checks the link before any plugin sees it: it must be a string of at most 2048 characters, `https:`, with no credentials and no port. Only then does a plugin get it.
- Core gates nothing on `BEAMOS_PUBLIC_HTTPS` for a plugin's own sources, choices or routes. The plugin decides, with `core.publicHttps`. The container isolation in [docs/relay.md](docs/relay.md#residual-risks-and-isolation-requirements) applies to every page or address a plugin opens.
- Core asks plugins in name order and uses the first source returned. The source owns the stream: its `open` is called again on recovery, with the same source. Core never calls another plugin's `open` for it.
- The source object is passed back to `open` as is, except three optional string fields: `provider`, `event` and `server`. Core removes them before `open` and uses them for logs only. Core cuts each to 80 characters and removes anything that looks like a URL or a host.
- `source.kind` is logged as is. It must be a short label, never a URL.
- A throw from `parseSource` or `resolveChoice` gets `400 unsupported_url`. A throw from `open`, or a rejected promise from it, gives the stream a failure with the thrown `code` (mapped as in the error list below), or `source_error` without one.

### `open`

- `source`: what the plugin returned.
- `onSegment({ bytes, duration, discontinuity, backlog })`: `bytes` is a Buffer of MPEG-TS, `duration` is in seconds, `discontinuity` is true at a break in the media, and `backlog` is true for media that was already listed when the source started. Core does not check the bytes; `core.isMpegTs` does. Backlog fills the playlist but is not evidence that the feed is live: only a new segment is. Core makes the stream ready after 3 segments with at least one new.
- `onError(code)`: ends this run. If the stream was ready, core recovers (calls `open` again with the same source). Otherwise the start fails with `code`.
- `signal`: aborts when the stream stops or restarts. Stop all work when it aborts.
- `diag` (optional object). Setting `diag.stage` (for example `'page'`, `'player'`, `'media'`) makes a failed start log one `start_failed` line with that stage, `playlists` and `media` (objects of HTTP status to count), `backlog`, `fresh` and `video`. Core sets `diag.done` when the stream is ready. Core makes a new `diag` for each run. Starts that do not set a stage log no `start_failed`.

Error codes for `onError` and for a thrown `code`. Any other code is reported as `source_error`:

`startup_timeout`, `stream_stale`, `source_error`, `source_unavailable`, `no_stream_found`, `encrypted_media`, `unsupported_media`, `not_live`, `blocked_address`, `browser_unavailable`.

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

Clash rules, checked at startup:

- A plugin route may not match or overlap a core path (for example `/streams`, or a player or playlist path of any stream). Core checks its own routes first, so an overlap would not be served anyway, but it is refused.
- Two plugins may not have the same method and an overlapping path. The same path with a different method is allowed. Two RegExp paths are compared by their text only, so patterns that differ in text but match the same path are not detected; the plugin first in name order then answers.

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
| `launchGuarded({ chromium, firefox, navigateHosts, resolve, signal })` | a browser module, optional hostnames, a resolver, an abort signal | Starts Chromium (sandbox on) or Firefox (if `firefox` is given) with an allowlisted environment, so no secret reaches it. Every request and WebSocket goes through the address rules. Service workers, downloads and popups are blocked. If `navigateHosts` is an array, main-frame navigation to any other hostname is refused. Resolves `{ browser, context, page, close }`. Rejects with `browser_unavailable` if the browser does not start, or `source_error` if already aborted. Playwright does not check redirect hops inside the browser, so the container's network rules are the real limit. |
| `countReply(diag, response, isMedia)` | a diag object, a Playwright response, a function | Adds one playlist reply to `diag.playlists[status]`, or one media reply to `diag.media[status]`. Never throws. |
| `watchVideo(frame, diag, done)` | a frame, a diag object, a function returning true when finished | Reads the first video element once a second into `diag.video` (`paused`, `readyState`, `currentTime`) until `done()` is true. Not awaited. |
| `findCandidates({ url, chromium, discover, signal, timeoutMs })` | a page URL and options | Loads the page once in the guarded browser and resolves the playlist URLs found, best first. Only URLs that pass `checkUrl`, no duplicates, at most 4. `chromium` defaults to Playwright's Chromium. Rejects with `source_error` if aborted. |
| `relayCandidates({ candidates, fetch, onSegment, onError, signal, stallMs, relay })` | candidate playlist URLs and the callbacks | Relays the candidates in order. A candidate is used only after it proves live (3 new segments, or 1 for the last candidate), within `stallMs` (20 seconds by default). Media from two candidates is never mixed. Resolves a handle, or rejects with `no_stream_found` (no candidates) or the first candidate's code. `fetch` defaults to a new fetcher, `relay` to the core HLS relay. |
| `cancellable(handle, signal)` | a handle with `close()`, a signal | Closes the handle when the signal aborts. If already aborted, closes it and rejects with `source_error`. Returns the handle. |

## 6. Installing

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

# Relay reference

## Service

Requires Node.js 20 or newer. Then:

```sh
npm ci
npx playwright install chromium
node service.cjs
```

The Chromium download is the bundled build the service uses. It is separate from Google Chrome.

The Fire TV player page uses hls.js 1.7.5, an Apache-2.0 library installed through npm and served from `node_modules/hls.js/dist/hls.min.js`. Its licence is `node_modules/hls.js/LICENSE`, and the image carries it.

| Variable | Required | Meaning |
| --- | --- | --- |
| `BEAMOS_HOST` | yes | IPv4 address to bind. `0.0.0.0` only when set explicitly, for example inside an isolated container. |
| `BEAMOS_BASE_URL` | yes | LAN origin used in links, e.g. `http://192.168.1.20:18763`. No path, no trailing slash, never `0.0.0.0`. |
| `BEAMOS_TOKEN` | yes | API bearer token, at least 32 characters. Supply it as a runtime secret, such as a podman secret of type env. Never put it in files or logs. |
| `BEAMOS_PUBLIC_HTTPS` | no | Only the value `1` enables public HTTPS pages and direct HLS. Leave it unset unless the isolation requirements below are verified. The shipped config leaves it unset. |
| `BEAMOS_HLS_LOG` | no | Only the value `1` logs one `hls_request` line per HLS playlist or segment request, and one for each `GET` of the Fire TV player page (`kind` `page`), with the client address, method, status, whether a Range header was sent, and the User-Agent cut to 80 characters; never the token or path. For diagnosing a TV that will not play; leave it unset otherwise. |
| `BEAMOS_API_SOCKET` | no | Absolute path of an extra private Unix control socket, e.g. `/run/beamos/api.sock`. |
| `BEAMOS_BROWSER_CHANNEL` | no | Unset: Playwright's bundled Chromium. `chrome`: Google Chrome stable at `/opt/google/chrome` (set by `Containerfile.chrome`). `chromium`: Playwright's complete Chromium (set by the desktop app), which must be installed next to or instead of the headless shell; until it is, the relay uses the shell. Any other value fails every browser launch with `browser_unavailable`. |
| `BEAMOS_BROWSER_FILTER` | no | Unset: the browser connects directly, and the container's egress firewall is its limit. `1`: every connection of the browser goes through a filter inside the relay, for running without such a container. See [Without a container](#without-a-container). Any other value fails every browser launch with `browser_unavailable`. |
| `BEAMOS_BROWSER_WANTED` | no | Absolute path of a file that the relay makes when a page needs Firefox and Playwright's Firefox is not installed. Whoever started the relay then installs it, and the relay waits up to 10 minutes. The desktop app sets it. Unset: such a start fails with `browser_unavailable`. |
| `BEAMOS_PORT` | no | TCP port of the relay. Unset: 18763. `BEAMOS_BASE_URL` must name the same port. Leave it unset in the container, whose firewall lets only 18763 in. |
| `BEAMOS_TCP_VIDEO_ONLY` | no | Only the value `1` turns it on, and it needs `BEAMOS_API_SOCKET`. The TCP port then serves the TV's playlist, segments and player page, and answers 404 to everything else, with or without the token. The API, the stream for a browser and plugin routes are on the socket only. For an app whose relay is on the home network only because a TV fetches the video. |
| `BEAMOS_PLUGINS_DIR` | no | Absolute path of the built-in plugins directory. Unset: `plugins/` beside `service.cjs`. A missing directory means no built-in plugins. |
| `BEAMOS_PLUGIN_STORE` | no | Absolute path of the plugin store. Its `installed/` directory holds the plugins installed from the Plugins tab. Unset: no installed plugins. See [PLUGINS.md](../PLUGINS.md#3-loading). |

The service listens on TCP port 18763 unless `BEAMOS_PORT` is set. Apart from the optional control socket, service mode writes no files.

The service logs JSON lines to stdout. `stream_requested` carries `kind`; for a plugin's choice it also carries `provider`, `eventName` and `server`, and the `start_failed` line carries the same three. When a plugin's browser capture fails to start (including `startup_timeout`), one `start_failed` line follows the `state` line with `error`, `stage` (the last one reached, as the plugin reports it), `elapsedMs`, `playlists` and `media` (replies the page received, counted by HTTP status), `backlog` and `fresh` segments, and, when the plugin reports it, `video` (`paused`, `readyState`, `currentTime`). No URL, host, header or page text is logged, and strings are cut to 80 characters. Starts that do not report a stage (direct HLS and generic page discovery) log no `start_failed`. Example line:

```json
{"event":"start_failed","error":"no_stream_found","stage":"media","elapsedMs":45210,"playlists":{"200":4},"media":{"403":6},"backlog":0,"fresh":0,"provider":"Example TV","eventName":"Evening News","server":"HD","video":{"paused":true,"readyState":0,"currentTime":0}}
```

A `screen` line follows each change of the [screen](#screens): `screen` is `starting`, `reconnecting` or `null`.

Every start that becomes ready or fails also logs one `start_timing` line: `result` (`ready` or the error code), `kind`, and `ms`, the milliseconds from the accepted request to the first time each step was reached. A start that is stopped logs none, and neither does a recovery. The time with `waitingFor` is left out, and one `waiting` line with `for` (`browser`) is logged when it begins. The steps are `fetched` (the link was read), `browser` (the browser is open), `page` (the page's document is loaded), `playlist` (the first playlist was seen), `candidates` (the page search is over), `segment` (the first segment, which may be from a candidate that is not used), `accepted` (a candidate was chosen), `screen` (a viewer asked for the playlist and got the starting screen) and `total`. A direct playlist link has only `fetched`, `playlist`, `segment`, `screen` and `total`. A plugin may add steps of its own (see [PLUGINS.md](../PLUGINS.md#open)). Example line:

```json
{"event":"start_timing","result":"ready","kind":"public","ms":{"fetched":410,"browser":520,"page":1010,"playlist":1900,"segment":3400,"candidates":5600,"accepted":5610,"total":8000}}
```

An installed plugin that fails to load logs `plugin_skipped` with `plugin` and `error`. A store that cannot be read logs `plugins_unreadable`. See [PLUGINS.md](../PLUGINS.md#3-loading).

When `BEAMOS_API_SOCKET` is set, the same authenticated API (same bearer token, same streams and `streamId` rules) is also served on that Unix socket, for a trusted local controller such as the web GUI. The socket never serves the playlists and segments that need no token, or the Fire TV player page; it does serve [the stream for a browser](#the-stream-for-a-browser), which needs one. Home Assistant and the Apple TV, which fetches the playlist directly, keep using TCP, and `playlistUrl` still uses `BEAMOS_BASE_URL`. Startup fails, and TCP is not left listening, if the socket directory is not owned by the service user with mode 0700, if the path holds anything other than a stale socket owned by the service user, or if another process is listening on it. A stale socket left by a crash is replaced. The socket is created with mode 0600 and removed on shutdown. On Windows it is a named pipe instead, `\\.\pipe\<name>`: other users of the computer can see its name and connect, but not send anything or open a second pipe with that name. Startup fails if the name is in use. Use a new random name for every start.

## API

Every API request needs `Authorization: Bearer <token>` and uses JSON. The playlist and segment URLs below need no auth.

| Request | Result |
| --- | --- |
| `POST /streams` with `{"url": "..."}` | 202 with the new stream. 409 if a stream is starting, ready or recovering. A running stream is never replaced. 400 `invalid_request` or `unsupported_url`. 413 if the body is over 4 KiB. 415 if the content type is not JSON. |
| `POST /streams` with `{"choiceId": "<id>"}` | Starts a server from a plugin's listing by sending its `id` as `choiceId`. Send exactly one of `choiceId` or `url`. Invalid or expired choices fail closed. |
| `GET /streams/current` | 200 with the current stream. |
| `DELETE /streams/current` | 200 and idle. Calling it when idle is harmless. |
| `DELETE /streams/current?streamId=<id>` | Stops only that stream. 409 with the current body if the id does not match. |
| `POST`, `GET` and `DELETE` on `/streams/device` | The same three for the second stream, the one [a browser plays](#the-stream-for-a-browser). |
| `GET /streams/device/<streamId>/live.m3u8` and `/<n>.ts` | The playlist and segments of that stream. 404 unless it is running and the id is its current one. |
| `GET /clients` | Returns `{"clients": null}` or `{"clients": ["<IPv4 or CIDR>", ...]}`. |
| `GET /buffer` | The memory for the stored video, in MB: `{"megabytes": null or a number, "inUse", "automatic", "min", "max", "automaticSeconds", "maxSeconds", "bitsPerSecond", "unlistedSeconds"}`. `megabytes` is the size that was set, `null` for Automatic. `automaticSeconds` and `maxSeconds` are the longest window with Automatic and with a set size. `bitsPerSecond` is the bit rate of the stored video without the clips of a [screen](#screens), and `unlistedSeconds` the length of the 6 stored segments that are no longer listed. Both are `null` while there is less than 20 seconds of video. See [Playlist](#playlist). |
| `PUT /buffer` with `{"megabytes": null}` or `{"megabytes": 512}` | Sets the size, also for a running stream, and returns the same body as `GET`. 400 `{"error":"invalid_request"}` unless it is `null` or a whole number from `min` to `max`. Held in memory only, and `null` after a start. |
| `GET /plugins` | 200 `{"plugins": [{"name", "source": "built-in" or "installed", "loaded": true or false, "error": string or null}]}`, in name order. Lists only plugins with a relay half. |
| `POST /plugins/reload` (no body) | Reloads the installed plugins and returns the same body. 409 `{"error":"busy"}` unless the state of both streams is `idle` or `failed`. Reloads never overlap; a second one waits. |
| `PUT /clients` with `{"clients": null}` or `{"clients": ["<IPv4 or CIDR>", ...]}` | Sets the list of addresses allowed to fetch video; returns 200 with the same body. At most 64 entries, each an IPv4 address or IPv4 CIDR. 400 `{"error":"invalid_request"}` otherwise. The list is held in memory only and is `null` after a start. When it is not `null`, a playlist or segment request from an address that matches no entry gets 403 `{"error":"forbidden"}`, and that request is not logged with its path token. The API routes above are never restricted by this list. |

A plugin, built in or installed, can add more authenticated routes, and it supplies the listings that `choiceId` refers to. Without one, any other path answers 404 and every `choiceId` gets 400 `unsupported_url`. See PLUGINS.md.

### Current stream response

```json
{"state": "ready", "error": null, "streamId": "3f9c2a1e7b04d8a6c5e91f20", "playlistUrl": "http://192.168.1.20:18763/<token>/live.m3u8"}
```

`state` is `idle`, `starting`, `ready`, `recovering` or `failed`. `streamId` is present in every non-idle state and stays the same through recovery. `playlistUrl` appears only when `state` is `ready`. `earlyPlaylistUrl` appears only while `state` is `starting`: it is the same playlist, for a client that wants to open its player before the stream is ready and show the [starting screen](#screens). `waitingFor` is `browser` while the start waits for the desktop app to download a browser, and absent otherwise. That time does not count against the start, and there is no `earlyPlaylistUrl` meanwhile. `screen` is `starting` or `reconnecting` while that screen is in the playlist instead of the source's video, and absent otherwise. `player` appears only after a Fire TV page has reported, and clears when the stream ends or changes. It holds `peer`, `page`, `state` (`loading`, `playing`, `buffering`, `paused`, `error` or `left`), `position`, `muted`, `visible`, `fullscreen`, `recoveries` and `ageMs`. The web controller reads it; the browser never receives it.

**Fire TV player page.** The relay serves the page a Fire TV opens, on its TCP listener only, at `/<token>/player`, with its script at `/<token>/player.js`, hls.js at `/<token>/hls.js`, and a report route, `POST /<token>/player/status`. The token is the stream's own link token, so these need no bearer token. The routes check in order: a client outside the allowed list gets 403, a wrong method 405, and a token that is not the live stream's 404. The report is JSON of at most 512 bytes with exactly the keys above; anything else gets 400, and a success gets 204. A report is ignored (still with 204) when the stored report comes from the same address, has a larger page load time, and arrived under 15 seconds ago, so an old tab cannot speak over the page that replaced it. Every one of the four responses has `cache-control: no-store`, `x-content-type-options: nosniff` and `referrer-policy: no-referrer`, and none has a CORS header. The page also has a `content-security-policy`.

### The stream for a browser

The relay runs up to two streams at once, with different sources: the one for a TV (`/streams` and `/streams/current`) and one that a browser plays through the web program (`/streams/device`). Neither changes or ends the other. They share the plugins, the address checks and the bearer token. The second one differs in this:

- It has no address that works without the token, so its replies have no `playlistUrl` or `earlyPlaylistUrl`, and the list of allowed clients does not apply. Its playlist can be read as soon as it is `starting`. It is served over TCP and over the socket.
- It ends after 45 seconds without a playlist or segment request, also while it is starting. A closed browser tab says nothing, and a paused player in a browser goes on asking.
- It holds at most 128 MB of video, or the set buffer size if that is smaller, and lists 120 seconds. That is on top of the buffer of the TV stream, which is the only one that `GET /buffer` describes.
- Browsers that watch it together count as one viewer for the [reconnecting screen](#screens).
- Its log lines have `"for": "device"`, also the `hls_request` ones, where the client is the web program.

Start a stream and read its state:

```sh
export BEAMOS_TOKEN=...   # from your secret store, not from a file in the repo
curl -s -X POST http://192.168.1.20:18763/streams \
  -H "Authorization: Bearer $BEAMOS_TOKEN" -H 'content-type: application/json' \
  -d '{"url":"https://site.example/watch/1"}'
curl -s http://192.168.1.20:18763/streams/current -H "Authorization: Bearer $BEAMOS_TOKEN"
```

Error codes, set in `error` when `state` is `failed`:

- `startup_timeout`: no readiness within 75 seconds.
- `stream_stale`: segments stopped and recovery did not bring them back, or they stopped too often (see [Screens](#screens)).
- `source_error`: the source failed in a way that has no more specific code.
- `source_unavailable`: the source could not be loaded.
- `no_stream_found`: the page loaded but no playable stream appeared.
- `encrypted_media`: the stream is encrypted, including DRM.
- `unsupported_media`: the stream uses a format this relay does not handle.
- `not_live`: the stream is VOD and has an end marker.
- `blocked_address`: the source resolved to a non-public address.
- `browser_missing`: the page needs a second browser, and the desktop app could not download it within 10 minutes.
- `browser_unavailable`: the browser (bundled Chromium, or the one that `BEAMOS_BROWSER_CHANNEL` names) could not start. With `chromium` also when its handler for `mailto:` does not work, see [below](#without-a-container).

Client guidance: poll `GET /streams/current` for up to 90 seconds, not counting the time with `waitingFor`. Deep-link to `playlistUrl` only when `state` is `ready` and `streamId` matches the id your POST returned. A client that opens `earlyPlaylistUrl` sooner must close its player itself if the start fails.

## Playlist

Each stream gets its own playlist at `<BEAMOS_BASE_URL>/<random>/live.m3u8`. Segment names are relative, so they resolve under the same random path. An Apple TV's player cannot send an auth header, so the playlist needs none. The random path is the only secret. It is new for each stream and returns 404 after the stream stops. Anyone on the LAN who gets the link can watch over plain HTTP, so use a trusted network. If the allowed-clients list (`/clients` above) is not `null`, only the addresses on it can fetch the playlist and its segments.

Playlist and segment responses send `access-control-allow-origin: *`, because the Chromecast receiver fetches them cross-origin. API responses do not send it. The Fire TV page is on the same origin as its playlist, so it needs no CORS header, and its routes send none.

By default the playlist lists the newest segments that together cover at least 120 seconds, or all of them while there are fewer, and never fewer than 6 when 12 are stored. The window is this long because an Apple TV refuses to pause a live stream with a short one: measured on a real Apple TV, 60 seconds was refused and 90 seconds was accepted. The relay starts each stream with an empty playlist, so pausing on an Apple TV works only once about 90 seconds have been streamed. Players still start near the live edge, at the end of the window, also when it is 30 minutes long: checked with hls.js 1.7.5 and with Apple's player on a Mac. Google documents the same for a Chromecast load without a start time, which is what Beamos sends. It is not checked on a real Chromecast or Roku, which is why only a chosen size lists more than 120 seconds.

The relay stores what the playlist lists plus 6 older segments, for a player that read the previous playlist. The stored segments of the stream for a TV fit the buffer size (for the other one see [The stream for a browser](#the-stream-for-a-browser)):

| Size | Memory | Window |
| --- | --- | --- |
| Automatic (the default) | One eighth of the memory the relay may use, at least 128 and at most 1024 MB: 384 MB in a 3 GB container | 120 seconds |
| Set with `PUT /buffer` | 64 MB up to a quarter of that memory (or up to the Automatic size, if that is more) | As long as the memory holds, at most 30 minutes |

The memory the relay may use is the container's limit or the machine's memory, whichever is smaller. The browser the relay starts shares it, hence the quarter. 1 MB is 1,048,576 bytes. The size counts the stored video only: the process itself needs about 150 MB more.

A new segment is added first, then the oldest are dropped until the rest fits, so the size is exceeded by one segment at most, for a moment. The window is limited by bytes in the same step: it is everything stored except the 6 oldest, so every segment in the current playlist is there. A segment normally leaves the playlist 6 segments before it is dropped. Only the very first one dropped, or many small ones dropped for a much larger one, can still be in the playlist a player read just before. With fewer than 12 stored (large segments, a small size) fewer older ones are kept, at least 1. The 6 newest segments always stay. At a high bitrate the window can be too short to pause on an Apple TV. A smaller size drops the oldest video at once; a larger one lengthens the window as new video arrives.

## Screens

While there is no video to show, the relay puts one of two short clips in the playlist: "Starting stream" for a viewer who opens the playlist before the stream is ready, and "Reconnecting…" when the source's video stops for too long. The clips are finished MPEG-TS files in `screens/` (made by `screens/make.sh`), so no encoder runs in the service. `relay-screens.cjs` repeats a 1.92-second loop with continuous timestamps, between a fade in (part of the first clip) and a fade out (0.64 seconds). A discontinuity marker separates a screen from the source's video. A screen starts with 3 clips, enough for a player to start, and then grows by one every 1.92 seconds.

- **Starting.** The screen starts at the first playlist request of a stream that is `starting`. Real segments that arrive meanwhile are held, and are listed together, after the fade out, when the stream becomes ready. A start that nobody watches never shows it.
- **Reconnecting.** The decision is made when a playlist request arrives. The relay follows each viewer's position: it plays on from the first segment it asked for. The screen starts if this reply has no new video, the viewer runs out before it is expected to ask again, and the source has been silent for longer than a healthy one ever is (1.1 times the seconds of video that arrive together, plus 3.2 seconds). When that last limit is less than 3 seconds away, the reply is held until then or until new video arrives. A viewer that has stopped asking is not counted. Players behind one address count as one viewer. For a viewer that never took a segment, the limit is 3 target durations plus 2 seconds, at least 12 and at most 32.
- The screen ends when the source delivers again: at the next new segment, or, after a restart of the source, when the stream is ready again.
- Clips never count as video: not for readiness, for the 20-second silence that starts a recovery, or for any limit.
- The 11th reconnecting screen within 10 minutes ends the stream with `stream_stale`.

The position is a guess. It is corrected when the viewer asks for a segment that the guess has already passed, as after a pause. Otherwise opening the player, a pause and a stall are not seen, and each makes the viewer hold more video than the relay thinks, so the screen can come a little early.

## Lifecycle

- Readiness needs at least 3 segments in the playlist, at least one of them new. Segments already in the source's playlist when the stream started (the backlog) count towards the 3, but only a new one proves the feed is live, so the backlog is held until then. Backlog before a break in the media is dropped, so playback does not start with a hole. Repeated segments are ignored. So a page that loads but never produces video, or a frozen playlist, never reports ready. If a new segment comes more than 20 seconds after the previous new one, the count starts again.
- Startup has a 75-second limit. Missing readiness by then gives `failed` with `startup_timeout`.
- A ready stream with no new segment for 20 seconds becomes `recovering`. The source restarts and the playlist continues with a discontinuity marker. A viewer who runs out of video meanwhile gets the [reconnecting screen](#screens).
- Recovery has a 45-second limit and follows the same rule, counting only segments since the restart. Anything already served, and any backlog listed before it, is dropped, so older media never follows newer. Missing readiness gives `failed` with `stream_stale`.
- No playlist or segment requests for 3 minutes makes the stream idle. `HEAD` of the player page, with which the Fire TV app asks whether the stream is still there, does not count. A paused player may ask for nothing, so once a viewer has opened the playlist the limit is the length of the listed window, if that is longer: up to 30 minutes with a set buffer size, still 3 minutes with Automatic. For [the stream for a browser](#the-stream-for-a-browser) it is 45 seconds.
- A stream lasts at most 3 hours.
- The browser runs only while a stream is active.
- Stopping a stream closes its browser at once, even while the page is still loading.
- SIGTERM or SIGINT stops both streams and exits.

## Sources

Default (`BEAMOS_PUBLIC_HTTPS` unset): without a plugin nothing is accepted. A plugin's listing and public URL playback are unavailable.

Direct URL playback accepts any public HTTPS URL on port 443. If the URL returns an HLS playlist, the relay reads it directly. Otherwise the page loads in headless Chromium only to find playlist candidates:

- Network: every `.m3u8` (or HLS content type) response any frame receives, including embedded player iframes.
- DOM: about once a second it reads the `<video>` and `<source>` elements in every frame, including videos inside open shadow roots (nested ones too; closed roots cannot be read), and takes the HTTPS port-443 playlist URLs they name: the selected source, the `src` attribute, and the lazy-loading `data-src` and `data-hls` attributes, resolved against the page's base URL. A `src` counts when its path ends in `.m3u8` (a query or fragment may follow) or its `type` is an HLS type; a lazy attribute counts only when its path ends in `.m3u8`. Shadow-root videos are only read: they are never started or clicked.
- Playback: it starts each visible, non-ended paused video once, muted, through the standard `play()` call, which covers players that load only after play.
- Player Play buttons: the only elements it ever clicks are these four player/button selector pairs: `.video-js` / `.vjs-big-play-button`, `.jwplayer` / `.jw-display-icon-display`, `.plyr` / `.plyr__control--overlaid`, `.mejs__container` / `.mejs__overlay-button`. It presses one at most once per player and 3 times per page, and only when the player holds exactly one visible video that is not playing and exactly one matching button; the button is enabled, not inside a link, form or dialog, its text, `aria-label` or `title` has no consent, cookie, age, login, sign-up, subscribe, premium, skip or ad word, neither it nor the player has an ad-like class or id, and the centre point of the button (and of every iframe holding it) hits that element rather than an overlay. The press is a script `click()`.

It keeps collecting for 3 seconds after the first candidate (or until the 30-second deadline), then ranks the candidates: by the visible area of the video that names the playlist, or, for a playlist seen only on the network, of the largest video in the frame that loaded it. A video inside an iframe counts only as large as its smallest visible ancestor iframe, and a hidden iframe counts as zero. Candidates that look like ads (ad words such as `ad`, `ads`, `advert`, `preroll`, `vast`, `vpaid`, `doubleclick` or `imasdk` in the URL or the loading frame's URL, or ad-like class or id tokens on the video or its near ancestors, including the host of the shadow root it sits in) sort after every other candidate, whatever their size. Caps: 16 frames, 64 light-DOM videos scanned per frame plus a walk of at most 10,000 elements reaching at most 32 open shadow roots and 32 shadow videos, 8 videos kept per frame, 8 `<source>` elements and 9 URLs per video, URLs up to 2048 characters, 32 distinct candidates collected (network playlists may fill only 24, so a request flood cannot crowd out URLs named by a visible video) and 8 returned; ranking uses the largest area each video and frame showed across probes. Everything the page returns is revalidated in Node, and the browser then closes.

Node compares the top 4 candidates at the same time, through the same guarded fetcher, which rechecks each address. It starts reading a candidate when the page search first sees it, unless it looks like an ad, but it decides nothing before the search is over and the ranking is known. Until a candidate is chosen, its media is held privately, at most 12 segments and 64 MB for each.

A candidate is used only once it proves live. Segments that its first playlist already listed are never enough: a dead or frozen stream lists those too.

- With no other candidate left, it must show 1 new segment.
- With others left, it must show 3 new segments with distinct bytes. If its media sequence says it had already run for 2 minutes, 6 distinct segments with at least 1 new one also do, because the relay then reads its last 5 listed segments instead of 3.
- A lower-ranked candidate, such as a likely ad, is used only after every better one has failed, however quickly it proves live itself.

A candidate that could not be loaded while the page was still being searched is tried once more afterwards. Otherwise a candidate fails when it ends (`EXT-X-ENDLIST`), is encrypted or unsupported, or shows no distinct segment for 20 seconds, which includes one that advances its sequence while repeating the same bytes. It is then closed and its media is discarded. Media from two candidates is never mixed, and a rejected candidate's late callbacks are ignored. A page's player usually loads a master playlist and then one of its quality levels. Those are one stream, so the level waits, and is tried on its own only if the master fails. If all fail, the top candidate's error is reported (`stream_stale` for one that stopped advancing). The service's 75-second startup deadline and stop still apply throughout, so on a very slow stream (long segments) the deadline can expire first and the start fails with `startup_timeout`. A page that needs a login or a challenge still ends in `no_stream_found` after 30 seconds.

Residual risk: all of this is heuristic and the page controls the markup it is judged on. A hostile or unusual page can dress an ad, a gate or another action as a recognised player button, hide ad markers, or serve an ad as live HLS in the largest visible player, and that candidate can win. A script click is untrusted, which normally stops a page from opening a popup, but that is browser policy rather than a guarantee here; popups that do open are closed at once and their navigations pass the same address guard. Everything is still confined by the request guard, the 75-second startup deadline and the container isolation below.

Supported: unencrypted MPEG-TS live HLS, and master playlists. For a master playlist the relay picks the highest-bandwidth variant that has no separate audio track. It downloads up to 3 segments at once and passes them on in playlist order; after a failed download it goes back to one at a time. Until the first new segment it reads the playlist every second, then every half target duration (1 to 10 seconds).

Rejected, each with a clear error code:

- Encrypted media (any `EXT-X-KEY` other than `NONE`) gives `encrypted_media`.
- fMP4, byte-range or low-latency parts, and non-TS segments give `unsupported_media`.
- VOD playlists with `EXT-X-ENDLIST` give `not_live`.

Beamos does not bypass DRM, logins or paywalls. It sends no cookies or credentials upstream. A stream that needs cookies from the page will fail.

## Network protections

These run inside the process. They are not a substitute for the container isolation required below.

- Node fetcher: HTTPS on port 443 only. URLs may not carry credentials. The fetcher resolves DNS itself and refuses private, loopback, link-local (including 169.254.169.254), CGNAT, multicast, reserved and IPv6 ULA or link-local addresses, including IPv4-mapped forms. It connects only to the address it checked. Each redirect is checked again, up to 3 redirects. Size caps: playlist 1 MiB, segment 12 MiB. Timeout 10 seconds.
- Chromium: the bundled build, or Google Chrome in the opt-in Chrome image, runs with its sandbox on and the same flags; neither image changes the user agent. It starts with an allowlisted environment (PATH, HOME, temp, locale, time zone, fontconfig and XDG variables), so it never sees `BEAMOS_TOKEN` or other secrets. Every request and WebSocket goes through the same address rules. Service workers, downloads and popups are blocked. QUIC and non-proxied WebRTC are disabled. A plugin can limit main-frame navigation to named hosts.
- HTTP server: 4 KiB request body cap, header and request timeouts, at most 64 connections, and a limit on the memory for stored segments (see [Playlist](#playlist)).

## Residual risks and isolation requirements

Required before `BEAMOS_PUBLIC_HTTPS=1` is used.

The discovery probe runs in the page's own JavaScript world, so a hostile page can defeat its in-page caps and return a large result; Chromium's 512 MB heap bounds it, and Node revalidates every URL.

Playwright does not intercept redirect hops inside Chromium. Chromium also looks up DNS again after the check. A hostile page can therefore still reach a private address through the browser. The fetcher checks cannot stop this, so the container egress must do it.

Run the service in a container whose egress:

- denies 10/8, 172.16/12, 192.168/16, 100.64/10, 127/8, 169.254/16, 0/8, 224/4, 240/4, fc00::/7, fe80::/10 and ff00::/8;
- denies the host's LAN address and Home Assistant;
- allows DNS to one resolver and TCP 443 to the public internet only.

Also:

- run as non-root (the Chromium sandbox refuses to start as root), with a read-only root filesystem, a tmpfs at `/tmp`, and `HOME=/tmp`;
- use `--cap-drop ALL` and `--security-opt no-new-privileges`;
- set memory to at least 1.5 GB for one stream, or 3 GB for two at once, plus pids and CPU limits;
- publish only TCP 18763, and only on the LAN interface.

Verify from inside the running container. Connections to the host LAN IP, Home Assistant, the gateway and 169.254.169.254 must fail. A public HTTPS fetch must work. Keep that output as evidence. Plugins that open pages benefit from this isolation in default mode too.

### Without a container

`BEAMOS_BROWSER_FILTER=1` gives the browser one way out: a proxy on 127.0.0.1 inside the relay. The proxy allows only TCP 443 to addresses that the fetcher would also accept, and refuses addresses in the computer's own subnets (for IPv6, at least its /64), because home devices often have public IPv6 addresses. It looks a name up once and connects to the address it checked. This covers redirects, a DNS answer that changes, WebRTC and WebTransport.

The desktop app uses the complete Chromium, not the headless shell, because some pages need parts that only it has, such as the PDF viewer. It can also reach more of the computer. So each launch gets a temporary profile with a web handler for `mailto:` that leads nowhere, because Chromium opens the mail program for any page without asking. The relay proves the handler before it opens a page, and starts no browser if it fails. For other schemes Chromium asks first, and nobody can see or answer that question. Sharing, screen capture, the eyedropper and Bluetooth are off, and passkeys use an empty virtual device. On macOS the small windows of colour and date fields can still appear when something clicks such a field.

A plugin can also start Playwright's Firefox, if it is installed. Firefox then gets a temporary profile whose settings send everything to the proxy, also loopback addresses and its own requests, and it does not connect directly when the proxy fails. WebRTC, WebTransport, HTTP/3, notifications, passkeys, speech, sharing, camera, location, serial and MIDI devices are off, and sound is muted. No scheme opens a program: `mailto:` has a web handler that leads nowhere. Before the relay opens a page, it proves that the proxy is used, that pages have none of the switched-off programming interfaces, and that the handler works. Otherwise it starts no browser. The other settings, such as those for HTTP/3 and sound, are not checked at the start.

A browser that does not start while the filter is on logs `browser_unavailable` with `browser`, `check` (`start`, `filter`, `features` or `handler`) and, except for `start`, `reason`. Example line:

```json
{"event":"browser_unavailable","browser":"firefox","check":"filter","reason":"filter NS_ERROR_NET_RESET"}
```

It is weaker than the container:

- It limits the browser only. Plugin code runs in the relay and in the controller with the rights of the user. The fetcher keeps its own checks, which do not know the computer's own subnets.
- A flaw in the browser that gives a page control of the browser process gets around it.
- It cannot recognise other private networks that use public addresses, such as a second IPv6 subnet at home, or the router's own public address.
- On macOS Firefox still tells the system that sound is playing, which keeps the computer, but not its screen, from going to sleep by itself.

## Tests

Run `npm test`. It runs the core tests and those of every plugin in `plugins/`. All tests run offline. They use no internet access, local 127.0.0.1 servers and fake browsers. The real-browser tests run only when the bundled Chromium is installed, or, with `BEAMOS_BROWSER_CHANNEL=chrome`, when `/opt/google/chrome/chrome` exists. `relay-firefox.test.cjs` runs only when Playwright's Firefox is installed (`npx playwright install firefox`), and needs `openssl`. CI runs the browser and filter tests a second time with `BEAMOS_BROWSER_CHANNEL=chromium`. They must run as a non-root user, because the sandboxed browser refuses to start as root.

The automated tests never contact a live site or a real TV. What has been checked on real TVs is listed in the known gaps of [web/README.md](../web/README.md).

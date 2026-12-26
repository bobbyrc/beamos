# Beamos web controller: spec

A private, single-user web page that starts a Beamos stream and plays it on an allowlisted
Apple TV (over AirPlay) or Chromecast. It runs in its own rootless Podman container, separate from the relay (the untrusted
headless browser), and does not depend on Home Assistant.

## Decisions

1. Python 3.12, aiohttp and pyatv (pinned to a commit of upstream pull request #2941, see `devices/airplay.py`), all inside `web/`.
2. The app serves plain HTTP on port 18764. It is published on host loopback only
   (`-p 127.0.0.1:18764:18764`) and reached through a trusted TLS terminator in front.
   `BEAMOS_WEB_ORIGIN` must be `https://…`; `http://localhost:<port>` and
   `http://127.0.0.1:<port>` are allowed for development. Cookies are always `Secure`.
3. For an Apple TV, TV state comes from the Companion protocol only (a Chromecast is read through its
   Cast protocol, see `chromecast.py`). Playback goes over AirPlay (decision 8). Busy, unknown, absent or
   ambiguous state means no launch. `python -m beamos_web diagnose` (read-only) shows the raw
   state. Observed on a real Apple TV: idle pushed flags `0x100`,
   a TV playing a video app pushed `0x7cf` (busy).
4. Only an explicitly selected TV that Companion reports as asleep is woken, and only on a user cast
   request. Readiness and busy state are checked again after waking.
5. The service returns an opaque public `streamId`, never derived from the HLS path token. The
   browser may see `streamId`; it never sees `playlistUrl`. Stop is always scoped:
   `DELETE /streams/current?streamId=<id>`.
6. One password, stored as an scrypt hash in a runtime secret. In-memory sessions (12 h absolute,
   lost on restart). CSRF token header plus Origin check. Login rate limit. Stop in this page may
   stop a stream that Home Assistant started, but only when the user presses Stop for the stream
   shown. Nothing here ever stops another session automatically.
7. (a) Chromecast support: a TV
   may be `kind` `chromecast`, added by its IPv4 address alone (`POST /api/tvs`) and played with the
   Default Media Receiver. (b) The allowed devices list: an optional list, edited in
   Settings, of addresses allowed to fetch video. The relay enforces it on HLS requests; the web
   server owns and saves it. `BEAMOS_ALLOWED_CLIENTS` in the relay's env file stays the outer
   firewall layer and is optional.
8. AirPlay playback. An Apple TV plays the relay's playlist natively
   over AirPlay. The web process holds one AirPlay connection per playing Apple TV for as long as it plays;
   pausing, stopping or moving closes it, and the TV leaves the player. Each Apple TV also stores
   `airplay_credentials`, a second pairing. Apple TVs without them cannot play (`tv_needs_pairing`). Playback
   is watched on every TV kind: a stall or a lost connection is healed (`reconnecting`) by one shared policy
   (see `cast.py`), and a cast still playing on a TV resumes after a restart (re-attached on a Chromecast, reconnected
   on an Apple TV).
9. Fire TV, `kind` `firetv`. A Fire TV is controlled over
   ADB (Android Debug Bridge, the developer connection that a Fire TV offers on the network when ADB Debugging is on) with one
   installation key, `adb-key`, mode 0600, made at the first Fire TV pairing. It is approved on the TV ("Allow USB debugging?",
   Always allow) within 90 seconds, not with a PIN. The stream plays in the TV's Silk browser from a player page that the
   relay serves on its own TCP routes. The page's reports to the relay are the playback readings. The ADB commands are fixed
   strings; the player address is the only variable part, checked before use. The relay's status has an optional `player`
   field, which the web server reads and the browser never receives.
10. Roku, `kind` `roku`. A Roku plays over AirPlay as an Apple TV does, through the same
   `AirPlayController` in `devices/airplay.py`. Its state is read over ECP (Roku's HTTP control, TCP 8060), which needs no key. Its config
   is built from `GET http://<tv>:7000/info`, with no scan and no Companion. It is paired with one AirPlay PIN (`POST
   /api/pairing`, protocol `roku`). Its TVs file entry is `{"id","name","host","kind":"roku"}` with an optional
   `airplay_credentials` (secret). Its only key presses are `PowerOn` (wake, tried first) and `Home` (after a move or stop,
   only when the TV is on its AirPlay screen); a refused press is never a failure of the cast. Wake is by launch: the AirPlay
   launch starts the video, which wakes the TV (see `roku.py`). Discovery reads a Roku from `/info` on port 7000
   (integrator `Roku` or `operatingSystem` `RokuOS`) and never lists it as a possible Fire TV. No new port is probed.

## Service contract used

Transport: a private Unix socket, `BEAMOS_API_SOCKET=/run/beamos/api.sock`,
on the named volume `beamos-control` mounted at `/run/beamos` (relay read-write, web read-only,
both UID 10001, directory 0700, socket 0600). The client uses aiohttp `UnixConnector`, never falls
back to TCP, and never follows redirects (3xx is `relay_bad_response`). `BEAMOS_API_URL` (origin,
no path) remains for development and tests only. Header `Authorization: Bearer <BEAMOS_TOKEN>`,
JSON. Home Assistant keeps using TCP, and so does the Apple TV, which fetches the playlist from the relay directly;
`playlistUrl` stays a LAN URL.

- `POST /streams` body `{"url": string}` → `202` status body; `409` busy (never replaces).
- `GET /streams/current` → `200` status body.
- `DELETE /streams/current?streamId=<id>` → `200` status body; `409` when the current stream has a
  different id. Idempotent when nothing is running.
- `POST`, `GET` and `DELETE` on `/streams/device`: the same for the second stream, the one a browser plays, but its status body
  never has `playlistUrl` or `earlyPlaylistUrl`. `404` from a relay older than this. Its media is
  `GET /streams/device/<streamId>/live.m3u8` and `/<n>.ts`, on the socket too and with the same header; `404` when that stream is
  not running. The relay ends it 45 seconds after the last media request.
- Status body: `{"state": "idle"|"starting"|"ready"|"recovering"|"failed", "error": null|string,
  "streamId": string (every non-idle state, stable through recovery), "playlistUrl": string (only
  when ready), "earlyPlaylistUrl": string (only when starting: the same playlist, which shows the starting screen),
  "screen": "starting"|"reconnecting" (only while that screen is in the playlist)}`, plus `player` only when a page has reported (see below).
- `player`: `{"peer", "page", "state", "position", "muted", "visible", "fullscreen", "recoveries", "ageMs"}`.
  `page` is the page load time (`performance.timeOrigin`, rounded), so a newer page load has a larger number. `state` is
  `loading`, `playing`, `buffering`, `paused`, `error` or `left`. `position` is seconds into the stream, `recoveries` the
  number of times the page repaired its own playback. `peer` is the address the report came from, and `ageMs` the time since
  it arrived. Only the last report is kept, on the stream object, so it clears when the stream ends or changes.
- Player page routes (TCP only; the unix socket answers `404`), each `<64 hex>` being the stream's link token:
  `GET|HEAD /<token>/player` (`text/html; charset=utf-8`, with a `content-security-policy`), `GET|HEAD /<token>/player.js`
  (the page script), `GET|HEAD /<token>/hls.js` (the vendored hls.js 1.7.5 build, Apache-2.0), and
  `POST /<token>/player/status` (a report, `application/json`, at most 512 bytes, `204` on success, `400 invalid_request`
  for a body that is not exactly the report's keys and types). The routes are checked in the order of the HLS routes: allowed
  client (`403`, logged as `hls_forbidden`), method (`405`), token and live stream (`404`). All four send
  `cache-control: no-store`, `x-content-type-options: nosniff` and `referrer-policy: no-referrer`, and none sends a CORS header.
  A report is ignored, still with `204`, when the stored one has the same peer and a larger `page` and arrived under 15 seconds
  ago. A status `POST` does not count as a viewer.

## Configuration (environment)

| Variable | Required | Meaning |
|---|---|---|
| `BEAMOS_API_SOCKET` | one of these two | Absolute path of the service's Unix socket (production) |
| `BEAMOS_API_URL` | one of these two | Service origin for development, `http(s)://host[:port]`, no path |
| `BEAMOS_TOKEN` | yes | Service bearer token (runtime secret) |
| `BEAMOS_WEB_ORIGIN` | yes | Public origin the browser uses, see decision 2 |
| `BEAMOS_WEB_PASSWORD_HASH` | yes | Output of `python -m beamos_web hash-password` (runtime secret) |
| `BEAMOS_TVS_FILE` | no, default `/run/secrets/beamos-tvs` | JSON file listing allowed TVs (runtime secret) |
| `BEAMOS_PLUGINS_DIR` | no, absolute path | Directory of built-in plugins, default `/app/plugins` in the image. A missing directory means no plugins. See PLUGINS.md |
| `BEAMOS_PLUGIN_STORE` | no, absolute path | Folder of plugins installed from the Plugins tab (`installed/`, `.staging/`, `.previous/`, `plugins.json`). The relay reads `installed/` too. Unset: installing is off |
| `BEAMOS_GITHUB_CLIENT_ID` | no, default `GITHUB_CLIENT_ID` in `config.py` | Client ID of the GitHub App for private plugins. Not secret. Set it and `BEAMOS_GITHUB_APP_SLUG` together: exactly one of them, or one empty and one not, is a `ConfigError`. Both empty: sign-in is not offered |
| `BEAMOS_GITHUB_APP_SLUG` | no, default `GITHUB_APP_SLUG` in `config.py` | URL name of that GitHub App, for the "choose repositories" link. Must match `[a-z0-9][a-z0-9-]{0,99}` |
| `BEAMOS_API_KEYS_FILE` | no, default `/run/secrets/beamos-api-keys` | Project API key hashes; absent = API disabled |
| `BEAMOS_WEB_HOST` | no, default `0.0.0.0` | Bind address inside the container |
| `BEAMOS_WEB_PORT` | no, default `18764` | Bind port |
| `BEAMOS_ALLOW_NO_TVS` | no | Only `1` allows an empty TV list, in the TVs file and in `tvs.json`. `GET /api/session` then also has `"allowNoTvs": true`, and deleting the last TV succeeds. |
| `BEAMOS_WEB_STATE_DIR` | no, absolute path | Directory for settings saved in the browser (password hash, TV list, allowed devices list, GitHub sign-in in `github.json`). Unset: saving is refused, and sign-in is not offered |

TVs file: a JSON array of 1 to 8 objects, order kept for display:

```json
[{"id": "living-room", "name": "Living Room", "host": "192.0.2.10",
  "identifier": "<pyatv identifier>", "credentials": "<Companion credentials>"},
 {"id": "bedroom", "name": "Bedroom", "host": "192.0.2.12", "kind": "chromecast"},
 {"id": "den", "name": "Den", "host": "192.0.2.13", "kind": "firetv"}]
```

`id` matches `^[a-z0-9-]{1,32}$` and is unique; `host` is unique; `name` is 1–40 characters; `host` is an IPv4
address. Optional `kind` is `appletv` (the default when absent), `chromecast`, `firetv`, `firetvapp` or `roku`. An Apple TV entry
needs `identifier` and `credentials` (non-empty strings), and may have optional `companion_port`, an
integer 1–65535 for an already-paired TV that mDNS discovery can't reach (e.g. across VLANs). A
Chromecast entry is exactly `{"id","name","host","kind":"chromecast"}`, and a Fire TV entry is exactly `{"id","name","host","kind":"firetv"}`, both with no credentials. A Roku entry is exactly `{"id","name","host","kind":"roku"}`, with an optional `airplay_credentials` (secret) and no `identifier`, `credentials` or `companion_port`. A Fire TV with the Beamos app is exactly `{"id","name","host","identifier","credentials","kind":"firetvapp"}` (`credentials` is secret). An
explicit `"kind": "appletv"` is accepted, but `tvs_to_json` does not write it back. A list without `kind` reads every entry as an Apple TV, and `tvs_to_json` writes it back without `kind`. Startup fails with a message naming
the bad field (never printing values) when anything is invalid.

State directory (`BEAMOS_WEB_STATE_DIR`): it must be an existing directory and holds these files,
`password-hash` (the scrypt hash and a newline), `tvs.json` (the TVs file format, credentials
included) and `clients.json` (the allowed devices setting, see `state.py`), all mode 0600. `networks.json` (`{"networks": [...]}`, the networks the TV search covers) and `tv-ids.json` (`{"<tv id>": {"host", "id"}}`, the TVs' device ids, see `state.py`) are mode 0600 too; a missing or damaged one is read as empty and never stops startup. `github.json` (`{"access", "refresh", "expiresAt", "login"}`, the GitHub sign-in for private plugins, see `github_login.py`) is mode 0600 the same way, and a damaged one counts as signed out. `links.json` (`{"saved": [{"id", "name", "url"}], "recent": [{"id", "url"}]}`, the stream links, see `state.py`) is mode 0600 the same way, and a missing or damaged one is read as empty lists. `buffer.json` (`{"megabytes": null | int}`, the video buffer size) is mode 0600 the same way, and a missing or damaged one is read as Automatic. A missing
`clients.json` means restrict is off. Every save writes a private temp file in the same directory, fsyncs it,
renames it over the old file, then fsyncs the directory, so a failed save leaves the old file as it was. At startup each
file that is missing is seeded from `BEAMOS_WEB_PASSWORD_HASH` and from the TVs file. After that
the files win, so later changes to the environment or the TVs secret have no effect until the files
are removed. The TVs file is still read and validated on every start. A file that exists but is
invalid fails startup with a message naming the file, never its contents. Unset: nothing can be
saved, the saving routes answer `503 state_unavailable`, and `canSave` is `false`. In the deployment
the directory is the named volume `beamos-web-state` at `/var/lib/beamos-web` (see `deploy/README.md`).

## Python modules and interfaces

Package `web/beamos_web/`. Tests in `web/tests/`, run with
`cd web && python -m unittest discover -s tests -t .`.

### `config.py`

```python
@dataclass(frozen=True)
class TvConfig:
    id: str; name: str; host: str; identifier: str; credentials: str
    companion_port: int | None = None
    kind: str = "appletv"    # "appletv" | "chromecast" | "firetv" | "firetvapp" | "roku" (Chromecast, Fire TV over ADB and Roku have empty identifier and credentials)
    airplay_credentials: str | None = field(default=None, repr=False)   # Apple TV and Roku only; LAST field
    # repr must not include credentials: use field(repr=False) for credentials

@dataclass(frozen=True)
class Config:
    api_url: str; token: str; origin: str; password_hash: str   # api_url is "http://beamos" in socket mode
    tvs: tuple[TvConfig, ...]; host: str; port: int; api_socket: str | None = None
    api_keys: Mapping[str, str] | None = None; state_dir: str | None = None
    github_client_id: str = ""; github_app_slug: str = ""    # load_config: the GITHUB_* constants, or both from the env; "" = sign-in off
    # repr=False on token and password_hash

class ConfigError(Exception): ...
def load_config(env: Mapping[str, str]) -> Config   # reads the TVs file named in env; does not touch state_dir
def parse_tvs(text: str) -> tuple[TvConfig, ...]
def tvs_to_json(tvs: Sequence[TvConfig]) -> str     # the TVs file format; kind is written only for chromecast, firetv and roku;
                                                    # companion_port and airplay_credentials only when set; parse_tvs round-trips it
                                                    # parse_tvs: airplay_credentials is optional, a non-empty string when present
def parse_clients(value: object) -> tuple[str, ...] # list of at most 32 IPv4 addresses or CIDRs, each once; a CIDR
                                                    # must have its host bits clear; loopback, link-local and
                                                    # multicast ranges are refused; ConfigError otherwise
MAX_NETWORKS = 4   # the search networks, counting the networks of saved TVs
def parse_networks(value: object) -> tuple[str, ...]   # list of at most MAX_NETWORKS items, each an IPv4 address (its /24) or a /24
                                                    # with clear host bits, inside 10.0.0.0/8, 172.16.0.0/12 or 192.168.0.0/16;
                                                    # normalised, duplicates collapsed in order; ConfigError otherwise
def network_of(host: str) -> str | None             # the /24 of a private IPv4 address, else None; never raises
def check_password_hash(value: str, where: str) -> str   # scrypt shape check; ConfigError names `where`
```

### `state.py`

```python
PASSWORD_FILE = "password-hash"; TVS_FILE = "tvs.json"; CLIENTS_FILE = "clients.json"; CAST_FILE = "cast.json"
NETWORKS_FILE = "networks.json"; TV_IDS_FILE = "tv-ids.json"; GITHUB_FILE = "github.json"; LINKS_FILE = "links.json"; BUFFER_FILE = "buffer.json"

def valid_url(value: Any) -> bool           # the address check of the cast routes and of saved links
class LinkRefused(Exception): code: str     # invalid_name, invalid_url, link_exists, link_limit, link_not_found
class StateUnavailable(Exception): ...      # saving with no state directory
def write_private(path: Path, text: str) -> None   # mode 0600 temp file in the same directory, fsync, rename,
                                                   # then fsync of the directory; on any error the temp file is
                                                   # removed and the old file kept

class SavedState:
    def __init__(self, directory: str | None, password_hash: str, tvs: tuple[TvConfig, ...])
        # seeds missing files, then reads them; ConfigError names the file (see Configuration)
    can_save: bool; password_hash: str; tvs: tuple[TvConfig, ...]   # properties
    clients_setting: tuple[bool, tuple[str, ...]]   # (restrict, clients) from clients.json; (False, ()) when absent
    def save_password_hash(self, value: str) -> None   # file first, then memory; OSError leaves memory unchanged
    def save_tvs(self, tvs: tuple[TvConfig, ...]) -> None   # validated like startup before anything is written
    def save_clients_setting(self, restrict: bool, clients: Sequence[str]) -> None
        # restrict must be a bool; clients go through parse_clients; written as {"restrict", "clients"} to clients.json
        # (mode 0600, atomic like the other files); memory changes only after the write succeeds
    buffer_setting: int | None      # property: MB from buffer.json; None is Automatic
    def save_buffer_setting(self, megabytes: int | None) -> None   # valid_buffer first (ConfigError); memory changes only after the write
    saved_cast: tuple[str, str] | None    # property: (tv_id, stream_id) from cast.json, read once in __init__;
                                          # a malformed or unreadable file gives None (never fails startup)
    def save_cast(self, cast: tuple[str, str] | None) -> None
        # no state dir: no-op. None deletes cast.json (missing is fine); a tuple writes {"tvId", "streamId"} (mode 0600,
        # atomic). Skipped when unchanged. OSError: log.warning("cast state not saved") and swallowed
    networks: tuple[str, ...]      # property: from networks.json; () when absent
    def save_networks(self, networks: Sequence[str]) -> None
        # parse_networks first (ConfigError), then networks.json {"networks": [...]} mode 0600; memory changes only after the write
    def device_id(self, tv: TvConfig) -> str | None   # the stored id, only while its stored host equals tv.host
    def set_device_id(self, tv_id: str, host: str, device_id: str) -> None
        # no-op without a state dir, when no saved TV has that id AND host, when unchanged, or when another saved TV
        # already owns device_id; a failed write is logged ("tv ids not saved") and never raised, memory keeps the value
    def move_tvs(self, hosts: Mapping[str, str]) -> None   # {tv id: new host}: only host replaced (dataclasses.replace), validated
        # and written like save_tvs; tvs.json FIRST, tv-ids.json SECOND; errors raised before anything changes
    github: dict | None     # property: {"access", "refresh", "expiresAt", "login"} from github.json; None when signed out
    def save_github(self, value: dict | None) -> None
        # github.json as json + newline, mode 0600, atomic; None deletes the file (missing is fine). Memory changes only after the write.
        # no state dir: StateUnavailable. A damaged file is read as None (see the state directory paragraph in Configuration)
    links: dict    # property: {"saved": [...], "recent": [...]} from links.json; saved in the order added, recent newest first
    def remember_link(self, url: str) -> None   # first in recent, keeping its id if it was there; at most 10. No-op without a state
        # dir or when the address is saved. OSError: log.warning("recent link not saved") and swallowed
    def save_link(self, name, url) -> None      # at most 100; also takes the address out of recent
    def rename_link(self, link_id: str, name) -> None   # saved links only
    def remove_link(self, link_id: str) -> None         # from either list
    def clear_recent_links(self) -> None
        # these four raise LinkRefused or OSError with nothing changed, and StateUnavailable without a state dir
```
A link's `id` is 16 random hex characters: a link is named by its id in a route, never by its address, which may hold a token and would
end up in a proxy's log. Runs of white space in a name become one space, and it is then 1 to 80 characters. An address is in
the lists once at most, compared as text. A `links.json` with any entry that breaks these rules is damaged as a whole.
tv-ids.json holds `{"<tv id>": {"host", "id"}}`, mode 0600, written with `write_private`. A damaged entry (host and id must be non-empty
strings, id at most 80 characters) is dropped alone. `save_tvs` also drops every id whose TV is gone or whose host no longer matches,
and rewrites the file only when something was dropped. Ids are never shown in any response or log line. `tvs.json` keeps its format.



### `auth.py`

```python
def hash_password(password: str) -> str   # "scrypt$16384$8$1$<salt b64>$<key b64>", 16-byte salt, 32-byte key
def verify_password(password: str, encoded: str) -> bool   # constant time; False on malformed

@dataclass
class Session: id: str; csrf: str; created: float

class SessionStore:
    def __init__(self, ttl: float = 12 * 3600, clock: Callable[[], float] = time.monotonic)
    def create(self) -> Session            # 32-byte urlsafe ids and csrf tokens
    def get(self, session_id: str | None) -> Session | None   # None if missing or expired (and drops it)
    def delete(self, session_id: str | None) -> None
    def delete_others(self, keep_id: str) -> int   # drops every session except keep_id; returns how many

class LoginLimiter:
    def __init__(self, max_failures: int = 5, window: float = 900, clock=time.monotonic)
    def retry_after(self) -> int           # 0 when allowed, else whole seconds until allowed
    def record_failure(self) -> None
    def reset(self) -> None
```

The password change route uses the same limiter and lock as login.

### `relay.py`

```python
class RelayError(Exception):
    def __init__(self, code: str, status: int | None = None, retry_after: int | None = None)
    # code: relay_unreachable | relay_busy | relay_rejected | relay_auth | stream_changed | relay_bad_response
    #       ; a plugin may raise its own codes; retry_after is for them
    # message never contains URLs

STATES = {"idle", "starting", "ready", "recovering", "failed"}

class RelayClient:
    def __init__(self, api_url: str, token: str, session: aiohttp.ClientSession, timeout: float = 5.0)
    def request(self, method: str, path: str, **kwargs) -> AsyncContextManager   # one authenticated call, no redirects, 5 s timeout; plugins use it as api.relay
    async def start(self, url: str, device: bool = False) -> dict   # POST /streams; 202 → body; 409 → relay_busy;
                                                # 400/422 → relay_rejected; 401/403 → relay_auth. device: POST /streams/device
    async def current(self) -> dict             # GET /streams/current; 200 → body
    async def device(self) -> dict | None       # GET /streams/device; None on 404, a relay without the route
    def device_media(self, stream_id: str, name: str) -> AsyncContextManager   # GET /streams/device/<id>/<name>, 60 s in total
    async def get_clients(self) -> list[str] | None     # GET /clients; 200 {"clients": null | [str]}; 401/403 → relay_auth;
                                                        # other statuses or a bad body → relay_bad_response
    async def put_clients(self, clients: list[str] | None) -> None   # PUT /clients {"clients": ...}; 200 required, same errors
    async def get_buffer(self) -> dict          # GET /buffer; the relay's limits, size and bit rate, validated
    async def put_buffer(self, megabytes: int | None) -> dict   # PUT /buffer; the same body; 400 → relay_rejected
    async def stop(self, stream_id: str, device: bool = False) -> dict  # DELETE /streams/current?streamId=<quoted>; 200 → body;
                                                # 409 → stream_changed. device: DELETE /streams/device
    async def plugins(self) -> list[dict]        # GET /plugins; each {"name", "source": "built-in"|"installed", "loaded", "error"}
    async def reload_plugins(self) -> list[dict] # POST /plugins/reload, 30 s; 409 → relay_busy
```

Other relay statuses map as above: 401/403 → `relay_auth`, other non-listed statuses (including
3xx) → `relay_bad_response`, connection errors and timeouts → `relay_unreachable`.

Every returned body is validated: `state` in `STATES`, `error` null or string, `streamId` a non-empty
string when state is not idle, `playlistUrl` a string only when ready (never for the stream for a browser). Otherwise `relay_bad_response`. `player` passes through
unchecked here; `firetv.py` validates it.
Connection errors and timeouts raise `relay_unreachable`. Nothing logs the source URL or
`playlistUrl`.

### `device.py`

The stream that plays in a browser, next to a TV cast and independent of it. `DeviceStream(relay, clock)` keeps only which item the
running stream plays; the relay holds the stream itself.

- `view()`: what `/api/status` sends as `device`, read from the relay at most once a second.
- `playing()`: a fresh reading, for the plugin routes.
- `start(item, replace)`: starts it. A running stream of the same item is joined. Another one is stopped and replaced only if
  `replace` is its id; else `DeviceBusy`. `DeviceUnsupported` when the relay has no such route. Starts and stops run one at a time.
- `stop(stream_id)`: ends that stream only.

After a restart of this program the item is unknown, so nothing is joined until the next start.

### `plugins.py`

The plugin loader. The contract is in [PLUGINS.md](PLUGINS.md).

```python
API_VERSION = 1
def plugins_dir(env: Mapping[str, str]) -> Path           # BEAMOS_PLUGINS_DIR (absolute), else plugins/ beside the package
def load_plugins(directory: Path | None, **helpers) -> list[PluginApi]   # None or a missing directory: []; name order
class PluginApi:   # name, static; add_route, add_css, add_js; error, read_json, relay, relay_failed, RelayError
class PluginError(ConfigError)   # one line naming the plugin; startup exits 2
def register_routes(router, plugins, guard, core=None) -> None   # after core's routes; a clash raises PluginError.
                                                     # core given: clashes are checked against core's routes
def add_tags(page: str, plugins) -> str                # plugin css and js tags for index.html
def store_dir(env: Mapping[str, str]) -> Path | None   # BEAMOS_PLUGIN_STORE (absolute); unset or empty: None; else ConfigError
def load_plugin(root: Path, name: str, helpers: dict) -> PluginApi | None   # one plugin; None = no web half
class LivePlugins:       # the plugins that are running; the set is replaced whole
    def __init__(self, core: UrlDispatcher, guard, page: str, builtin: list[PluginApi])   # show({}) at once
    builtin: list[PluginApi]; installed: dict[str, PluginApi]; page: bytes; static: dict[str, Path]
    def show(self, installed: dict[str, PluginApi]) -> None   # builds a separate router, then swaps everything without an await
    async def resolve(self, request)                            # match info from the current router
```

`app.py` passes `_guarded` as `guard`, so every plugin route gets the session, Origin and CSRF checks, and `plugin_file` serves `/plugins/{plugin}/{name}`.

The web half is compiled from its source file every time it loads, never from a `__pycache__` file, so an update cannot run stale or planted bytecode. The module object is kept on the api as `_module`, and `show` puts it in `sys.modules` under its module name and removes the modules of plugins that are gone.

**Why plugin routes have their own router.** aiohttp freezes an application's router when the server starts, so core's router cannot take routes later. Plugin routes live in a second router that `LivePlugins` builds and replaces in one step, with no `await` between the build and the swap. A request sees either the old set or the replacement. A middleware runs core's routes first, so core always wins, and falls back to the plugin router only when core has no route. Sessions, the cast and the relay connection are not touched by a swap.

### `plugin_fetch.py`

Reads a GitHub link and downloads a commit. Nothing here touches the store or the state.

```python
class PluginRefused(Exception):     # every refusal the browser sees: status, code, message (one plain sentence or two)
@dataclass(frozen=True)
class Link: owner: str; repo: str; ref: str | None = None; url -> str    # "https://github.com/o/r" or ".../tree/<ref>"
def parse_link(value: object) -> Link                  # exact github.com shapes only; else PluginRefused(400, "bad_link")
@dataclass(frozen=True)
class Manifest: name: str; title: str; description: str
def read_manifest(directory: Path) -> Manifest         # beamos-plugin.json (see PLUGINS.md section 1)
def unpack(archive: Path, into: Path) -> Manifest      # sync (run in a thread): gzip tar, no links or special files,
                                                       # one top folder dropped, 50 MB / 2000 files / 2000 folders, modes 0600 and 0700 only
class GitHub:
    def __init__(self, api: str = "https://api.github.com", download: str = "https://codeload.github.com", timeout: float = 120)
    async def commit(self, link: Link, token: str | None) -> str      # the full commit id
    async def download(self, link: Link, commit: str, token: str | None, to: Path) -> None   # 20 MB cap
    async def login(self, token: str) -> str                          # GET /user
```

Only the API host gets `Authorization`. The download is a redirect from the API to the download host; the token is never sent there, and any other redirect target is refused. Requests send `User-Agent: beamos`, never redirect on their own, and set no cookies. Every error message is fixed text: no URL, token or GitHub text reaches the browser. GitHub answers map to codes: `repo_not_found` (404 or 422), `github_unauthorized` (401), `github_rate_limited` (429, or 403 with a rate-limit header), `github_timeout`, `github_unreachable`, `github_error`, `empty_repo` (409), `repo_moved` (301, 302, 307, 308 where not expected), `too_large` (download over 20 MB).

### `plugin_store.py`

The folder of installed plugins. The streaming service reads `installed/` at any time, so a plugin directory appears and disappears only by `os.rename`, never file by file.

Layout under the root: `installed/`, `.staging/` and `.previous/` (all 0700), and `plugins.json` (0600, written with `write_private`):
`{"plugins": {"<name>": {"repo", "commit", "installedAt", "private"}}, "pending": null | {"name", "had"}}`.
A damaged `plugins.json` is read as empty for the damaged part, with a warning that never shows its contents.

```python
@dataclass(frozen=True)
class Record: repo: str; commit: str; installed_at: str; private: bool
class PluginStore:
    def __init__(self, root: Path)           # makes the folders, reads plugins.json, undoes a pending change (rollback), empties .staging/ and .previous/
    installed: Path; recovered: bool; records: dict[str, Record]
    def names(self) -> list[str]             # valid-named real directories in installed/, sorted
    def new_staging(self) -> Path            # an empty 0700 folder in .staging/
    def discard(self, path: Path) -> None    # removes a folder; never raises
    def begin(self, name: str, staged: Path | None) -> None   # journal first, old -> .previous/, staged -> installed/; None removes
    def commit(self, record: Record | None) -> None   # record and "no change pending" in ONE write, then drops .previous/<name>
    def rollback(self) -> None               # puts back the state before begin(); does nothing when nothing is pending
```

**Crash rule.** `begin` writes `pending` into `plugins.json` before it moves anything, and `commit` clears it in the same write as the record. If the program stops in between, the next start finds `pending` and undoes the change: the old folder comes back, or a first install is removed. Every step is safe to repeat, so a crash during the undo is undone by the next start as well.

### `github_login.py`

Signs in to GitHub with the device flow and keeps the token pair. No client secret is used.

```python
class GitHubLogin:
    def __init__(self, client_id: str, slug: str, state: SavedState, github: GitHub, web: str = "https://github.com",
                 clock = time.time, sleep = asyncio.sleep)
    available: bool        # client id and slug set, and the state directory can save
    signed_in: bool
    def summary(self) -> dict            # {"available", "signedIn", "login", "chooseReposUrl"}
    def status(self) -> dict             # {"state": "none"|"pending"|"signed_in"|"denied"|"expired"|"failed", "error"}
    async def start(self) -> dict        # {"userCode", "verificationUri", "expiresIn"}; one poll task at a time
    async def sign_out(self) -> None
    async def using(self, call) -> tuple[T, str]   # call(token) with a valid token; refreshes once on 401; also returns the token used
    async def close(self) -> None
```

The saved value is `{"access", "refresh", "expiresAt", "login"}` in `state.github`. It is checked when read, and a wrong shape counts as signed out. The poll task follows GitHub's `interval` and `slow_down`, stops at expiry, and ends in a fixed state with a fixed message. The token is refreshed before it expires; a refresh token is single use, so the pair is saved before the token is used. A refresh that GitHub refuses signs the server out locally. The `chooseReposUrl` always points at the real github.com. Logs carry fixed words only.

### `plugin_admin.py`

Ties the store, the live set, the relay and GitHub together for the browser routes in `app.py`.

```python
class PluginAdmin:
    def __init__(self, *, store: PluginStore | None, live: LivePlugins, builtin_dir: Path | None, helpers: dict,
                 relay: Callable[[], RelayClient], github: GitHub, login: GitHubLogin, secrets: tuple[str, ...],
                 check_ttl: float = 600.0, reload_retry: float = 30.0)
    async def start(self) -> None          # on startup: a recovered store starts the reload task below
    async def view(self) -> dict           # GET /api/plugins body
    async def check(self, repo: str) -> dict
    async def check_update(self, name: str) -> dict     # {"upToDate": true} when the commit is the same
    async def install(self, check_id: str) -> dict      # the GET body
    async def remove(self, name: str) -> dict
    async def close(self) -> None
```

Startup loads each installed plugin on its own. A plugin that fails is left out and its message (with paths and secrets masked, at most 300 characters) is shown in the list. A built-in name clash is refused the same way.

A change (install, update, remove) takes one lock and never queues: while another change or check runs, the caller gets `409 plugins_busy` at once. A change does, in order: `store.begin`, a relay reload, the web half loaded and checked against the live set, `live.show`, `store.commit`. If any step fails, the old state is shown again, the store is rolled back and the relay reloads once more. If that reload fails, one background task repeats it every `reload_retry` seconds (30) until it succeeds. The same task runs at startup after a recovered store, since a restarted relay may still run the version that was undone. A relay that is busy gives `409 casting` (`Something is playing. Stop it first, then try again.`). The checked link is kept only for `check_ttl` seconds and only one is kept at a time; install takes it out before it changes anything, so a check cannot expire during an install.

A check asks GitHub without the sign-in first. If that answer is `repo_not_found` or rate limited, and the server is signed in, it asks again with the sign-in. `private` is true only when the first answer was `repo_not_found`, so a rate-limited public lookup that the sign-in then reads is not marked private.

`create_app` takes `plugin_store` (a path or None), `github`, `github_login_web` and `check_ttl`; only tests and the development server set the last three. `__main__` passes `plugin_store=store_dir(os.environ)`. A store that can't be opened is logged and the program starts without installing.

### Plugin routes (`app.py`)

The routes of the Plugins tab are in the Browser API table. Each answers `401` only for a missing session. Each non-`GET` checks `Origin` and the CSRF token before its handler runs, like every other route. The install checks whether something is playing, then installs. It does not ask for the password: anyone who is signed in can install code on the server. A `password` in the body, sent by a page opened before an update, is ignored. A cast keeps the checked link. `DELETE /api/plugins/{name}` checks whether something is playing before it removes.

### `tv.py`

```python
class TvState(str, Enum): IDLE = "idle"; BUSY = "busy"; ASLEEP = "asleep"; UNKNOWN = "unknown"

@dataclass(frozen=True)
class TvCheck:
    state: TvState
    power: str               # "on" | "off" | "unknown"
    flags: int | None        # last _iMC media-control flags pushed, None if none arrived

class TvUnreachable(Exception): ...       # scan found nothing, connect failed or timed out
class TvCommandFailed(Exception): ...     # wake or launch raised
class TvNeedsPairing(TvUnreachable): ...  # the TV no longer accepts our key (a Fire TV); raised before anything is sent

@dataclass(frozen=True)
class Playback:
    state: str                 # "playing" | "buffering" | "paused" | "stopped" | "error" | "gone" | "dropped"
    position: float | None = None   # seconds into the media, None when the device doesn't report it
    events: tuple[str, ...] = ()    # receiver signal names seen since the last reading (never URLs or values), for logs
    # playing: the player says it is playing (cast.py still checks that the position moves)
    # buffering: loading or waiting, not advancing. paused: the viewer paused it, never a stall
    # stopped: the viewer ended it, or another app or media took over: the cast ends and is never replayed
    # error: the player failed or reached the end of a live stream: heal from replay.
    # dropped: the TV removed our video (Roku notification:itemRemoved) while it was loading: heal from replay at once. An itemRemoved while the video plays is ignored.
    # gone: Beamos's player session no longer exists (Apple TV connection dropped, a Fire TV page is missing, or nothing of ours plays): reconnect

# devices/appletv.py
def classify(power: str, flags: int | None) -> TvState
    # off and flags None                 -> ASLEEP
    # off and flags has no Play/Pause    -> ASLEEP
    # on and flags not None and no Play (0x1) and no Pause (0x2) bits -> IDLE
    # on and flags has Play or Pause     -> BUSY
    # anything else (flags None while on, power unknown, off with Play/Pause) -> UNKNOWN

class TvController(Protocol):
    async def check(self, tv: TvConfig) -> TvCheck
    async def wake(self, tv: TvConfig) -> None
    async def launch_if_idle(self, tv: TvConfig, playlist: str) -> TvCheck
        # one connection: classify, launch only when IDLE, return the check used. Apple TV: starts AirPlay playback
        # of the plain playlist and returns once the TV accepted the play commands (raises TvUnreachable when AirPlay
        # can't be found or connected, TvCommandFailed when playback didn't start or airplay_credentials is missing).
        # Chromecast plays the plain playlist directly
    async def home(self, tv: TvConfig) -> None
        # after a move: ends the AirPlay session, then the Apple TV home button (TvCommandFailed("home failed"));
        # a Chromecast closes Beamos's player only
    async def end(self, tv: TvConfig) -> bool | None
        # True: the TV stays on a screen our cast left behind (only a Roku returns it); the cast then sets `leftOpen`
        # False: it doesn't; None: nothing to say (a Roku whose AirPlay screen our cast did not put up reads and sends nothing)
        # after a pause or stop: ends the Apple TV's AirPlay session (the TV leaves the player); a Chromecast closes
        # Beamos's player only
    async def playback(self, tv: TvConfig, playlist: str) -> Playback
        # one reading of the cast's player, polled by cast.py every few seconds while a cast plays. Raises TvUnreachable
        # when it can't read (the policy treats that as unknown, never as a reason to replay). Mapping per kind below
    async def replay(self, tv: TvConfig, playlist: str) -> None
        # sends play of the same playlist again on the open session (raises TvCommandFailed / TvUnreachable)
    async def close(self) -> None
        # shutdown: ends every AirPlay session
    async def start_pairing(self, host: str, protocol: str) -> PairingSession
        # protocol "companion" | "airplay" (a PIN, see devices/pairing.py) or "adb" (a Fire TV approval, see firetv.py); PairError or
        # TvUnreachable when no TV answers at host
    async def identify(self, host: str) -> str
        # the device's friendly name, for adding a Chromecast; raises when nothing answers

class PairingSession(Protocol):
    identifier: str
    async def finish(self, pin: str) -> str     # Companion credentials; raises pair.PairError
    async def close(self) -> None               # idempotent, never raises

class PyatvController:  # devices/appletv.py; implements TvController with pyatv (pinned, see devices/airplay.py): Companion and AirPlay
    def __init__(self, flag_wait: float = 3.0, connect_timeout: float = 10.0, wake_wait: float = 10.0)
```

`wake` sends Companion `turn_on()` (pyatv 0.18.0 raises `NotImplementedError` for
`await_new_state=True` over Companion) and then polls `power_state` in the same connection until it
is on, for at most `wake_wait` seconds; otherwise `TvCommandFailed`.

`PyatvController` connects with `pyatv.scan(loop, hosts=[tv.host], identifier=tv.identifier,
protocol=Protocol.Companion)`, or, when `companion_port` is set, skips the scan and builds
`pyatv.conf.AppleTV(ip_address(tv.host), tv.name)` with
`ManualService(tv.identifier, Protocol.Companion, companion_port, {})`; either way it sets Companion credentials, `pyatv.connect`, waits up to
`flag_wait` seconds for an `_iMC` event, reads `atv.power.power_state`, and always closes the
connection. A per-TV `asyncio.Lock` serialises connections. `_iMC` arrival is observed by wrapping
`pyatv.protocols.companion.api.CompanionAPI.event_received` once at import, recording events per
`self.core.config.address`; a unit test fails if that method disappears (pyatv is pinned).

`RoutingController(**controllers_by_kind)` (in `devices/__init__.py`, one keyword per kind, built by `controllers(state_dir)`) implements `TvController` by
sending each call to the controller for the TV's `kind`. `start_pairing(host, protocol)` goes to the controller of the kind that owns `protocol`
(`adb` Fire TV, `roku` Roku, `companion` and `airplay` Apple TV), and `identify` to the Chromecast controller. `serial(host)` goes to the Fire TV controller and is None when there is none. `playback` and `replay`
go to the controller of the TV's kind. `use_relay` and `needs_pairing` are forwarded to the Fire TV controller, and `close`
closes it too. A TV whose kind has no controller is treated as unreachable.

`AirPlayController` is the AirPlay playback shared by `PyatvController` (Apple TV) and `RokuController` (`roku.py`): one player session per TV, ended by the viewer or by us. It raises `AirPlayRefused(TvCommandFailed)` when the TV refuses our AirPlay key at launch (`cast.py` maps it to `tv_needs_pairing`), and `TvWakeRefused(TvCommandFailed)` when the TV is asleep, refused the wake command, and AirPlay did not wake it either (`tv_wake_refused`). `config.needs_airplay(tv)` is true for an Apple TV or a Roku without `airplay_credentials`.

Playback readings, Apple TV (`PyatvController`), from the pinned pyatv only:
- No open AirPlay session for the TV: the last session's remembered outcome, else `gone` (never started, or the web
  process restarted). `launch_if_idle`, `end` and `home` clear it. How a session ended, read from the pinned pyatv:
  `play_url` returns normally whenever the TV connection closes (`_wait_for_media_to_end` breaks once
  `rtsp.connection.transport` is None, which `HttpConnection.connection_lost` sets for every close and whose reason it
  drops), and raises only for `itemFailedToPlayToEnd` or a failed command. So:
  - `play_url` raised, or was cancelled without us closing it: `gone` (log `airplay=failed`).
  - The receiver sent `("playbackState","stopped")`: `stopped` (log `airplay=left`).
  - Otherwise (a normal return) the `_Player` hook has recorded the close: `closed`, and `close_error`, the exception
    class name passed to `connection_lost` (None for a clean close). One `GET /info` probe to port 7000 (3 s) runs,
    and `_viewer_ended(clean_close, probe_ok)` decides: a clean close from a TV that still answers is `stopped` (the
    viewer pressed Back, the TV slept, or another app took over); anything else (an error close, no close, no answer)
    is `gone`. Log `airplay=closed close=<clean|error:<Class>|none> probe=<ok|none>`, then `airplay=left` or
    `airplay=dropped`. A reading during the probe waits for it. Verified on the real TV: Back is a clean close
    (`close=clean probe=ok`, twice), and the cast ended with the player gone.
- Open session: `events` are the receiver command names the `_Player` hook collected since the last reading, as
  `"<type>:<name>"`, only names matching `[A-Za-z]{1,40}`. The hook also keeps the receiver's own state
  (`Watch.receiver`), updated in arrival order: `playbackState:loading` or `notification:playbackBufferEmpty` →
  `buffering`, which lasts across readings until `playbackState:playing` (or `paused`). `playbackLikelyToKeepUp` does
  not clear it: at a stall the TV sends it just before `playbackBufferEmpty` and `loading` in the same batch. Then
  `atv.metadata.playing()` (pyatv's remote-control channel tunnelled over AirPlay, 5 s timeout): `Paused` → `paused`
  (a viewer's pause wins); else receiver `buffering`, or `Loading`/`Seeking` → `buffering`; else `playing`, with
  `position` when `Playing`; `Idle` or `Stopped` → `playing` with no position (the TV reports Idle for the first second
  of a session); any exception → `buffering` if the receiver is, else `playing` with no position. Why the receiver
  state: during a real 50 s relay freeze the TV sat in `playbackState:loading` for 55 s while `metadata.playing()`
  kept reporting a playing state, so the remote-control channel alone missed the stall. Real sequence per 5 s
  reading: `playbackLikelyToKeepUp, playbackBufferEmpty, playbackState:loading` / `playbackBufferEmpty` / (none) /
  `timeJumped, playbackLikelyToKeepUp, playbackState:playing`.
- A session that ends after `itemPlayedToEnd` without a clean close, or after `itemFailedToPlayToEnd`, is `gone`: the
  heal's relay check then decides whether the stream is really over (stream gone → `ended`).
- `replay(tv, playlist)` sends again, on the open session's player, the commands the pinned player sends for a
  playlist: `insertPlayQueueItem` with `pyatv.protocols.airplay.player._queue_item(playlist, 0)`, `setProperty
  actionAtItemEnd 1`, `setRate 1.0`. No open session: `TvCommandFailed`.
- The remote-control channel does report state and position during AirPlay video (real-device run); the thresholds in
  `cast.py` are still first guesses. `serve()` in `__main__.py` builds it from
`controllers(state_dir)`, one controller per kind, and passes it to `create_app`.

A Roku (`RokuController`, `roku.py`) reads and replays as an Apple TV does, with `position` always `None`, so a stall is seen from the receiver's own `playbackState:loading`. A video the TV drops (`notification:itemRemoved`) reads as `dropped` only while the TV is also loading; an `itemRemoved` while the video plays (the old item leaving after a replay) is ignored.

### `devices/airplay.py`

Playback over AirPlay. pyatv's `atv.stream.play_url` runs for as long as playback lasts, and closing the AirPlay
connection makes the TV leave the player within seconds. The module forces pyatv's `AirPlayVideoV2Player` (the video
v2 player) and fails at import if the pinned pyatv lacks that hook, so a wrong pyatv cannot start the service. pyatv is
pinned to a commit of upstream pull request #2941, because pyatv 0.18.0 only shows a spinner and then fails with 403.
An AirPlay connection (playback and AirPlay pairing) gets its config from `airplay.config(host, scan)`: a host scan with
`Protocol.AirPlay` first, skipped for a TV with `companion_port` (another network segment); with no scan result it
reads `GET http://<host>:7000/info` (User-Agent `AirPlay/…`, which the TV requires; 5 s) and builds
`ManualService(deviceid, Protocol.AirPlay, 7000, properties)`. The properties are the TV's own TXT record
(`txtAirPlay` in the plist); missing keys come from the top-level `features` (integer → `"0xLOW,0xHIGH"`),
`statusFlags` (→ hex `flags`), `model`, `deviceID` and `sourceVersion`. pyatv reads `features` (v2 choice, pairing
version, credentials), `model` and `osvers` (remote-control tunnel), and `flags`. No `/info` reply or no parsable
`features` → `None` → `TvUnreachable("airplay service not found")`, or `PairError` when pairing. Port 7000 is fixed:
pyatv takes the port from the service, and Apple TVs and Rokus serve AirPlay there.

### `devices/chromecast.py`

`ChromecastController` implements `TvController` over pychromecast 14.1.1 (pinned in
`requirements.in`, compiled with hashes). pychromecast is blocking, so each operation runs in a
worker thread, under a per-TV `asyncio.Lock`, with a timeout of connect + command + 5 s. The lock is held
until the worker thread finishes, even when the caller was cancelled or timed out, so a Stop during a launch
cannot be overtaken by it.

- Connects to the saved address on TCP 8009 only. There is no mDNS discovery. Each operation opens
  one connection and always closes it. The connect timeout is 10 s.
- `identify(host)` reads the friendly name from the device's HTTP setup info (pychromecast's
  `dial.get_device_info`, ports 8008 or 8443). Connect takes up to 10 s, then the name read up to 4 s. A blank name falls back to `Chromecast`; the name is cut
  to 40 characters.
- Classification from the app running on the device: no app, or the idle backdrop app, is `IDLE`
  (standby included, so there is no separate wake step: the phase may go `checking_tv` →
  `waiting_for_stream`). Any other app is `BUSY` (`tv_busy`). No status is `UNKNOWN`. `power` is `off`
  when the device reports standby.
- `launch_if_idle` plays the plain playlist with content type `application/x-mpegURL`, stream type
  `LIVE` and `hlsSegmentFormat` `ts`, through the Default Media Receiver. The launch fails when the
  Chromecast answers the LOAD with `LOAD_FAILED`, `LOAD_CANCELLED` or `INVALID_REQUEST`, or does not answer
  within the command timeout. Then the controller closes its player on that TV (best effort) and raises
  `TvCommandFailed("launch failed")`.
- `home` and `end` close only Beamos's player: they quit the app when it is the Default Media Receiver
  (app id `CC1AD845`), and leave any other app (Netflix, YouTube...) alone. `wake` sends nothing (a Chromecast wakes when
  media is played). `start_pairing` raises `TvUnreachable`, because Chromecasts are not paired.
- Playback readings: `playback` connects as the other calls do (one connection per reading, always closed), then:
  - The app on the device is not the Default Media Receiver: another app took over, or someone stopped the cast →
    `stopped`. A Chromecast keeps playing without our connection, so a lost connection is never `gone`.
  - Default Media Receiver: after `block_until_active`, `update_status` gives a fresh status. If its `content_id` is
    not the playlist → `stopped` (other media took over). `player_state` `PLAYING` → `playing` with `current_time`
    (not `adjusted_current_time`, which extrapolates); `BUFFERING` → `buffering`; `PAUSED` → `paused`; `IDLE` with
    `idle_reason` `CANCELLED` or `INTERRUPTED` → `stopped` (the viewer stopped it or it was interrupted); `ERROR` or
    `FINISHED` → `error`; `IDLE` with no reason → `buffering`; `UNKNOWN` → `buffering`.
  - `events`: `player_state` and `idle_reason` (when set) as names.
  - Connect failure or timeout → `TvUnreachable`. A Chromecast never reads as `gone`.
- `replay` connects and plays the playlist again on the Default Media Receiver (the same play as `launch_if_idle`).
- These signal mappings are read from pychromecast 14.1.1 and are unverified on hardware. Which idle reasons a viewer's
  stop produces, and whether `current_time` moves during live HLS, are assumptions until the real-device run.

### `devices/firetv.py`

Fire TV control over ADB, the Android Debug Bridge. It implements `TvController` for `kind` `firetv` and pairs with protocol
`adb`. The ADB client is `adb-shell` 0.4.4 (`adb-shell[async]`, pinned in `requirements.in`, compiled with hashes; its last
release is 2023). Its source was read for the behaviour relied on here, and tests replace its connection with a fake device.

```python
KEY_FILE = "adb-key"              # RSA 2048 key, PKCS8 PEM, in the state directory, mode 0600
APPROVAL_TTL = 90.0               # seconds the TV waits for the viewer's Allow

class FireTvController:
    def __init__(self, state_dir: str | None, *, connect=None, clock=time.monotonic, ...timings)
    def use_relay(self, current) -> None   # current: async callable returning the relay's GET /streams/current body
    def needs_pairing(self, tv: TvConfig) -> bool   # no I/O: the key is missing, or the TV was refused since it last connected
    # check, wake, launch_if_idle, playback, replay, home, end, close: as TvController
    async def start_pairing(self, host: str, protocol: str = "adb") -> AdbPairing   # TvUnreachable when nothing answers
    async def serial(self, host: str) -> str | None   # getprop ro.serialno with our existing key only: no on_prompt, so the public key
                                                    # is never sent; None on any error or when there is no key

class AdbPairing:
    identifier: str = ""
    async def approved(self) -> bool    # False while the TV waits; True once approved and remembered; raises ApprovalError
    async def close(self) -> None       # idempotent, never raises
```

Key and connection:
- The key is made only by `start_pairing`, when it is missing, in a thread, and written with mode 0600. A key that exists but
  cannot be read is never overwritten: `start_pairing` raises `KeyUnavailable`, and every other call raises `TvNeedsPairing`
  with one warning that holds no content. `start_pairing` also raises `KeyUnavailable` when there is no state directory, when
  the key file cannot be parsed, or when the key cannot be created (`OSError`, `StateUnavailable`). It logs one warning,
  `adb key unavailable reason=<no_state_dir|unreadable|unwritable>`, with no path, exception text or key content, and it never
  connects to the TV. `_load_signer` does not raise, so the TV list can ask whether a key exists without failing.
- The connection is a seam: `connect(host, signer, on_prompt, timeout)` returns a session with `shell(command)` and `close()`.
  The default uses adb-shell with two guards. A TCP transport raises `ConnectionResetError` when the TV closes the socket,
  because the library would otherwise spin on empty reads and freeze the event loop. The library's auth callback raises an
  internal refusal when the TV does not accept our key, so our public key is never sent outside pairing, which is what would
  put a prompt on the TV. The library's debug log includes the player address, so its level is raised to WARNING at import.
  The banner is `beamos`, and no host name is sent. Connect and command each time out after 5 seconds.
- One connection per operation, under a per-TV lock that is never held while waiting for a report. Every failure becomes
  `TvUnreachable` with a fixed text, and the library's exceptions are neither logged nor chained.

Fixed commands. The only part that varies is the player address:
- `_STATE` reads the power state, the app in front and the media sessions in one connection; `_FOCUS` reads the app in front.
- `_WAKE` sends the wake key.
- `_IF_SILK` wraps a key press or a Home press in one shell line that first checks that Silk is in front, and prints
  `beamos-sent` or `beamos-skipped`. The Home press, the Play/Pause press for sound and the replay's `am start` use it too, so nothing
  lands in another app. The launch's `am start` is not guarded: it runs right after the reading in the same connection.
- `player_url(playlist)` takes the relay's playlist URL (`http://<host>:<port>/<64 hex>/live.m3u8`, matched with `fullmatch`),
  and returns the player address with `/player` in place of `/live.m3u8`. The result is matched again against the player
  pattern before use. Anything else raises `TvCommandFailed`.

Reading the TV (`_classify`, pure):
- Power: `mWakefulness` `Awake` is on; `Asleep`, `Dozing` and `Dreaming` (the screensaver) are off, and `ASLEEP`; anything
  else is unknown.
- App: the first `mCurrentFocus` package among the launcher, Silk (`com.amazon.cloud9`), another app, or unknown. Logged as
  `launcher|silk|other|unknown`, never by package name.
- BUSY when a session of another app is playing (whatever the focus), or the focus is another app, or Silk is in front with its
  own media session playing, buffering, connecting, fast-forwarding, rewinding or skipping. Paused Silk is idle. UNKNOWN when the focus or the media sessions
  cannot be read. Otherwise IDLE.
- Log line: `tv=<id> state=<…> power=<on|off|unknown> app=<…>`.

Reports (the page's state on the relay):
- `_report` reads the relay's `GET /streams/current` and takes `player`, validated against the contract's keys and types (any
  mismatch is no report). It is used only when its `peer` is the TV's address and `playlistUrl` is absent or the playlist. A
  report from another address is ignored, and logged once per cast as `report=other_address`.
- A report whose `page` is not newer than the baseline set at launch or replay is an old page and is ignored. The baseline is
  the newest page number seen from this TV, so a replaced page cannot speak for the new one.
- A good report is kept with the time it arrived, so another TV's page writing last does not hide it.

Playback readings (`playback`):
- A report that says `left`, or is not visible, is `stopped` at any age. Exception: `loading` and not visible is a page still
  opening, so `buffering`.
- Back: a report that says `left` and is visible means that the viewer left through our own page, which stays in front because
  Silk does not let it close its tab. That `stopped` reading also starts one guarded Home in the background (`home=sent`,
  `skipped` or `failed`). `check()` counts the casts per TV; the count is compared again under the TV's lock, so this Home never
  runs after a newer cast has begun its check. The reading does not wait for it, and its failure changes nothing. A `left` report
  that is not visible sends nothing. While parked, or in the 15-second grace after a web restart, no Home is sent.
- A report under `STALE_AFTER` (15 seconds) old: `playing` is `playing` with its position. Any other state first reads the
  focus over ADB, and an app other than Silk means `stopped`; otherwise `error` is `error`, `paused` is `paused`, and
  `loading` and `buffering` are `buffering`.
- No fresh report: if the relay answered again less than 15 seconds ago, the reading is unreadable (`TvUnreachable`).
  Otherwise the focus decides: Silk in front is `gone` (the page is missing, and the cast reconnects), another app is `stopped`,
  and an unreadable focus is unreadable.
- A rise in `recoveries` since the last reading is reported as the event `page_recoveries:<n>`.
- Parked: when Beamos closes the player itself during a recovery (a HOME sent by `end` or by a failed reopen), the TV is
  parked. While it is parked, a `left` report reads as `gone`, so the recovery goes on, and so does the launcher or Silk in
  front. The park ends when a page reports again (visible and not `left`), or when a new cast or a move starts (`check`).
- Viewer left during a reopen: while a reopened page is awaited (after a recovery, a first launch or a replay), each poll reads
  the accepted report first, then the focus. Once Silk has been in front, the launcher or another app in front means the viewer
  left (usually by Home). The TV's marks are dropped, the reading is `stopped`, the cast ends, and nothing more is sent. A reopen
  where Silk never comes in front keeps waiting, so the recovery goes on. Once the viewer has left, each reading is `stopped`
  without a call, until `check()` or the next `am start`.
- `stopped` marks the TV as no longer ours, drops its restored mark, and cancels its sound task. Any accepted report that is not `stopped` marks the TV
  as ours, which is how a restarted web process re-attaches.
- The page's input (relay-tvpage.cjs): Enter, Space, `MediaPlayPause` and a `click` anywhere do the same. Muted means sound and
  full screen; otherwise pause or resume, but not in the first 2 seconds after the sound came on. A key and a click less than 1
  second apart are one press and act once. The browser's own video controls are hidden (`::-webkit-media-controls`), because in
  full screen they toggle on the same click, or take a tap without passing on a click. After Back the page says "Returning to the home
  screen…", and "Stopped." after 10 seconds.
- The page's own progress rule (relay-tvpage.cjs): movement counts only while the video is not seeking and has data to play
  (`readyState` 3 or more), and only when the decoded frame count (`getVideoPlaybackQuality()`, `totalVideoFrames`, where the
  browser offers it) rose since the last tick, because hls.js can jump over a gap in the live stream by itself. A count lower
  than before means the browser restarted its counter: it is stored, and that tick is not movement. Without the method, the
  currentTime rule alone applies. `started` needs two ticks in a row with movement, so a frozen picture that hls.js keeps
  nudging never reports `playing`. A check in which the video did a seek since the last check never counts as movement: a nudge inside buffered data decodes frames too, so the frame count alone does not reveal a frozen picture (measured in Chromium: 81 to 204 frames over 10 nudges with a frozen picture). `STUCK_MS` (3 seconds) without progress makes the page report `buffering`. Beamos's stall
  rule (20 seconds, see `cast.py`) is applied to those readings. The page keeps two outage clocks, one for playlists and one for
  segments. A playlist load ends only the playlist outage, and a segment load ends only the segment outage. The page gives up at the first failure after an outage of that kind is 60 seconds old (`NETWORK_GIVE_UP_MS`). hls.js spaces its own retries, so this can come later than 60 seconds (measured: about 95 seconds). Retry delays are unchanged. Nudges and media-error counts
  reset after `STEADY_MS` (30 seconds) of steady play.

Launch, replay and sound:
- `launch_if_idle` builds and checks the player address, then reads the TV in one connection. Anything but IDLE is returned as
  is. IDLE sets the baseline, marks the TV as ours and sets the opening mark (`_opening`), then opens the page with `am start`.
  Both marks are set before the command, because a cancelled command may still open the page. If the output shows an error, the
  opening mark is dropped, and the `_ours` mark too unless it was already set. It then waits for the page, polling every 0.5 seconds for
  `PAGE_WAIT` (18 seconds) for a `playing` or `left` report, and never later than `LAUNCH_BUDGET` (25 seconds after the launch
  began, under the 30-second limit that `cast.py` gives a launch). Both `error` and the deadline with no report send a guarded Home first. If that Home is not sent because Silk is no longer in front, and Silk had been seen, the viewer left: the reading is `stopped` and the cast ends. Otherwise `error` raises `TvCommandFailed("page error")`, and the deadline with no report raises `TvCommandFailed("launch failed")`. At the deadline, any report is enough. The sound task starts only on success.
- A first launch that is cancelled, or whose connection drops after `am start` (its `_first` mark), is closed in the background with `_close_page`, the routine `end` uses (see Ending and wake). `close()` gives those background closes up to 5 seconds, then cancels them. A recovery reopen cancelled by a web shutdown keeps its page, so the restarted process can pick it up. A
  recovery reopen cancelled by Stop does nothing itself; Stop's `end` closes it.
- `replay` reads the baseline before it connects (`_baseline_for` runs while the TV's lock is free), then does the same with a
  guarded `am start` and no reading first: a skipped start is `TvCommandFailed`. Its marks are set as in `launch_if_idle`, but
  an error never drops `_ours`.
- The sound task (one per TV, a new one replaces the old) makes up to 3 presses. It waits, at most 20 seconds for the first, for
  a report that is visible, muted and in `playing`, `buffering` or `paused`. Then it sends a guarded `KEYCODE_MEDIA_PLAY_PAUSE` (Enter does not reach the page after the TV has slept). `skipped` stops
  it and logs `sound=skipped`. It then waits 3 seconds for a report received after the press: unmuted logs `sound=on` and
  ends. A retry needs a report received at least 1 second after the press that is still muted, so an old report never causes a
  second press. This also holds when the press failed or its reply was lost, because it may have run: with the sound on, a second press is pause. No report within 3 seconds ends the task with `sound=failed`. After 3 presses it logs `sound=failed` and the cast goes on. The task never leaves an exception unretrieved.

Ending and wake:
- `end` and `home` cancel the sound task. A TV with neither mark (`_ours`, meaning a page of ours may be on it, or the restored
  mark) returns without connecting. It then sends a guarded Home (`home=sent` or `home=skipped`) and polls the focus for up to 2 seconds until it is no longer
  Silk. Home is not sent (`home=skipped`) when the page is not visible (and not still `loading`). A visible `left` page, after Back, is closed like any other. A restored TV skips that
  report check, because its report may belong to a page that was replaced; its Home is still guarded, so it acts only while
  Silk is in front.
- A HOME whose reply is lost (the connection fails or is cancelled after the command was sent) may still have run: the TV is parked and the reopen's `seen` flag is cleared, so its effect is never read as the viewer leaving.
- `end` (Stop, or a cast ending) runs `_close_page`, which sends the guarded Home. If Silk was not in front yet and a reopen is
  still opening (Silk not yet seen in front, and `PAGE_WAIT` not passed since `am start`), it retries every 0.5 seconds, and also after a dropped connection, inside that window only. It stops early when another app is in front; the launcher does not stop it, because Silk may still be opening. It never acts on a newer launch: the opening mark is compared again once it holds the TV's lock. After it, `end` drops the TV's `_ours`, restored and opening marks.
  `manager.close()` on a web shutdown does not call `end`, so the page is kept.
- The restored mark: `CastManager.restore()` calls `getattr(self._tv, "restored", None)` just before it starts the heal task, and
  `RoutingController.restored` forwards that to the Fire TV controller only. It lets a Stop before the first reading close the
  page of a cast restored after a web restart. The mark is removed by a `stopped` reading, by a Home sent, when `end` finishes,
  and in `check()`.
- After a web restart, a `left` report with Silk still in front gets 15 seconds for a reopened page to report before the cast
  ends. With another app or the launcher in front, the cast ends at once. This grace uses `_ours` only.
- `wake` sends the wake key and polls the state every 0.5 seconds for up to 10 seconds until the TV is awake and its focus is
  known. Awake without a focus at the deadline is accepted. Not awake is `TvCommandFailed`.

Pairing:
- `start_pairing` makes the key if needed, then starts a connection with a prompt callback and the approval TTL. It returns
  once the prompt is shown or the connection has finished. A failure before the prompt is `TvUnreachable`.
- `approved()` returns `False` while the connection is pending. A timeout is `pairing_not_approved`. The TV closing the
  connection after the prompt, or any other failure, is `pairing_refused`. A connection that succeeds is closed, and then a
  second connection with no prompt is tried up to 6 times, 1 second apart, because the TV saves the key a moment later. If it
  is still refused, the result is `pairing_not_remembered`. Accepted, it returns `True`, and the refused mark for that host is
  dropped. An already accepted key succeeds the same way without a prompt. `approved()` never blocks for more than a moment.
- `close()` cancels the tasks and closes the sessions, and never raises.

### `devices/firetvapp.py`

A Fire TV with the Beamos app, `kind` `firetvapp`. Orders follow `firetv/PROTOCOL.md` (`devices/firetvlink.py`), one at a time
for each TV.

- Finding: `GET :18790/v1/hello`, which answers only while the app is open. Settings has no button for this kind, so it is offered
  only where the search finds it. A saved `firetv` at the same address can switch to it (`Device.replaces`).
- Pairing: protocol `firetvapp`, with the code that the TV shows. Nothing is open on the TV between start and finish, so a wrong
  code can be typed again until the time runs out; the TV itself limits the tries. `start_pairing` opens a closed app.

- The TVs file has the TV's id as `identifier` and the three keys, in hex, as `credentials`.
- The app closes after each video. **Closed** means: the TV answers `GET :8009/apps/Beamos` (DIAL, the TV's way to open an app by
  name) and the app does not answer twice (once is enough in `check`). No answer from either is `TvUnreachable`.
- `check`: closed is `ASLEEP`; open is `IDLE`, whatever it plays. See "What a cast may interrupt" in `DEVICES.md`.
- `wake`: `POST :8009/apps/Beamos` without data, then waits up to 20 s for the app. Otherwise `TvAppClosed` (`tv_app_closed`).
- `launch_if_idle`: a `play` order, then waits up to 15 s for the page's first report to the relay. The app closes when the page
  does not load: `launch_failed`. A closed app is `ASLEEP`; another Beamos' video is `BUSY` unless a person started this.
- `playback`: the app says whether it plays this Beamos' video. If not, or closed, or no longer paired: `stopped`. If so, the
  page's report decides; none for 15 s is `buffering`.
- `end`, `home`: a `stop` order. It ends only this Beamos' video.

Tests: `tests/test_firetvapp.py`, whole casts, and `tests/test_firetvapp_settings.py`, adding and switching, both against
`tests/fake_firetvapp.py`.

### `devices/roku.py`

`RokuController` implements `TvController` for `kind` `roku`. Control is ECP, the External Control Protocol: Roku's HTTP control on TCP 8060, which needs no key. Playback is `AirPlayController` (`devices/airplay.py`) with the Apple TV config. Ports 7000 and 8060 keep answering in standby.

- Requests go only to the saved address, on fixed paths, with no redirects, a 3 s timeout and at most 64 KB read. An XML reply with a DTD is rejected.
- `check`: `GET /query/device-info` (`power-mode`), then `GET /query/active-app`. Only `power-mode` `PowerOn` is on: any other value is `ASLEEP`; standby reads `Ready`, and `Headless` for about 2 s while it wakes. The app in front is `IDLE` when it is the home screen (an app with no `id`, or `type` `home`), a screensaver, an input (`type` `tvin`, for example HDMI or antenna: the TV cannot say whether anyone is watching it, and a cast switches away from the input by design), or the Roku's AirPlay screen (app id `586995`), which the TV stays on after our own cast ends. Any other app is `BUSY` (`tv_busy`). No app element is `UNKNOWN`, as is an unreadable or refused reply, and nothing is sent. No answer is `TvUnreachable`.
- Default since Roku OS 14.1 is limited mode: only the two queries above answer, and key presses are refused with 403.
- `wake`: `POST /keypress/PowerOn` is tried first; limited mode refuses it (403), which is not a failure. Then the launch wakes the TV by starting the video over AirPlay: opening the AirPlay connection alone does not wake it. The TV is on in about 3 s. Its own start-up then switches to its home screen or last input and ends that video about 3 s later. So the launch closes the video, waits until the app in front has stayed the same for 3 s (at most 8 s), and plays again. If the TV is not on 8 s after the first launch, the cast fails with `TvWakeRefused` (`tv_wake_refused`). A `stopped` within 10 s after a wake is taken as the TV's start-up, not the viewer, and the video is started again at most once. Accepted limit: a viewer who presses Back within those 10 s sees it restart once. The app the TV started into does not count as busy; an app opened since does. A recovery never wakes a sleeping TV.
- `playback` and `replay`: as for the Apple TV, with `position` always `None`. Back is `playbackState:stopped` with a clean close, so the cast ends as the viewer left (verified on the TV). A video the TV drops (`notification:itemRemoved`, about 15 s after it starts loading) reads as `dropped`; an `itemRemoved` while the video plays (the old item leaving after a replay) is ignored: the TV never resumes it by itself, and the heal replays it at once once the relay is healthy. A replay brings picture and sound back in about 2 s. A replay is sent only to a TV that is on: `replay` reads the power first and raises `TvCommandFailed("tv not on")` with nothing sent when it is not `PowerOn` (asleep, or unreadable).
- `home` (after a move to another TV) and `end` (stop): the AirPlay session is closed without TEARDOWN (it had no effect), then `POST /keypress/Home` is sent only when our cast put the AirPlay screen up (`_ours`, set when a launch or wake play starts, and cleared when the viewer's stop ends the session or `end` finds the screen gone), the TV is on (`power-mode` `PowerOn`), and its AirPlay screen is in front. Otherwise `end` and `home` read and send nothing and `end` returns None, since the AirPlay screen in front may be someone else's video. A `TvUnreachable` or a cancel leaves the mark, so a later `end` finishes the job. A refusal (403, limited mode) is not a failure, and the TV stays on its AirPlay screen. The AirPlay screen never closes by itself (watched for 10 minutes after the session closed), so `end` returns True when the TV is left on it (Home refused, or still in front after 3 s), and the cast sets `leftOpen`; the cast leaves `leftOpen` alone when `end` returns None. Allowing Network access should let Beamos press Home; this is not tested. Closing the web process sends no key.
- `start_pairing(host, "roku")`: one AirPlay PIN. The TV is saved as soon as the PIN is accepted; the reply has no second `pairing`. When no Roku answers, or `/info` is not a Roku's, it is `TvUnreachable`, which the page shows as `tv_unreachable` ("No Roku answered at that address. Check that it is on."). A successful pairing logs `tv paired tv=<id> protocol=roku`.
- Device id: `/info` `deviceID`. Because ECP needs no key, `finder.confirm` compares that id before anything is sent (as for a Chromecast), so another Roku at the saved address is not played to. A new pairing reads the id again (`finder.learn(tv, fresh=True)`).
- `diagnose` prints `kind: roku` and the same lines as for a Fire TV; it reads only port 8060.

### `pair.py` (the CLI) and `devices/pairing.py` (the browser's PIN session)

The `pair` CLI writes only the TVs file named by `--file`, never the state directory. For a new Apple TV it
asks for the Companion PIN, then the AirPlay PIN. For a saved Apple TV that already has Companion credentials but
no AirPlay ones, it asks only for the AirPlay PIN (the same rule as Pair again in the browser). A running server reads `tvs.json` in the state directory once it exists, so a CLI change
reaches the server only after that file is removed and the controller restarts (see `deploy/README.md`).

The browser pairs through two functions, which `_pair` (the CLI) also uses:

```python
# devices/pairing.py
class Pairing:                      # implements PairingSession; the TV is showing a PIN
    identifier: str
    protocol: str                       # "companion" | "airplay"
    async def finish(self, pin: str) -> str    # pin must be 4 digits, else PairError; returns credentials
    async def close(self) -> None              # idempotent, never raises
async def begin(host: str, protocol: str = "companion") -> Pairing   # companion: scan by host only; airplay: airplay.config(host); none → PairError
```

`class ApprovalError(PairError)` has a `code`, one of `pairing_not_approved`, `pairing_refused` or `pairing_not_remembered`.
Only Fire TV approval raises it (see `firetv.py`); the browser maps the code to its message.
`class KeyUnavailable(PairError)` has the message `The server cannot read or save its own ADB key.` and is raised only by
`start_pairing` in `firetv.py`. `settings.Pairings.start` turns it into `503 pairing_key_unavailable`.

`pyatv` logging stays at WARNING (`serve()`) or above (the CLI), so its pairing debug output is not
written. Neither PINs nor credentials are logged. The browser's pairing responses carry the TV list
without credentials.

### `cast.py`

```python
PHASES = ("idle", "checking_tv", "waking_tv", "starting_stream", "waiting_for_stream",
          "launching", "moving", "reconnecting", "playing", "ended", "failed", "cancelled")
ACTIVE = {"checking_tv", "waking_tv", "starting_stream", "waiting_for_stream", "launching", "moving", "reconnecting"}

class CastBusy(Exception): ...     # start() while a job is active
class CastConflict(Exception): ...   # move() refusals: code not_playing | same_tv

class CastManager:
    def __init__(self, relay: RelayClient, tv: TvController, tvs: Sequence[TvConfig],
                 ready_timeout: float = 90.0, poll_interval: float = 0.25,
                 tv_timeout: float = 30.0, clock=time.monotonic, cast_lifetime: float = 10800.0,
                 before_launch: Callable[[], Awaitable[None]] | None = None,
                 persist: Callable[[tuple[str, str] | None], None] | None = None,
                 monitor_interval: float = 5.0, stall_after: float = 20.0,
                 recover_first: float = 2.0, recover_max_delay: float = 15.0, recover_timeout: float = 120.0,
                 finder: Any = None)
        # the playback monitor and heal timings; the 5 s, 20 s and backoff values are first guesses to tune on hardware
        # before_launch is the allowed devices hook (see Allowed devices below); create_app supplies it
        # finder: the address search (see finder.py); None keeps the behaviour of a fixed address exactly
    def start(self, tv_id: str, url: str | dict, owner: str | None = None) -> dict   # raises KeyError for unknown tv, CastBusy;
                                                        # starts a background task; returns snapshot()
    def snapshot(self) -> dict
    async def cancel(self) -> bool        # cancels an active job, True if one was cancelled
    @property
    def stream_id(self) -> str | None     # the job's stream, if it got one
    @property
    def tvs(self) -> tuple[TvConfig, ...]   # the current list, display order kept
    def replace_tvs(self, tvs: Sequence[TvConfig]) -> None   # a running job keeps the TvConfig it started with
    def tv_in_use(self, tv_id: str) -> bool   # active, playing or paused on that TV, or the target of a move
    def move(self, tv_id: str) -> dict        # returns snapshot(); the move runs in the background
    def release_tv(self, stream_id: str) -> None   # browser stop: if stream_id is the job's stream, end playback
                                                   # on its TV in the background (see Ending playback below)
    def restore(self, tv_id: str, stream_id: str) -> None   # resume a cast saved before a restart, any TV kind (see Restart)
    async def close(self) -> None         # cancels the task on shutdown, then awaits background TV end calls
```

Snapshot: `{"phase", "tv": {"id","name","kind"}|null, "streamId": str|null, "error": null|{"code","message"}, "leftOpen": str|null (the TV's name when `end` returned True, set in the background after a Stop, so it may appear a few seconds later; not in the project API's cast view),
"startedAt": ISO-8601 UTC|null, "waitedSeconds": int|null, "moveError": null|{"code","message"}, "finding": str|null, "found": str|null, "screen": str|null, "waitingFor": "browser"|null}`. `waitingFor` is set while the desktop app downloads a browser that the page needs; it is not in the project API's cast view. `screen` is the relay's `screen` at the monitor's last reading, so
`"reconnecting"` while a `playing` cast shows that screen instead of the picture; it is not in the project API's cast view. `finding` is the name of the TV being
searched for while a search runs; `found` is the name of a TV that was found at a new address, shown for 60 s.

`moveError` is the reason the last move did not happen (see Move below); it is cleared by the next move
that starts or succeeds.

Finding a TV (`_find_tv`): a cast or move whose first check fails with `tv_unreachable`, or with `tv_needs_pairing` on a Fire TV,
calls `finder.locate(tv)` once. When that returns the TV at its new host, the check is repeated once with it and a failure then is
final; otherwise the original failure stands. The phase stays `checking_tv`, and a Stop during the search ends the cast as `cancelled`.
Every check, launch and replay of a TV goes through `_check_tv`, `_launch` and `_replay`, which call `finder.confirm(tv)` first (False: `TvUnreachable`,
"another device answers there") and then `finder.learn(tv)` after a good check. Without a finder these are the plain controller calls.

Move (page casts only): `move` refuses with `CastConflict("not_playing")` unless the page's cast is
`playing` and no pause or stop holds the control lock, and with `same_tv` when the target is the TV
already showing it. The move steps, under the control lock, with phase `moving`:

1. `relay.current()`. A relay error fails the move with that code. If the relay is idle or its
   `streamId` is no longer this cast's, the cast ends (`ended`, the TV is not touched). If the state is
   not `ready` or the playlist URL is not a valid `/live.m3u8` URL, the move fails `stream_not_ready`.
2. Check the target TV. `ASLEEP`: wake it once and check again. Not `IDLE` fails with `tv_busy`,
   `tv_unknown` or `tv_wake_failed`.
3. Before the launch, the allowed devices hook runs (`clients_not_applied` if it cannot be applied while
   restrict is on). Then `launch_if_idle(target, playlist)` for the same playlist. `ASLEEP`: wake once
   and launch again. Not `IDLE` fails as in step 2. A failed launch fails `launch_failed`; no answer
   fails `tv_unreachable`.
4. Success: the cast's TV becomes the target, phase `playing`, `moveError` null. After the lock is
   released the old TV is handed back, best effort (a failure is logged as `home_failed` only): an
   Apple TV's AirPlay session is ended and it gets the home button; a Chromecast closes Beamos's player only; a Fire TV gets the guarded Home key (see `firetv.py`).

A failed move keeps the cast `playing` on its current TV, sets `moveError` (the `MESSAGES` text with
the target TV's name) and never stops the relay stream. A stop or shutdown during a move cancels it and
ends the cast as `cancelled`, as for other active phases. The playlist URL is never logged or stored
in the job state.

Job steps (the server owns everything; closing the browser changes nothing):

1. `starting_stream`: `relay.start(url)`. `relay_busy` → fail `relay_busy`; other relay errors fail
   with their code. Remember `streamId`. This runs first, so a TV is never checked or woken for a cast
   that the relay refuses. A failed stream holds nothing: the relay accepts a new stream over it.
2. The TV and the stream get ready at the same time. The phase is the TV's while the TV is not ready,
   and the first failure on either side ends the cast. When the stream side fails, the TV task is
   cancelled before anything else is sent to the TV.
   - The TV (`_ready_tv`), `checking_tv`: `check`. If ASLEEP: `waking_tv`, `wake`, `check` again (still
     ASLEEP → `tv_wake_failed`). BUSY → `tv_busy`; UNKNOWN → `tv_unknown`; `TvUnreachable` or timeout →
     `tv_unreachable`; `TvNeedsPairing` (a Fire TV whose key is missing or refused) → `tv_needs_pairing`.
     Each failure also stops the cast's own stream (scoped), and nothing was played on the TV.
   - Early launch, right after the TV proved `IDLE`: when the kind's `early_launch` is on and the relay's body for this
     stream has an `earlyPlaylistUrl`, the TV gets that playlist now, as in step 4, and shows the relay's starting screen
     until the stream is ready. The phase is `launching`, then `waiting_for_stream`. A relay without that field, or a stream
     that is ready first, means a launch in step 4.
   - Once launched early, the TV is read with `playback` every `monitor_interval`. `stopped` (the viewer closed the player):
     log `viewer_stopped`, the cast becomes `ended`, its own stream is stopped (scoped) and the TV is sent nothing.
     Every failure and a cancel call `end` on the TV, which closes only Beamos's own player.
   - The stream (`_wait_for_both`): poll `relay.current()` every `poll_interval`. Body `streamId` absent
     or different → `stream_replaced` (do not touch the relay). `failed` → `stream_failed`. `idle` →
     `stream_stopped`. Poll errors are tolerated until the deadline, `ready_timeout` after the 202: a
     stream not ready by then → `stream_timeout` and scoped `relay.stop(own id)`. The deadline moves on
     while the stream is ready, so a slow TV does not use it up; each TV call has its own timeout.
   - While the relay's body has `waitingFor: "browser"`, the desktop app downloads a browser that the page needs. That time
     does not count, and the relay ends it after 10 minutes. A player that was launched early is closed. From then on nobody
     counts as asking: the launch in step 4 calls the optional `nobody_asks(tv)` first, and a kind with `wake_interrupts` is
     not woken but fails with `browser_ready`.
3. `waiting_for_stream`: only while the TV is ready and the stream is not. The step ends with a reading
   taken after the TV became ready, so a stream lost meanwhile is never launched.
4. `launching`, unless the TV was launched early: `playlistUrl` must be an `http`/`https` URL ending in `/live.m3u8` (else `stream_failed`
   and scoped stop of own stream). Then the allowed devices hook runs (`clients_not_applied` and
   scoped stop of own stream if it fails while restrict is on), then `launch_if_idle(tv, playlistUrl)`.
   The controller starts playback on the TV (AirPlay for an Apple TV).
   ASLEEP → wake, then `launch_if_idle` once more. Not launched → `tv_busy` / `tv_unknown` /
   `tv_wake_failed` and scoped stop of own stream. `TvCommandFailed` → `launch_failed` and scoped
   stop. `TvUnreachable` → `tv_unreachable` and scoped stop. `TvNeedsPairing` → `tv_needs_pairing` and scoped stop.
5. `playing`. The status endpoint turns `playing` into `ended` once the relay reports a different
   or no `streamId`.

Resume (`resume`) runs the same job steps, except that it never wakes a TV, so the allowed devices hook runs before
its launch too. A resume of a Chromecast starts the player again.

Ending playback: after a pause, a stop of a playing cast, or a browser stop of its stream, the cast
calls `end` on its TV in the background (`_end_on_tv`), once for each stream unless it failed. The reply does not wait for it, failures are
logged as `end_failed` only, and `close()` awaits these calls. A pause on a Chromecast therefore closes
its player, and on a Fire TV sends Home, which closes the page; resume starts it again. When a stream ends on its own (the relay stream ended or was replaced, or a
paused cast expired), the same `end` call runs on its TV, best effort. When `end` returns True (a Roku left on its AirPlay screen), the cast sets `leftOpen` to the TV's name in the background (a None answer, nothing ended on a Roku, leaves `leftOpen` as it was); the page then shows the sentence "<TV> stays on its AirPlay screen until you press Home on its remote." It is not set after a move or a pause.

Playback monitor (every TV kind, phase `playing`): while a cast plays, a monitor task (separate from the job task, so a
new cast or a stop is never blocked) reads the relay and its TV with `playback` every `monitor_interval` (5 s). The relay first:
idle or another stream ends the cast (`ended`, `end` on the TV), and `failed` fails it with `stream_failed`, `end` on the TV and a
scoped stop, although the TV may still be playing the screen or its buffer. A relay error changes nothing. Then each reading of the TV:
- Unreadable (`TvUnreachable` or timeout): log `monitor=unknown` and do nothing. A Chromecast keeps playing without
  Beamos, so a lost connection is never a reason to replay.
- `stopped` (the viewer ended it, or another app or media took over): log `viewer_stopped`, the cast becomes `ended`
  and its own relay stream is stopped (scoped). Never replayed, and nothing is sent over the other app. `cast.py` itself sends the TV nothing here; a
  Fire TV's controller closes our own page after Back (see `firetv.py`).
- `paused`: the viewer's choice, never a stall. The progress clock is reset.
- `gone` starts a heal at step `reconnect`; `error` starts one at step `replay`. Both log
  `stall reason=gone|error elapsed=<s>` first.
- `dropped` (Roku only, reported only while the TV is also loading) starts a heal at step `replay`, and that replay skips the settle wait (`settle_after`) once the relay is `ready`. It logs `stall reason=dropped elapsed=<s>` first.
- `playing` with a position that moved more than 0.5 s since the last reading (or with no position reported) is
  progress. `buffering`, or `playing` with the position stuck, is not. When there has been no progress for
  `stall_after` (20 s), log `stall reason=buffering|no_progress elapsed=<s>` and start a heal at step `wait`.
- Events the reading carries are logged as `receiver=<names>`.

Heal (one policy for every TV kind; phase `reconnecting`, page "Reconnecting to <TV>…"): the job task runs it. The
give-up limit, `recover_timeout` (120 s), measures time spent continuously failing to get the picture back, with a
backoff of `recover_first` 2 s doubling to `recover_max_delay` 15 s. Both carry over from one heal to the next until the
monitor confirms the picture is back: a reading with the position advancing more than 0.5 s since the last one, or, for
a reading with no position (or `paused`), `confirm_after` (15 s) after the heal ended (log `recovery confirmed`). While the relay
shows a screen nothing is confirmed: a moving screen is not the picture. Then
the next heal starts a fresh clock and backoff. Flap bound: a heal that is the 11th (`flap_heals` 10) to start within
`flap_window` (600 s) gives up, however the earlier ones ended. Each round sleeps the backoff (not before the first
check of a heal that starts already past the limit or flapping), then:
- Relay check first: `relay.current()`. Idle, or another stream: the cast ends (a restored cast is forgotten
  instead), even past the limit. Then, past the limit or flapping: give up (below). `failed`: `stream_failed`, end
  the session on the TV, and scoped stop. A relay error or not `ready`: wait.
- Read the TV (not at step `reconnect`). `stopped`: ended and stopped, as above. `paused`, or `playing` whose position
  has moved from the stall position: back to `playing` (log `phase=playing healed`). `gone`: step `reconnect`.
- Otherwise take the step and move on: `wait` does nothing; the next step is `replay` only once the relay has been
  `ready` for `settle_after` (30 s) without a break, counting the `stall_after` before the heal as ready (a relay error
  or a not-ready answer restarts that count). After a relay freeze the real TV refilled its buffer and played again by
  itself about 18 s after the relay came back, and a replay then would restart it; a round that reads the TV playing
  again ends the heal as `healed`. `replay` plays the playlist
  again on the open session (`replay`); a failure goes to `reconnect`. The round after a replay only reads, and
  without progress it goes straight to `reconnect`. `reconnect` ends the TV's player (`end`), then
  `launch_if_idle` with the same playlist: if the TV is launched, back to `playing` (log `phase=playing reconnected`);
  otherwise it stays at `reconnect`. No wake is sent.
- Every step logs `heal step=<wait|replay|reconnect|attach> result=<…> elapsed=<s>`, elapsed being time in this heal.
  Giving up: log `heal result=gave_up elapsed=<s> failing=<s> heals=<n>`, fail with `tv_lost`, end the session on the
  TV, and scoped stop.
- Back to `playing` starts a new monitor. The project API reports `reconnecting` as `launching`.

Restart (every TV kind): `persist` receives `(tv_id, stream_id)` while a page cast is `playing` or `reconnecting` on any
TV, or was launched early on one, and `None` otherwise. The server writes that to `cast.json` (see `state.py`). `restore(tv_id, stream_id)` (called
once at startup) starts a heal at step `attach` with the restored flag. Its relay check is the one above: no ready stream
with that id clears the saved cast, nothing is played and nothing runs. Then one reading decides:
- `playing`, `buffering` or `paused`: the cast is re-attached (phase `playing`, monitor started, log
  `phase=playing attached`). Nothing is replayed. This is how a Chromecast that kept playing comes back.
- `stopped`: ended and stopped. `gone` or `error`: step `reconnect`, so an Apple TV's dropped session is reconnected.
- A TV that can't be read yet: the step stays `attach` until the deadline.

A TV that is unknown, an Apple TV without `airplay_credentials`, or a cast that is not idle is not restored. A project API
cast comes back as a page cast without its `castId`.

Cancel: the task is cancelled; phase `cancelled`. Cancel does not call the relay itself (the stop
endpoint does), with one exception: a cancel during `starting_stream` waits for the relay's answer
and then stops the job's own new stream (scoped), so no stream is orphaned. `start()` also refuses
while a previous job's task is still running its cleanup. An unexpected error fails with `internal`
(`Something went wrong. Try again.`) and stops the job's own stream.

Shutdown (`close()`, called from the app's cleanup) reuses cancel: during `starting_stream` it waits
for the start reply (bounded by the relay client timeout) and the job stops its own new stream;
during `checking_tv`, `waking_tv` and `waiting_for_stream` it cancels and then stops the job's own
stream, scoped, so a replacement gets `409` and keeps running; once the TV was launched early, during `launching` and after `playing` nothing is stopped, because the TV may be playing it (the TV controller's `close()` ends its AirPlay sessions). A
finished job still running its own cleanup is awaited, not cancelled. Each stream is stopped at
most once. Scoped-stop failures during cleanup are logged by code only and never change the
reported error.

Error messages (exact copy, `<TV>` is the TV name):

| code | message |
|---|---|
| `tv_busy` | `<TV> is playing something, so nothing was sent to it.` |
| `tv_unknown` | `Couldn't tell whether <TV> is playing, so nothing was sent to it.` |
| `tv_unreachable` | `Can't reach <TV>. Check that it is on and connected.` |
| `tv_wake_failed` | `<TV> didn't wake up.` |
| `launch_failed` | `Couldn't start the video on <TV>.` |
| `clients_not_applied` | `Couldn't apply the allowed devices list on the Beamos service, so nothing was sent to <TV>.` |
| `relay_busy` | `Another stream is already running. Stop it first.` |
| `relay_rejected` | `The Beamos service couldn't use that link.` |
| `relay_unreachable` | `Can't reach the Beamos service.` |
| `relay_auth` | `The Beamos service refused this controller. Check its token.` |
| `relay_bad_response` | `The Beamos service sent an unexpected reply.` |
| `stream_failed` | `The stream failed to start.` + (` ` + the fixed text for the relay's error code, when it is a known code; raw service text is never shown) |
| `stream_stopped` | `The stream stopped before it was ready.` |
| `stream_replaced` | `Another stream replaced this one before it was ready.` |
| `stream_timeout` | `The stream wasn't ready after 90 seconds.` |
| `browser_ready` | `The browser for this page is ready now. Cast again to start on <TV>.` (after a download, on a TV that Beamos cannot open its player on without covering another app) |
| `stream_not_ready` | `The stream isn't ready right now. Try again in a moment.` (move only) |
| `tv_needs_pairing` | `<TV> needs to be paired again before it can play. Open Settings and choose Pair again.` (raised at once for an Apple TV without `airplay_credentials`; nothing is started, woken or sent) |
| `tv_lost` | `Lost the connection to <TV> and couldn't get the video back on it.` (recovery gave up; the relay stream is stopped) |
| `tv_wake_refused` | `<TV> didn't wake up. Turn it on with its remote, then try again. To let Beamos turn it on, allow Network access on the Roku in Settings › System › Advanced system settings › Control by mobile apps.` (a Roku not on 8 s after the first AirPlay launch; its session is closed; see `roku.py`) |
| `tv_app_closed` | `Open Beamos on <TV>, then cast again.` (a Fire TV on which the Beamos app did not open within 20 s; see `firetvapp.py`) |

### `discovery.py` (the address search; knows nothing about saved TVs)

```python
NAME_MAX = 40; LIMIT = 128; RESERVED = 8; CONNECT_TIMEOUT = 0.8; READ_TIMEOUT = 3.0; SWEEP_BUDGET = 14.0; MAX_REPLY = 64 * 1024
@dataclass(frozen=True)
class Found:
    kind: str                 # "appletv" | "chromecast" | "firetv" | "firetvapp" | "roku"
    host: str
    name: str = ""
    possible: bool = False    # looks like that kind but could be something else
    listed: bool = True       # False: a Cast device without a screen; only used to recognise saved TVs
    device_id: str | None = field(default=None, repr=False)
class Prober:
    def __init__(self, *, dial=<identity>, serial=None, limit=LIMIT, connect_timeout=CONNECT_TIMEOUT, read_timeout=READ_TIMEOUT)
    async def read_id(self, kind: str, host: str) -> str | None     # never raises (except CancelledError)
    async def sweep(self, networks: Sequence[str], on_found, *, saved: Collection[str] = ()) -> None
    async def sweep_ids(self, kind: str, networks: Sequence[str], on_found) -> None
    async def close(self) -> None
```

- Probes: Apple TV = AirPlay `GET /info` on TCP 7000 (a plist whose `model` starts with `AppleTV`, named and id'd from it). A Roku is `GET /info` on the same port with `integrator` `Roku` or `operatingSystem` `RokuOS`: it is listed by name, is never `possible`, and no other port is probed. Chromecast =
  the Cast device-info reply on 8443 (HTTPS, self-signed), then 8008 (plain). Fire TV = TCP 5555 open. A host with a Cast reply is a
  Chromecast, not a Fire TV. A Cast device with a screen (or unknown) is listed; one that reports no screen is `listed=False`.
  A Fire TV is always `possible`, and AirPlay models `Mac`, `iMac` and `AudioAccessory` (HomePod) are never a Fire TV.
- `saved` lists the kinds that are in the TV list. When Fire TV is one of them, a Fire TV reply also asks for its serial, through the `serial` function (with our existing key only), within 5 s.
- The probes, `match` and `read_id` of each kind are in its module (`devices/*.py`, see DEVICES.md); this module only opens the connections.
- A sweep holds one of `limit - RESERVED` slots for each network operation, and `read_id` holds one of the `RESERVED` (8) other slots, so at
  most 128 sockets are open at once and a sweep never makes a single read wait. A reply is read for at
  most `read_timeout` and at most `MAX_REPLY` bytes. The connect timeout shrinks as the host count grows, so a sweep fits `SWEEP_BUDGET`.
- One failing host never ends a sweep. `dial(host, port)` maps an address to the one dialled (tests use it), and None refuses it.
- `read_id` gives the id of a known kind at one address: Apple TV and Roku `deviceID`, Chromecast `ssdp_udn`, Fire TV the serial. None when nothing
  answers. Ids are lower-cased and must match `[A-Za-z0-9:._-]{4,80}`.

### `finder.py` (the one TV search and the moves it makes)

```python
class NoNetworks(Exception)
class Finder:
    def __init__(self, state: SavedState, prober: Prober, *, in_use: Callable[[str], bool], saved: Callable[[], None],
                 push: Callable[[], Awaitable[Any]], clock=time.monotonic, search_timeout=20.0, cast_timeout=12.0,
                 keep=120.0, again_after=60.0, blocked: Callable[[], bool] | None = None, blocked_timeout=600.0)
    def networks(self) -> list[str]        # the /24 of each saved TV in list order, then state.networks; unique; at most MAX_NETWORKS
    def start(self) -> None                # NoNetworks when networks() is empty; joins a running search, else starts one
    def view(self) -> dict                 # the GET /api/discovery shape
    async def confirm(self, tv: TvConfig) -> bool    # False only when the id is read at the address and is another device's
    def learn(self, tv: TvConfig, fresh: bool = False) -> None  # background id read; an Apple TV always, others only without an id unless fresh=True (read again, after a new pairing); never raises
    async def locate(self, tv: TvConfig) -> TvConfig | None   # the TV with its new host when found and moved, else None
    async def close(self) -> None          # cancels the search and the learn tasks, then waits; nothing starts after
```

- The page search holds one lock and runs under `search_timeout` (20 s), counting the wait for the lock. A partial search (timeout or error) only learns ids and never
  moves a TV, because a duplicate id may be in the part not seen. A finished search is kept for `keep` (120 s) and then reads as `idle`;
  there is no timer.
- `blocked` is only given by the Mac app (`create_app(lan_blocked=…)`): whether macOS keeps the program off the local network. A page search first asks it once a
  second until it says no, for at most `blocked_timeout`, and only then starts its sweep and its `search_timeout`. Meanwhile, and after that time has run out, `view` also has
  `"blocked": true`; otherwise it has no such key.
- `locate` runs at most once per TV per `again_after` (60 s) and records its start before searching. A cast has priority: if a page
  search is still searching, `locate` cancels it, and that search ends as a partial one (ids only, no moves). A search already done is
  never cancelled. Then `locate` sweeps only the TV's own kind, under the same lock, for at most `cast_timeout` (12 s). A cancel (Stop)
  releases the lock and cancels its sweep. A `locate` that finishes during shutdown saves nothing.
- `_apply` is synchronous. It moves a saved TV when its own id (of its kind) was seen at exactly one address other than its own, when
  it is not in use (a cast may move its own TV), and when no other TV claims the same address. Two TVs that swapped addresses are both
  corrected. A TV that must give up its address (displaced) takes an address that a moved TV has just left, so addresses stay unique;
  when a displaced TV is in use, the move that displaces it is dropped. Then TVs without an id learn one from a device at their address.
- Moves go through `state.move_tvs` (tvs.json first, then tv-ids.json). A save error is logged and nothing moves.
- `view`: `networks` lists `networks()` with `saved: true` for the user's own list (removable) and `saved: false` for the network of a
  saved TV (always searched). `tvs` lists the listed results in arrival order with `possible`, and `saved` is the name of the saved TV
  with that id, else the saved TV of the same kind at that host unless both ids are known and differ, else null. A result that a saved TV at that host can
  switch to has that TV's `name` and its id as `switch`; one whose kind the saved TV has replaced counts as saved. No device id is in it.
- Log lines: `tv search done found=<n> partial=<bool>`, `tv=<id> address=searching`, `tv=<id> address=updated`. Never an address or an id.

### `settings.py` (pairing and TV list rules for the browser)

```python
MAX_TVS = 8; PAIRING_TTL = 120.0
class SettingsError(Exception): status: int; code: str

def derive_id(name: str, taken: set[str]) -> str
    # lowercase; each run of characters outside [a-z0-9] becomes "-"; trimmed; cut to 32; empty → "tv";
    # if taken, "-2", "-3", … are appended with the base cut so the whole id stays within 32 characters
def public_tvs(tvs, needs_pairing=lambda tv: False) -> list[dict]   # [{"id","name","host","kind","needsPairing"}]: no credentials, no companion_port;
                                           # needsPairing: an Apple TV or a Roku without airplay_credentials, or a Fire TV for which
                                           # needs_pairing(tv) is true (the Fire TV controller's answer); false for Chromecast

class Pairings:
    def __init__(self, tv: TvController, clock=time.monotonic, ttl: float = PAIRING_TTL)
    async def start(self, entry: dict, protocol: str = "companion") -> str   # protocol "companion" | "airplay" | "adb" | "roku"; one pairing
                                                    # at a time: 409 pairing_in_progress while one is
                                                    # open or starting; the TV start is bounded to 30 s; PairError,
                                                    # TvUnreachable, OSError or timeout → 502 tv_unreachable.
                                                    # For "adb" the time limit is APPROVAL_TTL + 15 s: the Fire TV
                                                    # session gives its own error at 90 s, the timer only cleans up
    async def approve(self, pairing_id: str) -> dict | None   # "adb" pairings only: 404 pairing_not_found for an unknown, expired
                                                    # or other pairing; None while waiting; on ApprovalError: close, then
                                                    # 409 with its code; any other error: close, 409 pairing_refused;
                                                    # approved: close, return the saved entry
    async def finish(self, pairing_id: str, pin) -> tuple[dict, str, str, str]   # (entry, protocol, identifier, credentials);
                                                    # the TV's PIN check is bounded to 30 s (a timeout is pairing_failed)
    @property
    def tv_id(self) -> str | None                  # id of the TV a pairing is for, from the start of start() until it fails or its close has finished (a search never re-addresses it)
    async def cancel(self, pairing_id: str) -> None         # closes the open pairing if the id matches; else nothing
    async def close(self) -> None                                            # app shutdown
```

A pairing is open for 120 s (for a Fire TV, see `start`) and is always closed when it succeeds, fails, is cancelled, expires or the
app shuts down. A PIN that is not 4 digits is `400 bad_pin` and leaves the pairing open. For a `PairStep` with `code`, the
session reads the text itself (at most 40 characters), and its `ApprovalError` (`bad_pin`, `wrong_code`, `code_expired`,
`too_many_tries`) leaves the pairing open too. A Fire TV pairing has no PIN:
`finish` on it is `400 bad_pin` and leaves it open. A PIN the TV
refuses closes the pairing with `409 pairing_failed`. A pairing past its deadline answers
`404 pairing_not_found`. Ids are opaque (`secrets.token_urlsafe`) and compared in constant time.

## Browser API (`app.py`)

`create_app(config: Config, tv: TvController, relay_session: aiohttp.ClientSession | None = None,
clock=time.monotonic, ready_timeout: float = 90.0, poll_interval: float = 0.25,
pairing_ttl: float = 120.0, prober: Prober | None = None, plugins_dir: Path | None = None,
github: GitHub | None = None, github_login_web: str = "https://github.com", check_ttl: float = CHECK_TTL,
plugin_store: Path | None = None) -> web.Application`. `plugins_dir` None means no plugins; `__main__.serve` passes `plugins_dir(os.environ)`. `github`, `github_login_web` and `check_ttl` are for tests and the development server only; `__main__.serve` passes `plugin_store=store_dir(os.environ)` and nothing else of the four. `prober` None dials nothing (tests); `__main__.serve`
passes `Prober(serial=controller.serial)`. The finder is built before `restore()` and given to the cast manager; on cleanup it is closed
before the cast manager, and the prober after it. It builds `SavedState` from the config (a `ConfigError`
stops startup) and the cast manager from the saved TV list. `__main__.py`: `python -m beamos_web` serves;
`python -m beamos_web hash-password` reads a password twice with `getpass` and prints the hash;
`python -m beamos_web diagnose --tv <id> [--wait 10]` runs the read-only diagnostic. `python -m beamos_web pair --id <id> --name <name> --host <ipv4> --file <path>` pairs one TV over
Companion: PIN read with `getpass`, credentials written only into the TVs file (validated with
`parse_tvs`, private temp file then atomic rename, other TVs kept, a re-paired TV keeps its
`companion_port` only at the same host, unchanged on any failure), never
printed, logged or passed on a command line.

All responses: `Cache-Control: no-store` (a plugin route may set its own),
`X-Content-Type-Options: nosniff`,
`Referrer-Policy: no-referrer`, `Cross-Origin-Opener-Policy: same-origin`,
`Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self';
img-src 'self'; media-src blob:; font-src 'self'; manifest-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'`, and
`Strict-Transport-Security: max-age=31536000` when the origin is https. No aiohttp access log.
Request bodies over 16 KiB are rejected. Errors are `{"error": {"code", "message"}}`.

Cookie `__Host-beamos=<session id>; Path=/; Secure; HttpOnly; SameSite=Strict` (no Max-Age, so it
ends with the browser; the server expires it after 12 h anyway).

**Desktop app.** `create_app(app_keys=OneTimeKeys())` is for an app that opens its own window; no environment variable turns
it on, so a server never has it. The app makes a key, valid once and for 60 seconds, and opens
`GET /app/open?key=<key>`, which starts a session and goes to `/`; a used, old or wrong key gets `403`. The cookie is then
named `beamos` and has no `Secure`, because WebKit drops a `__Host-` cookie on `http://127.0.0.1`, and on macOS 15 every
`Secure` one; its other attributes stay the same. Sessions last until the app quits. `/api/login` and `/api/password` do not exist, `GET /api/session` also has `"app": true`, and the page
hides the password form, the Password section and `Sign out`.

With `create_app(app_update=…)` the app also has these, and the page shows Updates in Settings. On a server they are `404`.

| Route | Needs | Answer |
|---|---|---|
| `GET /api/app/update` | session | `200` with what the app last said: `{"installed", "auto", "lastCheck", "phase", "percent", "error", "version", "notes"}`, or `{}` before that. `version`, `notes` and `error` are plain text, written elsewhere: the page never treats them as HTML |
| `POST /api/app/update/check`, `/install`, `/cancel` `{}` | session+CSRF | `202`; `cancel` ends only the wait for playback to stop; `400 bad_request` for any field |
| `PUT /api/app/update/auto` `{"on": bool}` | session+CSRF | `202`; `400 bad_request` |

They only pass a wish on. The app decides which version, from where, and installs nothing before a click in its own dialog,
because a plugin's code in the page can send the same requests.

Mutating requests (`POST`, `DELETE`) must carry `Origin` equal to `BEAMOS_WEB_ORIGIN` (else `403
csrf_failed`); authenticated ones also need `X-CSRF-Token` equal to the session's token. The order is
session (`401 unauthorized`), Origin, then CSRF token, and only then the route's own checks (for
authenticated routes; login has no session and checks Origin only).

| Route | Auth | Result |
|---|---|---|
| `GET /` | no | `static/index.html` with the plugins' stylesheet and script tags (see `plugins.py`) |
| `GET /favicon.ico` | no | `static/favicon.ico` as `image/x-icon`; read at startup |
| `GET /static/manifest.webmanifest` | no | `static/manifest.webmanifest` as `application/manifest+json`; read at startup. Exact routes, not part of the extension list below |
| `GET /static/{name}` | no | files in `static/` with extensions `.js` `.css` `.svg` `.png` `.webp` `.woff2` (text types as utf-8). The name must match `[A-Za-z0-9][A-Za-z0-9._-]{0,127}`, contain no `..`, and be a regular file directly in `static/`; else `404` |
| `GET /static/devices/{name}` | no | the TV kinds' browser files in `static/devices/`, same checks as `/static/{name}`; else `404` |
| `GET /plugins/{plugin}/{name}` | no | files in `static/` of an installed plugin, same checks as `/static/`; `404` for an unknown plugin |
| `GET /healthz` | no | `200 {"ok": true}` |
| `GET /api/session` | no | `{"authenticated": false}` or `{"authenticated": true, "csrfToken", "tvs": [{"id","name","kind"}], "canSave": true|false}`; `canSave` is false when no state directory is configured |
| `POST /api/login` `{"password"}` | Origin | `204` + cookie (new session id); `401 bad_password`; `429 rate_limited` with `Retry-After`. Check, verify and count run under one lock, so parallel guesses cannot pass the limit |
| `POST /api/logout` | session+CSRF | `204`, cookie cleared, session dropped |
| `POST /api/password` `{"current","new"}` | session+CSRF | `204`; `401 bad_password` (counts toward the login limit); `429 rate_limited` with `Retry-After`; `400 weak_password` when `new` is not 12 to 1024 characters (checked before `current`, so it is not counted); `400 bad_request` when the body is not an object, `current` is not a string of at most 1024 characters, or `new` is not a string; `503 state_unavailable` when `canSave` is false or the save fails. On success every other session is signed out; this one stays |
| `GET /api/status` | session | `200 {"cast": snapshot, "relay": {"reachable", "state", "streamId", "error"}, "device": null \| {"state", "streamId", "error", "screen", "waitingFor"}}`. `device` is the stream for a browser: `null` when the relay is older than it, and `state` is null when the relay does not answer. `screen` is `starting` or `reconnecting` while the relay shows that clip, else null. `page` is a short hash of the server's own page files; the page has the one it was loaded with in `data-page` on `<html>`, and says so when they differ. In the desktop app `notice` is also there while the app has a text to show |
| `GET /api/tvs` | session | `200 {"tvs": [{"id","name","host","kind","needsPairing"}]}`: the saved list, without credentials or `companion_port`; `needsPairing` is true for an Apple TV or a Roku without AirPlay credentials, and for a Fire TV whose key is missing or was refused |
| `POST /api/tvs` `{"kind":"chromecast","host","name"?}` | session+CSRF | `201 {"tvs": [...]}`. Adds a Chromecast. The server connects to `host` and reads the device's name, which is used when `name` is absent or blank. `name` is trimmed and at most 40 characters. `400 invalid_tv` (bad address, a loopback, link-local, multicast, `0.0.0.0` or `255.255.255.255` address (refused before connecting), bad or duplicate name, address already saved, `kind` not `chromecast`, or any other key); `409 tv_limit`; `502 tv_unreachable` (any failure: nothing answers Google Cast within 10 s, or the name read fails within 4 s more; the whole call waits at most 16 s); `503 state_unavailable`. The allowed devices list is pushed to the relay at once |
| `POST /api/pairing` `{"name","host"}`, `{"kind":"firetv","name","host"}` or `{"id"}` | session+CSRF | `201 {"pairing": {"id", "expiresIn": 120, "protocol"}}`; `expiresIn` is 90 and `protocol` is `adb` for a Fire TV. `protocol` is `companion` or `airplay`: `airplay` for `{"id"}` when the saved Apple TV has Companion credentials but no AirPlay ones, otherwise `companion` (always `companion` for `{"name","host"}`). `{"name","host"}` adds a new Apple TV (id derived from the name); `{"kind":"firetv",...}` adds a Fire TV, approved on the TV rather than by PIN; `{"kind":"roku","name","host"}` adds a Roku with one AirPlay PIN, answering `201 {"pairing": {"id", "expiresIn": 120, "protocol": "roku"}}`; `{"id"}` pairs a saved TV again (a saved Fire TV again uses `adb`, keeps its id and address, and its approval updates that same entry). `{"kind":"firetvapp","name","host"}` adds a Fire TV through the Beamos app, and `{"id","kind":"firetvapp"}` switches a saved `firetv` to it and keeps its id, name and address; both answer with `expiresIn` 300 and `protocol` `firetvapp`, and a switch during a cast to that TV is `409 tv_in_use`. A new add whose address is already saved, or a special address (loopback, link-local, multicast, `0.0.0.0`, broadcast), is `400 invalid_tv`. A Chromecast id is refused. `400 invalid_tv` (bad name, not an IPv4 address, host already used, unknown id, a Chromecast id, or both or neither form); `409 tv_limit` (new TV, 8 saved); `409 pairing_in_progress`; `502 tv_unreachable`; `503 pairing_key_unavailable` (a Fire TV add, when the server cannot read or save its ADB key); `503 state_unavailable` |
| `POST /api/pairing/{pid}/pin` `{"pin"}` | session+CSRF | `200 {"tvs": [...]}`, saved and usable at once. After a Companion step whose AirPlay step starts, also `"pairing": {"id", "expiresIn", "protocol": "airplay"}` (a new id for the second PIN). The TV is saved after each step, so one whose AirPlay step never finished shows `needsPairing: true`. If the AirPlay step can't start, the reply has no `pairing`. A Roku has one step only, so its reply has no `pairing`. `400 bad_pin` (pairing stays open); for `firetvapp` also `409 wrong_code`, `409 code_expired` and `409 too_many_tries` (it stays open), and `409 tv_in_use` for a switch during a cast; `404 pairing_not_found` (expired or unknown); `409 pairing_failed` (the TV refused; pairing is over); `400 invalid_tv` if the resulting list is invalid; `503 state_unavailable` on save failure |
| `POST /api/pairing/{pid}/approval` `{}` | session+CSRF | Fire TV pairings only. `202 {"pairing": {"state": "waiting"}}` while the TV has not yet been approved; `200 {"tvs": [...]}` once it is approved and remembered, the Fire TV saved with `kind` `firetv`. `409 pairing_not_approved`, `409 pairing_refused` or `409 pairing_not_remembered` (each ends the pairing, see the table below); `404 pairing_not_found` (expired, unknown, or not a Fire TV pairing); `503 state_unavailable` on save failure. Never blocks for more than a moment |
| `DELETE /api/pairing/{pid}` | session+CSRF | `204` always (cancels the pairing if it matches) |
| `DELETE /api/tvs/{tv_id}` | session+CSRF | `200 {"tvs": [...]}`, for either kind. `404 unknown_tv`; `409 tv_in_use` (also while an open pairing is re-pairing that TV); `409 last_tv`; `503 state_unavailable`. The relay is checked first, so a cast that has already ended does not block the delete. The allowed devices list is pushed to the relay at once |
| `GET /api/discovery` | session | `200` with the search view (see `finder.py`). Never starts a search |
| `POST /api/discovery` `{}` | session+CSRF | `202` with the view; the search runs in the background, and a POST during a search joins it. `400 no_networks` when no network is known; `503 state_unavailable` |
| `PUT /api/settings/networks` `{"networks": [...]}` | session+CSRF | `200` with the view. Replaces the user's whole list, each entry an IPv4 address or a /24 range; the networks of saved TVs count toward the 4. The body has only `networks`. `400 invalid_networks`; `503 state_unavailable`. The route only saves and returns the view; the page starts the search itself with `POST /api/discovery` |
| `GET /api/settings/clients` | session | `200 {"restrict", "clients", "applied"}`, see Allowed devices list below |
| `GET /api/settings/buffer`, `PUT /api/settings/buffer` `{"megabytes": null \| int}` | session, +CSRF for `PUT` | `200`, see Video buffer below; `400 invalid_buffer`; `503 state_unavailable` |
| `PUT /api/settings/clients` `{"restrict": bool, "clients": [...]}` | session+CSRF | `200` with the same shape; `400 invalid_clients`; `503 state_unavailable` |
| `POST /api/cast` `{"tv", "url"}` or `{"tv", "choiceId"}` | session+CSRF | `202 {"cast": snapshot}`; `400 invalid_url` / `unknown_tv`; `409 cast_in_progress`. With `"remember": true`, which only the page's stream link form and its lists send, an accepted `url` is also put in the recent links |
| `GET /api/links` | session | `200 {"saved": [{"id","name","url"}], "recent": [{"id","url"}]}`; both empty without a state directory |
| `POST /api/links` `{"name", "url"}` | session+CSRF | `200` with both lists; `400 invalid_name` / `invalid_url`; `409 link_exists` / `link_limit`; `503 state_unavailable` |
| `PUT /api/links/{id}` `{"name"}` | session+CSRF | `200` with both lists; renames a saved link; `400 invalid_name`; `404 link_not_found`; `503 state_unavailable` |
| `DELETE /api/links/{id}` | session+CSRF | `200` with both lists; `404 link_not_found`; `503 state_unavailable` |
| `DELETE /api/links/recent` | session+CSRF | `200` with both lists; removes every recent link; `503 state_unavailable` |
| `POST /api/stop` `{"streamId": string or null}` | session+CSRF | see below |
| `POST /api/device` `{"url"}` or `{"choiceId"}`, with `"replace"` and `"remember"` optional | session+CSRF | `202 {"device": ...}` as in the status; plays it in a browser. The checks of `url`, `choiceId` and `remember` are those of `/api/cast`. If that item plays already, its stream is returned. `409 device_busy` when another one plays, unless `replace` is its stream id; `400 bad_request` for a malformed id; `503 device_unavailable` with a relay older than this; `502` with the relay's code |
| `POST /api/device/stop` `{"streamId"}` | session+CSRF | `200 {"device": ...}`; `409 stream_changed`; `400 bad_request` |
| `GET /api/device/{streamId}/live.m3u8` and `/{n}.ts` | session | the relay's playlist or segment, copied as it arrives; the content type is set here. `404 stream_not_found` when that stream has ended or that segment is no longer kept. If the relay breaks off, one file takes more than 60 s (a viewer that stops reading) or the server shuts down, the connection is cut, so a part is never taken for the whole |
| `POST /api/cast/move` `{"tv"}` | session+CSRF | `202 {"cast": snapshot}`; the move runs in the background (see Move under `cast.py`). `400 unknown_tv`; `409 same_tv`; `409 not_playing`. The relay is checked first, so a cast whose stream has changed reads as not playing |
| `GET /api/plugins` | session | `200 {"canInstall", "plugins": [{"name","title","description","source","repo","commit","installedAt","private","loaded","error"}], "github": {"available","signedIn","login","chooseReposUrl"}}`. `source` is `built-in` or `installed`; `repo`, `commit` and `installedAt` are null for built-in plugins. `canInstall` is false without `BEAMOS_PLUGIN_STORE`. The relay's list is read here; when it does not answer, the `error` text says so |
| `POST /api/plugins/check` `{"repo"}` | session+CSRF | `200 {"checkId","name","title","description","repo","commit","replaces"}`; `replaces` is null or `{"commit"}`. `400 bad_link`; `404 repo_not_found` (the answer says to sign in or choose the repository when it is private); `422` with `no_manifest`, `bad_manifest`, `bad_archive`, `not_a_plugin`, `too_large` or `empty_repo`; `409 name_taken`; `409 github_signed_out` (GitHub no longer accepts the saved sign-in); `409 plugins_busy`; `502`, `503` or `504` with the GitHub codes `github_unauthorized`, `github_unreachable`, `github_error`, `github_rate_limited` or `github_timeout`; `503 store_unavailable` or `plugins_unavailable` |
| `POST /api/plugins/{name}/check` `{}` | session+CSRF | the same `200` body, or `200 {"upToDate": true}` when the commit is the installed one. `404 unknown_plugin`; `409 no_link` (the plugin's record has no link); `409 name_changed` (the commit calls itself another name); the check codes above |
| `POST /api/plugins/install` `{"checkId"}` | session+CSRF | `200` the GET body. `400 bad_request` when `checkId` is not a string; `410 check_expired` (also for an unknown one); `409 casting`; `409 plugins_busy`; `422 plugin_failed` (the web half or the relay half would not start; an update keeps the old version); `502` with the relay's code when the streaming service doesn't answer; `503 store_unavailable` |
| `DELETE /api/plugins/{name}` | session+CSRF | `200` the GET body. `404 unknown_plugin`; `409 casting`; `409 plugins_busy`; `502` with the relay's code; `503 store_unavailable` |
| `POST /api/plugins/github` `{}` | session+CSRF | `200 {"userCode","verificationUri","expiresIn"}`, the device-flow code to enter on GitHub. `409 github_not_set_up`; `502 github_unreachable` or `github_error` |
| `GET /api/plugins/github` | session | `200 {"state", "error"}`; `state` is one of `none`, `pending`, `signed_in`, `denied`, `expired` or `failed` |
| `DELETE /api/plugins/github` | session+CSRF | `204`: the sign-in is deleted and the installed plugins are kept. `503 state_unavailable` when the sign-in can't be deleted, which keeps the sign-in |

Plugin tab errors are `{"error": {"code", "message"}}`, the same form as every route. Install needs `BEAMOS_PLUGIN_STORE` (`503 plugins_unavailable` otherwise).

Plugin routes are under `/api/`. The session is always checked, and `Origin` and CSRF for every method except `GET`, before the handler runs. Core does this; a plugin cannot skip it.

`GET /api/status` asks the relay for `current()` (cached for 1 s). On error: `reachable: false`,
`state: null`, `streamId: null`, `error` is the relay message. When the job is `playing` and the
relay is reachable with a different or no `streamId`, the job becomes `ended`. The relay `error`
string is the fixed text for a known relay error code (table below) or null; raw service text is
never sent. `playlistUrl` and `player` are never sent.
The relay's stream for a browser is read in the same way, at the same time.

| Relay error code | Text shown |
|---|---|
| `startup_timeout` | It didn't start in time. |
| `stream_stale` | It stopped sending video. |
| `source_error` | The source page returned an error. |
| `source_unavailable` | The source page couldn't be loaded. |
| `no_stream_found` | No video stream was found on that page. |
| `encrypted_media` | It is encrypted or DRM-protected, which isn't supported. |
| `unsupported_media` | Its video format isn't supported. |
| `not_live` | It isn't a live stream. |
| `blocked_address` | That link points to an address that isn't allowed. |
| `browser_unavailable` | The Beamos service's browser couldn't start. |
| `browser_missing` | The browser that this page needs could not be downloaded. |

A pause, a stop, or a move (which hands the old TV back) reaches the TV in the background (see `cast.py`),
so the reply does not wait for the TV.

`POST /api/stop`: with `streamId` null, cancel an active job that has no stream yet → `200
{"cast", "relay"}`; an active job that already has a stream → `409 stream_changed`; nothing to
cancel → `409 nothing_to_stop`. With a `streamId`: while a job is active, only that job's own
stream may be named (anything else → `409 stream_changed`, relay untouched), and the job is
cancelled; then `relay.stop(streamId)`; `409 stream_changed` (`The stream
changed. Check the status and try again.`) on mismatch; `502 relay_unreachable` on error.

Input validation for `/api/cast`: `url` a string of at most 2048 characters, scheme `http` or
`https`, a host, no username or password (`invalid_url`, `Enter a full http or https link.`); `tv` a
configured id (`unknown_tv`, `Choose a TV from the list.`). Provider checks belong to the service.

Logging: one line per event with codes and TV ids only, for example `cast tv=living-room
phase=failed code=tv_busy`. Each cast that starts playing or fails also logs `cast tv=<id> start_times
result=<playing|code>` with the seconds from the request to each step it reached: `accepted` (the relay's 202), `tv_checked` and
`tv_woken` (only for a TV that was asleep), `tv_ready`, `launching`, `screen` (the TV accepted an early launch), `stream_ready` and `total`.
After a cast without an early launch, the first reading that says the TV plays
logs `cast tv=<id> picture elapsed=<s> within=5`: the TV is read every 5 seconds, so the picture came up to 5 seconds earlier.
After an early launch the TV plays the screen first, so no such line is logged.
AirPlay logs the parts of its launch: `tv=<id> airplay=playing locate=<s> connect=<s> accept=<s>`. Never URLs, playlist URLs, tokens, passwords, credentials or cookies.
Settings events log a fixed name and, for TVs, the TV id only (`pairing started`, `pairing finished
tv=<id>`, `tv paired tv=<id>`, `tv paired tv=<id> protocol=adb` for a Fire TV, `tv removed tv=<id>`, `password changed`).

### Settings routes

Saving needs a state directory (see Configuration). `POST /api/password`, `POST /api/pairing`,
`POST /api/tvs`, `DELETE /api/tvs/{id}`, `PUT /api/settings/clients`, `PUT /api/settings/buffer`, `POST /api/discovery`, `PUT /api/settings/networks` and every change under `/api/links` run the session, Origin and CSRF
checks first, then answer `503 state_unavailable` when `canSave` is false. The TV list is
replaceable at runtime: after a save, `/api/session`, `/api/tvs`, `/api/cast`, `/api/cast/move`,
`/api/v1/tvs` and `/api/v1/casts` see the new list at once, with no restart. A running cast keeps the
TV it started on. Deleting a TV is refused with `409 tv_in_use` when it is the target of a move, or it
is the TV of an active, playing or paused cast. The last TV cannot be deleted (`409 last_tv`) unless `BEAMOS_ALLOW_NO_TVS=1`, and
the list holds at most 8 TVs (`409 tv_limit` when adding a ninth).

Error messages for the settings routes (exact copy; where one code has two messages, the route is named):

| code | route | message |
|---|---|---|
| `rate_limited` | login, password | Too many attempts. Try again later. |
| `bad_password` | login, password | Wrong password. |
| `weak_password` | password | Use 12 to 1024 characters. |
| `bad_request` | password | Send the current and new passwords. |
| `bad_request` | any JSON route | Send a JSON body. |
| `invalid_name` | links | Use a name of 1 to 80 characters. |
| `invalid_url` | links | Enter a full http or https link. |
| `link_exists` | links | That link is already saved. |
| `link_limit` | links | You can save up to 100 links. Remove one first. |
| `link_not_found` | links | That link is no longer in the list. |
| `state_unavailable` | password, pairing, pin, add TV, TV delete, allowed devices, links | Settings can't be saved on this server. |
| `invalid_tv` | pairing, pin, add TV | Check the TV name and address. |
| `tv_limit` | pairing, add TV | You can save up to 8 TVs. Remove one first. |
| `pairing_in_progress` | pairing | Another pairing is in progress. Finish or cancel it first. |
| `tv_unreachable` | pairing, add TV | Can't reach a TV at that address. Check that it is on. |
| `tv_unreachable` | pairing (Fire TV) | No Fire TV answered at that address. Check that it is on and that ADB Debugging is turned on. |
| `tv_unreachable` | pairing (Roku) | No Roku answered at that address. Check that it is on. |
| `pairing_key_unavailable` | pairing (Fire TV) | Beamos couldn't read or save its pairing key. The problem is on the Beamos server, not the TV. Check its state directory, then try again. |
| `pairing_not_approved` | approval | Nobody chose Allow on the TV in time. Start again. If the TV showed no question, first turn ADB Debugging off and on again in Settings › My Fire TV › Developer Options. |
| `pairing_refused` | approval | The TV refused the connection. Start again and choose Allow. |
| `pairing_not_remembered` | approval | The TV allowed Beamos only once. Start again and tick Always allow from this computer. |
| `pairing_not_found` | approval | This pairing has expired. Start again. |
| `no_networks` | discovery | Enter the address of any device on your home network first, for example 192.168.1.20. |
| `invalid_networks` | networks | Use up to 4 home networks. Enter an address such as 192.168.1.20 or a range such as 192.168.1.0/24. |
| `invalid_buffer` | video buffer | That size isn't available on this server. Choose another one. |
| `invalid_clients` | allowed devices | Use up to 32 home-network addresses or ranges, such as 192.168.1.20 or 192.168.1.0/24, each once. |
| `bad_pin` | pin | Enter the 4 digits shown on the TV. |
| `wrong_code` | pin | That code isn't right. Check the TV and try again. |
| `code_expired` | pin | That code is no longer valid. Enter the one the TV shows now. |
| `too_many_tries` | pin | Too many tries. Wait a minute, then try again. |
| `pairing_failed` | pin | The TV didn't accept the pairing. Start again. |
| `pairing_not_found` | pin | This pairing has expired. Start again. |
| `unknown_tv` | delete | That TV isn't in the list. |
| `unknown_tv` | move | Choose a TV from the list. |
| `tv_in_use` | delete | That TV is in use. Stop the cast first. |
| `last_tv` | delete | Keep at least one TV. |
| `same_tv` | move | It is already playing on that TV. |
| `not_playing` | move | Nothing is playing to move. |

(`relay_unreachable`, `relay_auth`, `relay_bad_response`).

### Allowed devices list

An optional list of the addresses allowed to fetch video from the relay. It is the second layer of
access control: the first is the relay's firewall (`BEAMOS_ALLOWED_CLIENTS` in the relay's env file,
which this web server cannot change). The setting is saved in `clients.json` in the state directory:
`{"restrict": bool, "clients": [...]}`, mode 0600, written atomically like `tvs.json`. With no file,
`restrict` is `false`.

- `restrict: false` (the default) sends `null` to the relay: the list is off and the behaviour is as
  without the setting.
- `restrict: true` sends `clients` plus the address of every saved TV, of every kind. Saved TVs are
  always allowed and are added automatically, so they are not listed in `clients`. Adding, pairing or
  deleting a TV while `restrict` is true updates the relay's list at once.
- `clients` entries are IPv4 addresses or CIDR ranges, at most 32, each once. A CIDR must have its host
  bits clear. Loopback, link-local and multicast ranges are refused, and so is any range that overlaps
  them. Invalid input gets `400 invalid_clients` with the message in the table below. An object without
  exactly the keys `restrict` and `clients`, a `restrict` that is not a boolean, or a `clients` that is not
  a list also gets `400 invalid_clients`. A body that is not a JSON object gets the generic `400 bad_request`
  (`Send a JSON body.`).
- `GET` and `PUT` answer `applied`: whether the relay holds the desired list. For `GET` it is compared
  with the relay's current list. For `PUT` it is whether the push succeeded. `applied: false` is still a
  `200`. A failed push can leave the relay with its previous list, until the next successful push. Pushes are
  serialised, one at a time, so an older list cannot overwrite a newer one.
- The relay forgets its list when it restarts, so the web server re-applies the list before every hand-off
  of a playlist to a TV (cast, resume and move). This is how a restart is handled. With `restrict` on, a
  cast or move fails with `clients_not_applied` if the push fails. With `restrict` off, a failed push
  does not block the cast.

Relay side (`service.cjs`; the web server's client is `RelayClient.get_clients` and `put_clients`): `GET /clients` and `PUT /clients` use the bearer
token on the same server as `/streams`. `PUT` accepts `{"clients": null | [...]}` and answers 200 with the
same body, or `400 {"error":"invalid_request"}`. The list is held in memory only and is `null` after a
relay start. For an HLS playlist or segment request whose remote address matches no entry, the relay
answers `403 {"error":"forbidden"}` and does not log the path token. The authenticated API routes are never
restricted by the list, so Home Assistant and other API clients are not locked out.

The project API (`/api/v1`) reads the live TV list: `GET /api/v1/tvs` shows changes at once, and each TV has `kind`. A
project cast to a Chromecast uses the same routes and error codes, including `clients_not_applied`.

### Video buffer

The memory for the video the relay keeps (see `docs/relay.md`, Playlist). `GET /api/settings/buffer` (session) and
`PUT /api/settings/buffer` `{"megabytes": null | int}` (session+CSRF) answer `200 {"megabytes", "applied", "supported", "relay"}`:

- `megabytes` is the saved size, `null` for Automatic. `relay` is the relay's `GET /buffer` body, or `null` if it gave none.
  `applied`: the relay holds the saved size. `supported` is `false` only when the relay answers 404, so it is older than the setting.
- `PUT` first asks the relay for its limits. A size outside them, or a body that is not exactly `megabytes` with `null` or a
  positive whole number, gets `400 invalid_buffer`, and nothing is saved or sent. A failed save gets `503 state_unavailable`, and
  nothing is sent. With no answer from the relay the size is saved and `applied` is `false`.
- The relay forgets the size when it restarts, so it is sent again before every hand-off, after the allowed devices list. A
  failure there is logged (`buffer apply failed code=… status=…`) and never stops the cast. It is also sent before the stream for a
  browser starts, which uses the smaller of 128 MB and this size, on top of the TV's. Pushes go one at a time.

## Screen

The browser screens (Watch at `#/`, with a tab per plugin source at `#/watch/<id>`, Settings at `#/settings`, sign in), their states, copy,
tokens and the reasons behind each choice are specified in [`DESIGN.md`](DESIGN.md). The
static files under `beamos_web/static/` follow it, and the CSP above still applies: no inline
script or style attributes, no external hosts.

## Tests

Offline, no real devices: a synthetic relay (aiohttp app implementing the contract, with scripted
delays, failures, replacement and an offline mode) and a fake `TvController` (scripted states,
records launches). Scenarios: success; service offline; busy relay (409); TV busy; TV unknown;
TV unreachable (own stream stopped, scoped, in each of these); a refused cast never touches a sleeping TV;
TV asleep then woken, with the stream ready before or after it; stream failed, replaced or stopped while the TV
is checked or woken (the wake is cancelled); stop, cancel and shutdown at each of these steps; TV becomes busy before launch (own stream stopped, scoped);
an early launch (once, never on a busy TV, off for a kind, and its screen closed after every failure and a cancel but not after a shutdown);
ready timeout (own stream stopped, scoped); stream replaced during wait (relay not touched);
stream failed; cast while a cast is active (409); stop during wait (scoped stop); stop with stale
`streamId` (409, nothing stopped); browser gone (job finishes with no client polling); auth (no
session 401, bad password, rate limit, CSRF and Origin rejection, logout); no secret or URL in
logs or responses (`playlistUrl` never in `/api/status`).

Stream links (`tests/test_links.py`, and `saved and recent links` in `tests/page.test.cjs`): order, repeats and limits, damaged file,
failed write, no state directory, the checks on every route, a refused cast not remembered, no address in the log, markup shown as
text, and nothing left on the page after sign-out.

The player (`this device` in `tests/page.test.cjs`, with the real hls.js and the relay's test segments): the entry in `Cast to` with a new and an
older relay and without a TV, playing beside a TV, what a plugin sees, keys, stop, failed and stopped streams, taking over from another
device, sign-out also during a start, an unsupported browser, small screens, and that `static/hls.light.min.js` is the file in `node_modules`.

The stream for a browser (`tests/test_device.py`): the checks on each route, playing next to a TV cast, joining, replacing and two
starts at once, the pass-through (unchanged, as it arrives, cut off when the relay breaks), an older and an unreachable relay, and
plugin changes refused meanwhile.

Settings: state directory (seeding, files win, invalid file named without its contents,
atomic 0600 save, failed save changes nothing, unset means `canSave` false and 503); password change
(refusals, shared limiter, other sessions signed out); pairing (one at a time, bad PIN keeps it open,
refused PIN closes it, expiry by timer and by clock, cancel, close on shutdown, unreachable TV,
`companion_port` kept on re-pair); TV list (new TV visible at once on every route, delete refused when in
use, last TV kept); move (success hands the old TV home, a busy target keeps the cast on the old TV with
`moveError`, sleeping target woken once, relay and stream-changed cases); static routes (extensions, traversal);
no password, PIN or credential in responses or logs.

Plugins (`tests/test_plugins.py`): the `BEAMOS_PLUGINS_DIR` setting, missing and plain entries, bad names, each startup error (one line naming the plugin), symlinks that leave the directory, `add_css`/`add_js` and route checks, route clashes with core and between plugins, the page tags and the plugin files served, the session, Origin and CSRF checks on a plugin route, and `api.read_json` and `api.relay_failed`. `tests/page.test.cjs` is a Node browser test (`node --test web/tests/page.test.cjs`, from the repository root, with Chromium) for the browser contract in PLUGINS.md: no source, one source, `readyHint` values, two or more sources, tab addresses and the stored tab, switching tabs, bad registrations, and a source registered by a slow plugin.

Fire TV: `tests/test_firetv.py` covers every reading, rule and log line of `firetv.py` against a fake
device behind the connection seam (`tests/fake_adb.py`), with injected clock and short timings. `fake_adb.py` also runs a small
ADB server on 127.0.0.1 that speaks real ADB packets, so the default connection is tested against the library: a known key, an
unknown key that must never receive the public key, approval, refusal, the approval timeout, shell output, and an event loop that
keeps running when the TV closes the socket. Key file mode and reuse, and the address pattern's rejections, are tested there too.
Settings and API tests cover the approval route and its codes, the Fire TV entries, `needsPairing`, and that no reply carries the
`player` field, a credential or a key. `tests/test_static_devices.py` checks that every element id that `settings.js` looks up
exists in `index.html`, and that every kind in `devices.KINDS` has its icon symbol. The TV page is tested in Node, in the relay:
`relay-tvplayer.test.cjs` (the routes' helpers, `parseReport`, the HTML and CSP) and `relay-tvpage.test.cjs` (the browser script
in a real Chromium, against the real service on 127.0.0.1).

Finding TVs: `tests/test_config.py` and `tests/test_state.py` cover the network rules, the id file (damaged entries, the write
order of `move_tvs`, a failed write that keeps memory). `tests/test_discovery.py` runs the probes against loopback through `tests/fake_devices.py`
(`FakeHome`: dialled addresses map to fake devices), so no real address is dialled. `tests/test_finder.py` covers the search, the moves,
`locate`, `confirm`, `learn` and `close`, with a fake clock. `tests/test_cast_find.py` covers the cast's find step with a fake finder.
`tests/test_discovery_api.py` covers the two routes, the session, Origin and CSRF rules, that no device id reaches any response, and the
casts to a moved TV from the browser and from the project API.
Roku: `tests/test_roku.py` covers `roku.py` and the Roku path of `AirPlayController` against `tests/fake_roku.py`, an ECP server on loopback plus an AirPlay receiver that runs the real pyatv player class. `tests/test_roku_cast.py` covers whole casts to a Roku.
TV kinds: `tests/test_devices.py` covers the registry and `RoutingController`, `tests/test_appletv.py` the Apple TV kind and the AirPlay player it shares, and `tests/test_diagnose.py` the diagnostic. How to add a kind is in DEVICES.md.

## Project API (`/api/v1`)

A JSON API for other projects (scripts, services) in the same controller process, reached through
the same HTTPS terminator. It reuses `CastManager`: one cast at a time across the page, the API and
every project, the same job steps, errors and scoped cleanup. The page shows the `paused` phase.

### Keys (`apikeys.py`)

- File `BEAMOS_API_KEYS_FILE`, default `/run/secrets/beamos-api-keys` (a Podman file secret).
  JSON object mapping project id (`^[a-z0-9-]{1,32}$`) to the lowercase hex SHA-256 of that
  project's key (64 characters). 0 to 32 entries; digests unique.
- File absent: the API is disabled and every `/api/v1` request gets `401`. File present but
  unreadable or invalid: startup fails (message names the field, never a value).
- Keys are `secrets.token_urlsafe(32)` (43 characters, 256 bits). A presented key must match
  `^[A-Za-z0-9_-]{43,128}$`, must not equal `BEAMOS_TOKEN`, and its SHA-256 is compared with every
  digest using `hmac.compare_digest` (no early exit). Only hashes are held in memory.
- Each project's key is revoked or rotated independently by editing its entry; the server reads the
  file at startup, so a change takes effect when the secret is rotated and the controller restarted.
- `Config.api_keys: Mapping[str, str] | None = None` (project id → digest; `None` = API disabled),
  last field, `repr=False`. `apikeys.parse_keys(text) -> dict[str, str]` (raises `ConfigError`),
  `apikeys.load_keys(path) -> dict[str, str] | None`, `apikeys.project_for(keys, token, relay_token)
  -> str | None`, `apikeys.digest(token) -> str`.
- CLI, never printing a key or digest:
  `python -m beamos_web api-key new --project <id> --keys-file <path> --token-file <path>` writes a
  new key to `--token-file` (created with `O_EXCL`, mode 0600; refuses an existing file) and sets that
  project's digest in `--keys-file` (validated with `parse_keys`, private temp file then atomic
  rename; other projects kept). Used again for an existing project it rotates that project's key.
  If the keys file cannot be written, the new token file is removed.
  `python -m beamos_web api-key revoke --project <id> --keys-file <path>` removes the entry.

### Authentication

`Authorization: Bearer <key>` only. Cookies, `X-CSRF-Token` and `Origin` are ignored on `/api/v1`, and
the page's routes never accept a bearer key. No CORS headers are sent. Failure: `401 unauthorized`
`Send a valid API key.` with `WWW-Authenticate: Bearer`. Logs name the project id, never the key.

### Ownership

Every cast gets `castId = secrets.token_urlsafe(18)` when it is created, before any stream exists,
independent of `streamId`. A project sees and controls only a cast it created (`owner` = project id);
any other `castId` (another project's, a page cast, a superseded or unknown one) is `404
cast_not_found` (`No cast with that id for this key.`), so existence is never revealed. Only the
current cast is kept: when any new cast starts, older `castId`s become `404`. A `playing`
project cast is never superseded: a new cast from the page or any project gets `409
cast_in_progress` until it is paused, stopped or has ended, so its owner keeps control of its stream.

### Routes

The cast view: `{"castId", "tvId", "phase", "error": null|{"code","message"}, "startedAt",
"pausedAt": ISO-8601|null, "waitedSeconds": int|null}`. No `streamId`, playlist or source URL.
`pausedAt` is set only while the cast is `paused` or resuming. `error.message` is the fixed text for
the code, without the relay error text that the page adds for `stream_failed`.

| Route | Result |
|---|---|
| `GET /api/v1/tvs` | `200 {"tvs": [{"id","name","kind"}]}`, `kind` is `appletv`, `chromecast`, `firetv` or `roku` |
| `POST /api/v1/casts` `{"tvId","url"}` | `202 {"cast"}` immediately, the job runs in the background; `400 bad_request` / `invalid_url` / `unknown_tv` (same rules as the page); `409 cast_in_progress` |
| `GET /api/v1/casts/{castId}` | `200 {"cast"}`; a `playing` cast is checked against a fresh relay reading and becomes `ended` when the relay reports another or no stream |
| `DELETE /api/v1/casts/{castId}` | `200 {"cast"}`, idempotent; see stop below; `502 <relay code>` when the relay cannot be reached (state unchanged) |
| `POST /api/v1/casts/{castId}/pause` | `200 {"cast"}` with `paused`; `409 not_playing` / `stream_changed` / `cast_expired`; `502 <relay code>` |
| `POST /api/v1/casts/{castId}/resume` | `202 {"cast"}`, the job runs in the background; `409 not_paused` / `cast_in_progress` / `cast_expired` |

`castId` must match `^[A-Za-z0-9_-]{1,64}$`, else `404`.

`reconnecting` (a cast whose playback is being healed, on either TV kind) is reported as `launching`.

The project API has no search routes. A cast started here still searches for a TV that does not answer or has a new address, exactly as a page cast does (see `_find_tv` under `cast.py`).

### Pause and resume (scoped relay pause, live-edge restart)

Companion's media commands act on whichever app owns the TV's now-playing session, so no Companion play, pause or toggle is ever sent. On a Chromecast, a pause instead
closes the player and a resume starts it again; on a Fire TV it sends Home, which closes the page (see `cast.py` and `firetv.py`). For an Apple TV:

- **Pause** (owned cast in `playing` only): conditional `DELETE /streams/current?streamId=<own>`.
  On success the cast becomes `paused`, `streamId` is cleared and the source URL is kept in memory
  only, and the AirPlay session is ended so the TV leaves the player within seconds. `409 stream_changed` from
  the relay: the cast becomes `ended`, nothing else is touched. Other relay errors: `502`, still `playing`.
- **Resume** (owned cast in `paused` only): a new job under the same `castId`: relay precheck, TV
  check, a fresh `POST /streams` with the kept URL (a fresh extraction, a new `streamId`, starting
  at the current live edge; missed content is skipped, nothing is replayed), wait for ready, then
  `launch_if_idle`. No wake: an asleep TV fails `tv_asleep`. Only a kind with `resume_wakes` is woken, because the pause
  closed its app. Any failure (busy, unknown, asleep,
  relay busy, stream failure, timeout) stops the job's own new stream (scoped) and returns the cast
  to `paused` with `error` set, so the client may retry. Starting playback again can take as long
  as a first cast.
- **Expiry**: a cast's source URL is kept at most `cast_lifetime` (3 h) after the cast was first
  created. After that a `paused` cast becomes `ended` and `pause`/`resume` answer `409
  cast_expired`. The source is also cleared on stop, `ended`, a final failure and supersession.
  The bound also holds while a resume is starting: its timer keeps running and clears the source,
  and the resume job checks the lifetime before requesting the new stream, on every readiness poll
  and immediately before launching. Past it, the job stops its own new stream (scoped), launches
  nothing and the cast becomes `ended` with error `cast_expired`. A launch already sent to the TV is
  never undone: playback that has started is left alone.
- **Stop** (`DELETE`): `paused` → `cancelled` (nothing to stop); active job → cancelled as on the page (a `reconnecting` cast also ends its
  session on the TV), then its own stream stopped (scoped); `playing` → scoped stop, then `cancelled` (`409
  stream_changed` from the relay means it already ended: `ended`); finished → unchanged.

`cast.py` interface for the project API. The page's `start`, `snapshot`, `cancel` and `close` keep their form;
`snapshot()` keeps its keys; `PHASES` includes `paused`, which is not in `ACTIVE`):

```python
class CastNotFound(Exception): ...            # unknown castId or other owner
class CastConflict(Exception): code: str      # not_playing, not_paused, cast_expired, cast_in_progress, stream_changed
CastManager(..., cast_lifetime: float = 10800.0)
def start(self, tv_id, url, owner: str | None = None) -> dict   # owner None = page cast; CastBusy also while a pause/stop is in progress
@property
def cast_id(self) -> str | None                             # current cast's castId
def view(self, cast_id: str, owner: str) -> dict                 # API view; CastNotFound
async def pause(self, cast_id: str, owner: str) -> dict          # RelayError for relay failures other than stream_changed
def resume(self, cast_id: str, owner: str) -> dict
async def stop_cast(self, cast_id: str, owner: str) -> dict      # RelayError when a playing cast's stop fails
def mark_ended(self) -> None                                     # also clears the kept source
```

`pause` and `stop_cast` run under one `asyncio.Lock`; `start` and `resume` refuse while it is held.
Error `tv_asleep`: `<TV> is asleep, so nothing was sent to it. Wake it and try again.`
Error `tv_wake_refused` (see the error table under `cast.py`), listed in `CastErrorCode` in `openapi.yaml`; it applies to casts from the page and to moves as well.

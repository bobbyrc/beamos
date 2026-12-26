# Beamos web controller

## What it is

A private, single-user web page for starting a Beamos stream and opening it on a TV from its allowlist: an Apple TV (played over AirPlay), a Chromecast (with the Default Media Receiver, Google's built-in player), a Fire TV (the stream plays in the TV's own Silk browser, which the controller opens over ADB, the Android Debug Bridge that a Fire TV offers on the network when ADB Debugging is on) or a Roku (played over AirPlay, as an Apple TV is, and checked over ECP, the External Control Protocol that a Roku serves on TCP port 8060). Paste a page or media link, or choose from a source that an installed plugin adds (see [PLUGINS.md](PLUGINS.md)). The server asks the Beamos service to start the stream, gets the TV ready meanwhile, and plays the stream on the TV. It runs in its own rootless Podman container, separate from the relay, and it does not need Home Assistant. The steps are:

1. It asks the Beamos service to start the stream. The service returns a `streamId`, a public identifier for that stream, or refuses, for example because another stream is running. A TV is never woken for a cast that was refused.
2. While the stream starts, it checks the TV's state through Companion, the Apple TV remote-control protocol that the `pyatv` library speaks. If the TV is asleep, it wakes it. A Fire TV is checked over ADB instead (see [Adding a Fire TV](#adding-a-fire-tv)): the controller reads its power, the app in front and any playing media, and wakes it with a key press. A Roku is checked over ECP instead (see [Adding a Roku](#adding-a-roku)).
3. If the TV is busy or cannot be reached, it stops the stream it just started, and only that one.
4. If the TV is free and the stream is not ready yet, it opens the player on the TV at once, and the TV shows a "Starting stream" screen. If the start then fails or is stopped, it closes that player. If the viewer closes the player, the cast ends.
5. It waits on the server for the stream, for up to 90 seconds, so the browser can be closed. The video replaces the screen by itself. Some pages need a second browser, which the desktop app downloads the first time. That wait is up to 10 minutes long and does not count. The TV shows nothing meanwhile, and the video then starts only if the TV is not playing something else. A Fire TV with the Beamos app has usually closed the app by then; the page then asks you to cast again.
6. If the player is not open yet, it checks the TV again, then hands it the stream. On an Apple TV it plays the playlist over AirPlay, the TV's video protocol, and keeps that AirPlay session open for as long as the stream plays. A Roku gets the same AirPlay session. On a Chromecast it plays the plain playlist with the Default Media Receiver. On a Fire TV it opens a player page that the relay serves, in Silk, and the page plays the playlist with hls.js, a JavaScript library that plays HLS video in a browser. There is no screen mirroring on any kind.

**Source outages.** When the source stops sending video, the TV plays what it has and then shows a "Reconnecting…" screen until the video is back. The streaming service puts it in the video itself, so it looks the same on every TV, and the cast stays "Playing" (see [Screens](../docs/relay.md#screens)). A short outage that the TV's own buffer covers shows nothing. An outage that is too long ends the cast.

**Playback health.** While a cast plays, Beamos reads its TV every 5 seconds. It calls the cast stalled when the TV reports buffering, or reports playing without the position moving, for 20 seconds while nobody has paused it. A viewer's pause is never a stall. A stall, or a lost connection, is healed by one policy that is the same for an Apple TV and a Chromecast: before each step it checks that the relay still has this cast's stream ready; then it waits briefly, sends play again on the open session, and finally ends and launches playback again. It gives up after 2 minutes of continuously failing to get the picture back. Once the picture is confirmed back (the position advancing again, or 15 s of healthy readings on a TV that reports no position), the next blip starts a fresh 2 minutes. To stop an endless flap, an 11th heal within 10 minutes gives up. A stream that the relay no longer has ends the cast ("Stream ended"), never as a lost connection. While it heals, the page says "Reconnecting to <TV>…". If the viewer stopped the cast on the TV, or another app or media took over, the cast ends and nothing is replayed. An Apple TV or a Roku drops its playback when Beamos's connection goes, so a lost AirPlay session is reconnected. When an Apple TV's AirPlay session ends, Beamos tells a viewer's exit from a lost connection like this: the connection closed cleanly and the TV still answers one `GET /info` within 3 s means the viewer left; anything else is a lost connection. A Chromecast keeps playing without Beamos, so a lost connection alone is not a reason to replay: Beamos reads its status again and replays only if the status shows a stall or an error. A Fire TV's player page reports every 2 seconds, and the same 5-second poll and 20-second stall rule apply to it (see [Fire TV playback](#fire-tv-playback)).

**Restart.** A cast that was playing when the web process restarted is picked up again for every TV kind. A Chromecast or Fire TV that is still playing this cast's stream is re-attached without a replay (a Fire TV while its page keeps reporting). An Apple TV and a Roku are reconnected.

A Chromecast is found at its saved IPv4 address, and searched for only when that address stops answering or another device has it (see [Finding TVs](#finding-tvs)). A Chromecast has no separate wake step: playing media wakes it, so the check in step 2 goes straight to starting the stream. A Fire TV is found the same way, and its wake step sends the wake key over ADB. A Roku is found the same way. Its wake step tries PowerOn over ECP first, then starts the video over AirPlay to wake the TV (see [Adding a Roku](#adding-a-roku)).

## Safety rules

- It never interrupts playback. If the TV is busy, or its state is unknown or ambiguous, nothing is sent to it.
- On a Fire TV, a key press or the Home press is sent only as one command that checks first that Silk is on screen, so nothing can land in another app.
- On a Roku, only two key presses are sent: PowerOn (to wake it, tried first) and Home. Home is sent only when our cast put the AirPlay screen up and the viewer has not left it, the TV is on, and that screen is in front. Limited mode refuses both, which is not a failure. A replay is sent only to a TV that is on.
- It wakes a TV only when the TV is reported asleep and you asked to cast to it.
- Stop only stops the stream shown on the page, identified by its `streamId`. Nothing stops another session automatically.
- While a cast is in progress, Stop only stops that cast, never another session's stream.
- The idle rule (which Companion media-control flags mean "nothing is playing") is provisional. On a real Apple TV, an idle TV pushed flags 0x100, a TV playing a video app pushed 0x7cf, and that was classified busy. A full cast through `launch_if_idle` opened a live stream. Paused media and wake behaviour are still untested on hardware. The `diagnose` command exists to test them (see below).

## Security model

- One password. Only a scrypt hash of it is stored: in the `beamos-web-password-hash` secret, or in the state directory once that exists (see Settings).
- Sessions are kept in memory for 12 hours and are lost when the container restarts.
- The session cookie is `__Host-beamos`, marked Secure, HttpOnly and SameSite=Strict. A desktop app that opens its own window signs in with a one-time link instead of a password (see `SPEC.md`); a server cannot turn that on.
- Every POST must carry the right `Origin` header and a CSRF token header. CSRF is a cross-site request forgery: a page on another site trying to make your browser send a request.
- Login attempts are rate limited. The page sends a Content-Security-Policy header.
- The browser never receives the playlist URL, the service token or the TV credentials.
- Logs carry only codes and TV ids, never URLs, tokens, passwords or cookies.
- Stream links cast or saved on the `Stream link` tab are kept as plain text in `links.json` in the state directory, mode 0600. A link can hold a token, so treat that file and its backups as secret. Links go only to a signed-in browser, never to the log, and everyone who signs in sees the same ones (see [Saved and recent links](#saved-and-recent-links)).
- Plugins are the operator's own code. They run with the controller's rights, are not sandboxed, and can read every secret it holds. See [PLUGINS.md](PLUGINS.md). A plugin installed from the Plugins tab is the same kind of code, so the tab shows the exact commit and asks you to confirm first (see [Plugins tab](#plugins-tab)). Anyone who is signed in can install code on the server: the password is not asked for again, so do not leave a signed-in browser open to others.
- The GitHub sign-in for private plugins keeps its tokens only in `github.json` in the state directory, mode 0600. They never go to the plugin store, the browser or the log (see [Private plugins](#private-plugins-signing-in-to-github)).

Video is protected by two layers on the relay. The first is the relay's firewall: `BEAMOS_ALLOWED_CLIENTS` in the relay's env file, or, when it is unset, any private IPv4 address (see `deploy/README.md`). The second is the allowed devices list in Settings (see [Allowed devices](#allowed-devices)): when it is on, the relay answers video requests only from the saved TVs and the addresses you list. This layer is set on the relay process itself, and the web server pushes it there.

When the allowed devices list is off, what protects video is the random 64-hex link that the relay makes for each stream, and the home network. The link is in the playlist URL, which the TV receives and the browser never does. Anyone on the home network who can reach the relay and has the link can fetch the video. If the relay's firewall is in allowlist mode, a Chromecast, Apple TV or Roku that is not in `BEAMOS_ALLOWED_CLIENTS` cannot fetch the video, so its address must be listed there too.

**Fire TV and ADB Debugging.** ADB Debugging gives whoever holds the key full control of the device, not only the few commands Beamos uses. Beamos keeps one key for the whole installation, in `adb-key` in the state directory, mode 0600. It is made at the first Fire TV pairing, and it is never shown or logged. Beamos sends a fixed set of shell commands, and the only variable part is the player address. That address is built from the relay's own playlist URL and checked against a strict pattern before use. To revoke access, turn ADB Debugging off on the TV, or choose Developer Options, then revoke USB debugging authorizations. Deleting `adb-key` makes every Fire TV ask again. Beamos needs ADB Debugging on for every cast, and while it is on, any device on the network that can reach the TV's port 5555 can make the TV show the "Allow USB debugging?" prompt. Use it only on a network you trust.

## Prerequisites

- HTTPS in front of the app is required. Cookies are always Secure, so a plain HTTP browser session will not work through a LAN address.
- Publish the port only on loopback: `-p 127.0.0.1:18764:18764`. Put a trusted TLS terminator on the same host in front of it. Example only, not performed here: `tailscale serve --bg --https=443 http://127.0.0.1:18764`.
- Set `BEAMOS_WEB_ORIGIN` to that `https://` origin. Do not publish any cleartext port on the LAN or to the internet.

## Configuration

| Variable | Required | Meaning |
|---|---|---|
| `BEAMOS_API_SOCKET` | yes in production, one of the two | Path to the service's Unix socket, `/run/beamos/api.sock` in the container. Production setting. |
| `BEAMOS_API_URL` | development and tests only | Service origin, `http(s)://host[:port]`, no path, no trailing slash. Not used in production. |
| `BEAMOS_TOKEN` | yes | Service bearer token. Set inside the container from `/run/secrets/beamos-token`, never passed to Podman |
| `BEAMOS_WEB_ORIGIN` | yes | Public origin the browser uses, for example `https://beamos.example.com` |
| `BEAMOS_WEB_PASSWORD_HASH` | yes | Output of `hash-password`. Set inside the container from `/run/secrets/beamos-web-password-hash`, never passed to Podman |
| `BEAMOS_TVS_FILE` | no, default `/run/secrets/beamos-tvs` | JSON file listing the allowed TVs (file secret `beamos-tvs`) |
| `BEAMOS_ALLOW_NO_TVS` | no | Only the value `1` lets the TV list be empty: Beamos starts with `[]` in the TVs file, and the last TV can be removed. The page then asks for a TV to be added. Meant for an app whose user has not added a TV yet. |
| `BEAMOS_WEB_HOST` | no, default `0.0.0.0` | Bind address inside the container |
| `BEAMOS_WEB_PORT` | no, default `18764` | Bind port |
| `BEAMOS_PLUGINS_DIR` | no, absolute path | Directory of plugins, default `/app/plugins` in the image. A missing directory means no plugins. See [PLUGINS.md](PLUGINS.md). |
| `BEAMOS_PLUGIN_STORE` | no, absolute path | Folder of plugins installed from the Plugins tab. The streaming service reads it too, so set it there as well. Unset: installing is off. See [Plugins tab](#plugins-tab). |
| `BEAMOS_GITHUB_CLIENT_ID` | no | The client ID of the GitHub App people sign in with for private plugins. Default: the Beamos GitHub App. Set it together with `BEAMOS_GITHUB_APP_SLUG`, or leave both unset; one alone stops startup. Both set to empty: sign-in is off. See [Private plugins](#private-plugins-signing-in-to-github). |
| `BEAMOS_GITHUB_APP_SLUG` | no | The URL name of that GitHub App, used for the link that chooses its repositories. Default: `beamos-plugins`. Set it together with `BEAMOS_GITHUB_CLIENT_ID`. |
| `BEAMOS_WEB_STATE_DIR` | no, absolute path | Directory for the password hash, TV list, allowed devices list, search networks, TV ids and the GitHub sign-in saved in the browser (see [Settings](#settings-password-and-tvs) and [Allowed devices](#allowed-devices)). Unset: the browser cannot save |

Exactly one of `BEAMOS_API_SOCKET` and `BEAMOS_API_URL` must be set, never both and never neither.

The TVs file is a JSON array of 1 to 8 objects. The order is the order shown on the page. Don't write Apple TV entries by hand: the `pair` command (see "Pairing each TV") creates and updates them, so the credentials never pass through your terminal. Its shape, with fake values:

```json
[
  {"id": "living-room", "name": "Living Room", "host": "192.0.2.10",
   "identifier": "<pyatv identifier>", "credentials": "<Companion credentials>",
   "airplay_credentials": "<AirPlay credentials>"},
  {"id": "alexs-office", "name": "Alex's Office", "host": "192.0.2.11",
   "identifier": "<pyatv identifier>", "credentials": "<Companion credentials>",
   "airplay_credentials": "<AirPlay credentials>"},
  {"id": "bedroom", "name": "Bedroom", "host": "192.0.2.12", "kind": "chromecast"}
]
```

- `id` must match `^[a-z0-9-]{1,32}$` and be unique.
- `name` is 1 to 40 characters.
- `host` is an IPv4 address and must be unique across the TVs.
- `kind` is optional: `appletv` (the default when it is absent), `chromecast`, `firetv` or `roku`. A Chromecast, Fire TV or Roku entry is exactly `id`, `name`, `host` and `kind`, with no credentials, except that a Roku may also have `airplay_credentials`. Chromecasts are added with `POST /api/tvs` (see "Adding a Chromecast"), not with `pair`. Fire TVs and Rokus are added in Settings.
- An Apple TV needs `identifier` and `credentials`, both non-empty strings. `airplay_credentials` is optional and must be a non-empty string when present. Without it the TV still loads, shows "Needs pairing again" in Settings and cannot play until it is paired again. Chromecast entries never have it. A Roku entry may have it too. Without it a Roku loads and shows "Needs pairing again" in Settings and cannot play until it is paired. On a Roku, `identifier`, `credentials` and `companion_port` are refused.
- `companion_port` is optional, for Apple TVs only, an integer from 1 to 65535. Leave it out normally: the server then finds the TV's Companion service by mDNS discovery (a multicast DNS lookup, which usually does not cross VLANs or subnets). Set it only for a TV that is already paired but that discovery can't find from the server's network, such as a TV on another VLAN. The server then connects straight to `host` on that port with the stored identifier and credentials. Authentication and the idle rule are unchanged. Read the port from a scan on a machine that can see the TV, for example `atvscript scan` or `atvremote scan` from pyatv. Re-pairing the TV at the same `host` keeps the setting; pairing it at a new address drops it. Such a TV still plays: AirPlay needs no discovery either (see "AirPlay without discovery").

Startup fails with a message that names the bad field and never prints values.

`BEAMOS_WEB_STATE_DIR` must be an existing directory. It holds `password-hash`, `tvs.json`, `clients.json` (the allowed devices list), `buffer.json` (the video buffer size), `cast.json`, `links.json` (saved and recent stream links) and `github.json` (the GitHub sign-in for private plugins), all mode 0600. `cast.json` holds only the TV id and stream id of a cast that is playing on a TV (an Apple TV or a Chromecast), so that it can resume after a restart. Without a state directory there is no resume. A missing `clients.json` means the list is off. On first start, each missing password or TVs file is created from the password-hash secret and the TVs file. `clients.json` is never seeded from a secret. After that the files win, so a changed secret has no effect until you remove the files. The TVs file is still read and checked at every start. A saved file that is invalid stops startup, and the message names the file, never its contents.

## Secrets

The secrets are Podman file secrets, mounted read-only under `/run/secrets` and readable only by UID 10001. Podman never receives a secret value through an environment variable, a command-line argument or shell history.

The web image is published as `ghcr.io/bobbyrc/beamos-web`. Docker Compose users run `docker compose run --rm setup` instead of the steps in this section ([deploy/README.md section 13](../deploy/README.md#13-docker-compose)).

| Secret | Mounted at | Contents |
|---|---|---|
| `beamos-token` | `/run/secrets/beamos-token` | Service bearer token |
| `beamos-web-password-hash` | `/run/secrets/beamos-web-password-hash` | Output of `hash-password` |
| `beamos-tvs` | `/run/secrets/beamos-tvs` | TVs file (the default `BEAMOS_TVS_FILE`) |
| `beamos-api-keys` | `/run/secrets/beamos-api-keys` | Project API key hashes (optional; absent = API off) |

Create each secret from a private file outside every repository, never from a value typed on the command line. Write the token and password-hash files with an editor and keep them mode 600. Replace nothing in this README with real values:

```sh
podman secret create beamos-token ~/.config/beamos/token
podman secret create beamos-web-password-hash ~/.config/beamos/password-hash
```

`beamos-tvs` is created once, after the first TV is paired (see [Pairing each TV](#pairing-each-tv)).

To make the password hash, run the tool in the image. It asks for the password twice without echoing it and prints the hash. Copy the hash into `~/.config/beamos/password-hash` with an editor:

```sh
podman run --rm -it --user 10001:10001 localhost/beamos-web:latest python -m beamos_web hash-password
```

Mount each secret as a file owned by UID 10001:

```sh
--secret beamos-token,type=mount,uid=10001,gid=10001,mode=0400
--secret beamos-web-password-hash,type=mount,uid=10001,gid=10001,mode=0400
--secret beamos-tvs,type=mount,uid=10001,gid=10001,mode=0400
--secret beamos-api-keys,type=mount,uid=10001,gid=10001,mode=0400
```

The app reads `BEAMOS_TOKEN` and `BEAMOS_WEB_PASSWORD_HASH` from its environment. The deployment unit fills them from the mounted files inside the container, after Podman has started it, and then execs Python. The command has this shape:

```sh
sh -c 'BEAMOS_TOKEN="$(cat /run/secrets/beamos-token)" BEAMOS_WEB_PASSWORD_HASH="$(cat /run/secrets/beamos-web-password-hash)" exec python -m beamos_web'
```

The single quotes matter: the host shell passes the text unchanged, and the files are read only by the shell inside the container. Do not use `type=env` secrets or `-e` for these two values.

## Networking

The web container talks to the Beamos service through a private Unix socket. A Unix socket is a file that two processes on the same machine use to talk to each other, with no network address involved. The arrangement is:

- A named Podman volume, `beamos-control`, is mounted at `/run/beamos` in both containers. The relay mounts it read-write, because it creates the socket. The web container mounts it read-only.
- The socket is `/run/beamos/api.sock`. The directory is private (0700) and the socket is 0600. Both containers run as UID 10001, so only that user can use the socket.
- The API is the same authenticated HTTP API as before, sent over the socket with the bearer `BEAMOS_TOKEN`. The `streamId` rules are unchanged, and no operation works without the token.
- The client never falls back to TCP. If the socket is missing or refuses the connection, the page shows "Can't reach the Beamos service." The client also never follows redirects.
- The web container needs no network path to the relay at all. It still needs normal network access to reach the Apple TVs on the LAN.
- Home Assistant and the Apple TV still use TCP as before (the Apple TV fetches the playlist from the relay directly). The playlist URL stays a LAN URL served by the relay.
- AirPlay uses TCP port 7000 on each Apple TV and Roku, for playback, AirPlay pairing and `GET /info` (see "AirPlay without discovery"). No setting is needed: Apple TVs and Rokus always serve AirPlay there.
- Chromecast control uses TCP port 8009, the Google Cast port. Adding a Chromecast also reads its name over HTTP, on port 8008 or 8443. Multicast discovery (mDNS) is not used, so no mDNS path is needed between the container and the TVs. The Chromecast fetches the playlist and segments from the relay's LAN URL, so it needs the same path to the relay as an Apple TV.
- Fire TV control uses TCP port 5555, the ADB port, which must be reachable from the web container. The Fire TV fetches its player page, playlist and segments from the relay's LAN URL on port 18763, so it needs the same path to the relay as a Chromecast.
- Roku control uses TCP port 8060, ECP (the External Control Protocol, Roku's HTTP control). ECP needs no key, and the web container must reach it. The Roku fetches the playlist from the relay on TCP port 18763, like an Apple TV, so a Roku on another network needs a firewall rule to that port (see [Adding a Roku](#adding-a-roku)).
- Finding TVs (see [Finding TVs](#finding-tvs)) needs the web container to reach TCP 7000, 8443, 8008 and 5555 on each TV network. Firewall rules between the two must allow these four ports.

Requirements for the web container. The full run command is in `deploy/beamos-web.service`; it needs:

- `--user 10001:10001`
- the three `--secret … type=mount` options from the secrets section, and the command that reads the two value files before `exec python -m beamos_web`
- `-v beamos-control:/run/beamos:ro`
- `-e BEAMOS_API_SOCKET=/run/beamos/api.sock` and `-e BEAMOS_WEB_ORIGIN=https://beamos.example.com` (not secrets)
- `-p 127.0.0.1:18764:18764`

## Pairing each TV

Pairing is a one-time step per TV. The `pair` command is for Apple TVs; Chromecasts, Fire TVs and Rokus are added from the page (see [Adding a Chromecast](#adding-a-chromecast), [Adding a Fire TV](#adding-a-fire-tv) and [Adding a Roku](#adding-a-roku)). The `pair` command finds the TV at the address you give, asks for the PIN shown on the TV without echoing it, and writes the TV's identifiers and credentials straight into your private TVs file. An Apple TV needs two pairings, one after the other: Companion (remote control, power and home), which shows the first PIN, and AirPlay (video), which shows a second PIN. The command asks for each in turn. If the TV already has its Companion credentials and only the AirPlay ones are missing, it asks only for the AirPlay PIN, as Pair again does in Settings. It never prints or logs the credentials, and it never puts them on a command line.

The file is replaced atomically, so if anything fails (no TV at that address, wrong PIN, pairing refused, a bad `--id`, a host already used by another TV) the existing file is left exactly as it was. Other TVs in the file are kept. Pairing a TV again with the same `--id` replaces only that TV's entry.

The tool mounts only a dedicated pairing directory, `~/.config/beamos/pairing`, which holds nothing but `tvs.json`. It never sees the token, the password hash or anything else in `~/.config/beamos`. Replace the example id, name and address with your own, then run:

```sh
mkdir -p ~/.config/beamos/pairing && chmod 700 ~/.config/beamos ~/.config/beamos/pairing
podman run --rm -it --userns=keep-id --user "$(id -u):$(id -g)" -v ~/.config/beamos/pairing:/pairing:Z \
  localhost/beamos-web:latest \
  python -m beamos_web pair --id living-room --name 'Living Room' --host 192.168.1.50 --file /pairing/tvs.json
```

`--userns=keep-id` with `--user "$(id -u):$(id -g)"` runs the tool as you, so the file stays owned by you with mode 600. Repeat it for each TV before the secret exists.

**First time only.** After the last first-time pairing prints `Paired …`, create the secret once:

```sh
podman secret create beamos-tvs ~/.config/beamos/pairing/tvs.json
```

**Changing TVs later.** Before pairing again, keep a private copy of the current file as a rollback copy. It holds credentials, so it stays mode 600 and outside the pairing directory:

```sh
cp -p ~/.config/beamos/pairing/tvs.json ~/.config/beamos/tvs.json.previous
```

Pair as above. A failed pairing never changes `tvs.json`. After it prints `Paired …`, rotate the `beamos-tvs` secret to the new file by following the secret rotation and rollback guidance in `deploy/README.md`. Delete the rollback copy once the new file is confirmed working.

Pair Living Room and Alex’s Office separately, each with its own `--id`, `--name` and `--host`. Each TV gets its own credentials. Do not reuse Home Assistant's credentials. The `srptools==1.0.1` pin in `requirements.in` is required: with `srptools` 2.x, pairing fails.

## Finding TVs

Add TV in Settings searches the home network before it asks for an address. The page lists what it finds. Choose a TV to add it: the existing panel for its kind opens with the name filled in, and the panel's main button is focused. The page shows no address for such a TV, unless two results have the same name and kind.

- **Networks.** The search covers the /24 network of each saved TV (254 addresses each), and the networks you add in Settings. At most 4 networks are searched in all, counting the TVs' networks. Only private IPv4 networks are searched: 10.0.0.0/8, 172.16.0.0/12 and 192.168.0.0/16. Add a network by giving any address on it, such as 192.168.1.20, and remove one you added with Remove. The network of a saved TV is always searched and cannot be removed.
- **When.** Only when someone opens Add TV or chooses Search again, and when a cast or a move finds that its TV does not answer or that another device has its address. Nothing searches on a timer. A search runs for at most 20 seconds, and a search started while one is running joins it. A cast that has to look for its TV goes first: it ends a page search early, and the page says that some TVs may be missing.
- **What is contacted.** On each address: TCP 7000 (Apple TV and Roku, with no other port tried for a Roku), 8443 and 8008 (Chromecast), 5555 (the Fire TV's ADB port), and 18790 (the Beamos app on a Fire TV). At most 128 connections are open at once. The search reads names and ids only. A Fire TV is asked for its serial number with Beamos's existing ADB key only, never the public key, so no approval prompt appears on any TV.
- **Why not mDNS.** mDNS (multicast DNS, the Bonjour lookup that finds devices by multicast) does not work here. The web container is on another network and gets no multicast from the TV networks, so the search asks each address directly.
- **What is listed.** Apple TVs, Rokus and Chromecasts with a screen are listed by name, with their kind. A Roku is recognised from its reply on port 7000 and is never marked possible. Chromecast speakers, AirPlay speakers and Macs are not listed.
- **Possible.** A Fire TV is marked "Possible", because an open ADB port alone does not prove that the device is a Fire TV. A Chromecast is marked "Possible" when its answer does not say whether it has a screen.
- **Already saved.** A saved TV that the search finds is shown as Added, not as a new TV.
- **Not found.** A TV that is off is not listed, and neither is a Fire TV with ADB Debugging off (see Known gaps).

## Saved TVs follow their address

A TV's address can change when the router gives it a new one. Beamos keeps each TV's device id, the identifier the TV reports for itself (an Apple TV's or a Roku's device id, a Chromecast's unique device name, a Fire TV's serial number), in `tv-ids.json` in the state directory, together with the address it was read at.

- **Learning.** An id is learned when a TV is added or paired, and when a cast or a search reaches the TV. A TV that has not been reached since it was saved has no id, and it is not followed when its address changes (see Known gaps).
- **Only at its address.** An id counts only while the address stored with it equals the TV's address in `tvs.json`. An id is dropped when its TV is removed.
- **Before a cast.** A Chromecast, Fire TV or Roku is checked for its id before anything is played. If another device answers at its saved address, or nothing does, the search runs once for that TV, for up to 12 seconds, while the phase stays `checking_tv` and the status says "Looking for <TV>…". A TV searched less than a minute ago is not searched again. An Apple TV is not checked this way, because its pairing proves which TV it is.
- **A new address.** A saved TV is moved to a new address when its id is seen at exactly one address. If the same id is seen at two addresses, nothing moves. Two TVs that swapped addresses are both corrected. A search never moves a TV that is playing, paused or being paired, and a cast moves only its own TV. A page search corrects saved TVs the same way.
- **Then.** The cast goes on at the new address. The status shows "Found <TV> at a new address." for a minute. The log has `tv=<id> address=searching` and then `tv=<id> address=updated`, with the TV id only and never an address.
- **A reserved address.** A TV whose router keeps the same address never needs a search, so nothing waits.
- **State files.** `networks.json` and `tv-ids.json` in the state directory are written mode 0600, like the other files. A missing or damaged file is ignored, and a damaged id entry is dropped alone. A failed write to `tv-ids.json` is logged and never fails a cast.

## Adding a Chromecast

A Chromecast needs no pairing and no PIN. In Settings, Add TV searches for it first (see [Finding TVs](#finding-tvs)). When you enter the address yourself, the server connects to its IPv4 address on port 8009 and reads its name. The request below does the same without the page. Send a signed-in request (session, Origin and CSRF token, as for every browser POST):

```sh
curl -X POST https://beamos.example.com/api/tvs -H 'Content-Type: application/json' \
  -H 'Origin: https://beamos.example.com' -H 'X-CSRF-Token: <csrfToken from GET /api/session>' \
  -b '__Host-beamos=<session cookie>' \
  -d '{"kind": "chromecast", "host": "192.0.2.40", "name": "Kitchen"}'
```

- `name` is optional. Without it, or when it is blank, the device's own name is used.
- The reply is `201 {"tvs": [...]}`, and the new TV has `"kind": "chromecast"`.
- The address must answer Google Cast within 10 seconds, and its name must be read within 4 more. The whole call takes at most 16 seconds. Any failure is `502 tv_unreachable`. Nothing is saved.
- Refused with `400 invalid_tv`: a bad address, a loopback, link-local, multicast, `0.0.0.0` or `255.255.255.255` address (refused before any connection), a bad or duplicate name, an address that is already saved, a `kind` other than `chromecast`, or any other key in the body. Refused with `409 tv_limit` when 8 TVs are saved.
- Remove a Chromecast the same way as any TV: `DELETE /api/tvs/{id}`. Pairing a Chromecast is refused with `400 invalid_tv`.

A Chromecast is identified by its device id once Beamos has reached it, so its next cast finds a new address (see [Saved TVs follow their address](#saved-tvs-follow-their-address)). A Chromecast that has not been reached since it was saved has no id: when its address changes, remove the TV and add it again.

## Adding a Fire TV

A Fire TV needs no PIN. Beamos talks to it over ADB, the Android Debug Bridge, a developer connection that a Fire TV opens on the network once ADB Debugging is on. Beamos uses that connection to read the TV, wake it, open its player page and press Play/Pause or Home. The TV asks you to approve the computer instead of showing a PIN. Add it in Settings, in two steps:

1. On the Fire TV, turn on ADB Debugging. Open Settings, My Fire TV, About, and press Select on the device name about 7 times, until it says you are a developer. Go back, open Developer Options and turn on ADB Debugging.
2. In Settings, choose Add TV. If the search lists the Fire TV, choose it: its ADB port already answers, so the ADB steps are hidden, and you continue with step 3. Otherwise choose Enter an address instead, then Fire TV, and enter a name and the TV's IPv4 address, which is shown under Settings, My Fire TV, About, Network. Beamos connects to port 5555 and asks the TV to approve it.
3. The TV asks "Allow USB debugging?". Tick Always allow from this computer and choose Allow. Beamos waits up to 90 seconds and shows a countdown. When the TV accepts, it is saved with the name you gave it.

If the TV shows no question, turn ADB Debugging off and on again in Settings, My Fire TV, Developer Options, then start again. Android shows one such question at a time, and an earlier one that never got an answer can hold back the next. Beamos cannot see whether the TV shows the question.

Without the Always allow tick, the TV remembers the approval only for that one connection, so Beamos does not save the TV and asks you to start again. Pair again runs the same two steps for a saved Fire TV. It keeps that TV's id and address, and the approval updates that same entry. A new add is refused with `400 invalid_tv` when its address is already saved, or when its name or address is not valid (a loopback, link-local, multicast or broadcast address is refused too). The key that Beamos uses is described under [Security model](#security-model).

Errors, with the server's message:

- `502 tv_unreachable`: "No Fire TV answered at that address. Check that it is on and that ADB Debugging is turned on." The page has its own text: on the address field when you typed the address, and under the buttons, without the address, when you chose a search result.
- `409 pairing_not_approved`: "Nobody chose Allow on the TV in time. Start again. If the TV showed no question, first turn ADB Debugging off and on again in Settings › My Fire TV › Developer Options." The 90 seconds ran out.
- `409 pairing_refused`: "The TV refused the connection. Start again and choose Allow." The TV closed the connection after the prompt.
- `409 pairing_not_remembered`: "The TV allowed Beamos only once. Start again and tick Always allow from this computer."
- `503 pairing_key_unavailable`: "Beamos couldn't read or save its pairing key. The problem is on the Beamos server, not the TV. Check its state directory, then try again." Nothing is saved and the TV is not contacted. The log says `adb key unavailable reason=<no_state_dir|unreadable|unwritable>`.

A saved Fire TV whose key file is deleted shows "Needs pairing again" in Settings at once. A Fire TV whose approval was removed on the TV shows it after the next attempt to reach it is refused, because Beamos only learns of a refused key when it connects. Until it is paired again, a cast to it is refused with `tv_needs_pairing` before anything is sent to it.

A Fire TV is saved in the TVs file as `{"id","name","host","kind":"firetv"}`, with no credentials. Remove it the same way as any TV.

## Adding a Roku

A Roku is played over AirPlay, as an Apple TV is, so it has one AirPlay PIN and no Companion pairing. Beamos reads its power state and the app in front over ECP, the External Control Protocol: Roku's own HTTP control on TCP port 8060. ECP needs no key. Beamos sends only two key presses: PowerOn, to wake the Roku, and Home, after a move or a stop, and only when our cast put the AirPlay screen up, the viewer has not left it, the TV is on and that screen is in front.

**Busy or idle.** The home screen, a screensaver, an input (HDMI or antenna) and the Roku's AirPlay screen count as idle. The AirPlay screen stays after our own cast ends, which is why it counts as idle. Any other app counts as busy. The cost: a video that someone else plays over AirPlay on the Roku looks the same as that leftover screen, so a cast interrupts it. In standby the Roku reads Ready, and Headless for about 2 s while waking. Its ports 7000 and 8060 keep answering in standby.

1. Turn the Roku on. In Settings, choose Add TV. If the search lists the Roku, choose it. Otherwise choose Enter an address, then Roku, and enter a name and the Roku's IPv4 address.
2. The Roku shows a 4-digit PIN. Enter it on the page. Expect "Paired <name>." The Roku is saved at once, and no second PIN follows.

If no Roku answers at the address, or the address does not give a Roku's reply, the add fails with `502 tv_unreachable`: "No Roku answered at that address. Check that it is on." Pair again, in Settings, asks for a new PIN. A Roku is saved in the TVs file as `{"id","name","host","kind":"roku"}`, with `airplay_credentials` after pairing. Remove it the same way as any TV.

**Limited mode.** Roku OS 14.1 and later use limited mode by default. In it Beamos can still read the power state and the app in front, but the Roku refuses key presses (403). Wake still works: PowerOn is tried first and refused, and then the AirPlay launch wakes the TV by starting the video. The TV is on in about 3 s. Its own start-up then switches to its home screen or last input and ends that video about 3 s later, so Beamos waits until the app in front has stayed the same for 3 s (at most 8 s) and plays again. A "stopped" within 10 s after a wake is taken as the TV's start-up, so the video is started again once; a viewer who presses Back in those 10 s sees it restart once. If the TV is still not on 8 s after the first launch, the cast fails with "<TV> didn't wake up. Turn it on with its remote, then try again. To let Beamos turn it on, allow Network access on the Roku in Settings › System › Advanced system settings › Control by mobile apps." Turning on Network access has not been tested: it should let PowerOn and Home reach the Roku. A recovery never wakes a sleeping TV.

Home is refused in limited mode, so after a Stop the Roku can stay on its AirPlay screen. That screen never closes by itself: it stays until someone presses a key on the remote or another cast starts. After a Stop, or when the stream ends or fails or a recovery gives up, the page then says "<TV> stays on its AirPlay screen until you press Home on its remote." That sentence is not shown after a move or a pause.

**Another network.** A Roku on another network, such as an IoT VLAN or a guest network, needs a firewall rule that lets it reach the relay host on TCP port 18763. Otherwise pairing works and playback never starts.

## Fire TV playback

On a Fire TV the stream plays in Silk, the browser on the TV, not in a player app. When a cast starts, Beamos opens a page that the relay serves at `/<token>/player` in a new Silk tab. The page loads hls.js and plays the playlist muted, because Silk allows video to start without sound only when it is muted. Beamos then sends the Play/Pause key over ADB, which unmutes the video and takes it full screen, so the viewer does not need to press anything. (After the TV has slept, the Enter key does not reach the page; Play/Pause does.) Beamos sends it only while the page's latest report says muted, because with the sound on the same key pauses. If that press does not work, the page says "Press Play/Pause on the remote for sound and full screen." and the viewer can press Play/Pause on the remote, which needs one press. Select also works, but needs two presses, because the first press only wakes the browser pointer. Select reaches the page as a key or as a click, depending on the TV, and the page treats both the same: sound and full screen while muted, then pause and resume.

The page reports its state to the relay every 2 seconds, and at once when it is muted, hidden or full screen. Beamos reads the latest report, and it counts a report as missing once it is 15 seconds old. Each reading turns into one of these outcomes:

| What the page reports | What Beamos does |
|---|---|
| playing, with the position moving | Healthy. Shown as playing. |
| loading or buffering | Buffering. After 20 seconds without progress it is a stall, and the stall is healed. |
| paused | The viewer's choice, never a stall. |
| error (the page could not repair playback itself) | Healed with a replay. |
| left: Back after full screen, Home, or the tab closed | Stopped. The cast ends as "Stream ended", and nothing is replayed. After Back our page is still in front, so Beamos sends one Home (see Back below). While the TV is parked (see Parked below), a "left" report is read as "gone" instead. |
| no report for 15 seconds | Beamos reads the screen over ADB. Silk on screen: the page is gone, so the cast reconnects. Another app: stopped. |
| ADB cannot be reached and there is no report | Unreadable. Nothing is sent, and the log says `monitor=unknown`. |

The page also repairs itself before any of this is needed. It counts movement only while the video is not seeking and has data to play (readyState 3 or more), and only when the browser's decoded frame count has risen since the last check, because hls.js can jump over a gap in the live stream by itself, and a position that moves while the picture is frozen is not progress. A check with a lower frame count means the browser restarted its counter, and is not movement. A check in which the video seeked since the last check is not movement either, because a nudge decodes frames too. The page reports `playing` only after two checks in a row show movement. Without progress for 3 seconds (`STUCK_MS`) the page reports `buffering`. Without progress for 8 seconds (`NUDGE_AFTER_MS`) it restarts loading and jumps back to the live edge, at most once every 10 seconds (`NUDGE_GAP_MS`) and at most 5 times (`MAX_NUDGES`). After playback has run steadily for 30 seconds (`STEADY_MS`), the nudge and media-error counts reset. It retries network failures, waiting 1, 2, 4 and then 5 seconds between tries. Playlist and segment failures have separate clocks: a loaded playlist ends only a playlist failure, a loaded segment ends only a segment failure, and the page gives up at the first failure after an outage of that kind is 60 seconds old (`NETWORK_GIVE_UP_MS`). hls.js spaces its own retries, so the give-up can come later, about 95 seconds in testing. It repairs media errors up to 3 times in any 60 seconds (`MEDIA_FIXES`, `MEDIA_WINDOW_MS`). Each self-repair counts toward `page_recoveries`, which Beamos logs. Past those limits the page reports `error`.

The page waits up to 18 seconds for its first playing report after a launch, and never later than 25 seconds after the launch began, which keeps the launch under the 30-second limit the cast gives it. If no report arrives, the cast fails with "Couldn't start the video" and Beamos sends Home. A Fire TV is busy when another app is playing, or when Silk is in front and its own media is playing, buffering, connecting, fast-forwarding, rewinding or skipping. Paused Silk counts as idle. A busy Fire TV is not sent anything at all, as with the other kinds.

If a first launch is cancelled, or loses its connection after the page is asked to open, Beamos closes the player page with Home. Silk may not be in front yet right after the page is asked to open, so Beamos sends Home every half second, for up to the 18-second page wait, until Silk is in front or another app comes in front. A recovery reopen that is cancelled by a web shutdown keeps its page, and the restarted process picks it up. Stop closes the page of a reopen that is still opening. After a web restart, Stop closes the player page even before the first reading, while Silk is in front. A "left" report with Silk still in front gets 15 seconds for a reopened page to report before the cast ends. With another app or the launcher in front, the cast ends at once.

**Pause and Home.** Pausing a cast on a Fire TV sends Home over ADB, which closes the player page, and resume opens a new one from the live edge. Moving the cast to another TV does the same to the Fire TV, and only while its own Silk page is on screen. Any other app is left alone. Home is not sent when the page is hidden, because it is no longer on screen.

**Back.** Back leaves full screen, and the page reports "left" while it is still visible. The page cannot close its own Silk tab, so it says "Returning to the home screen…", and Beamos ends the cast and sends one Home, only while Silk is in front. If Home does not arrive within 10 seconds, the page says "Stopped." A failed Home changes nothing about the cast (`home=failed`), and Home is never sent once a newer cast has started checking that TV. A "left" report from a hidden page (Home, or another app) sends nothing.

**Parked.** When Beamos closes the player itself during a recovery (Home sent when the cast ends the player, or after a reopen fails), the Fire TV is parked. While it is parked, a "left" report reads as "gone", so the recovery goes on, and so does the launcher or Silk in front. The park ends when a page reports again, or when a new cast or a move starts.

**Viewer leaves a reopen.** While a reopened page is awaited (after a recovery, a first launch or a replay), Beamos reads the page's report first, then the screen. Once Silk has been in front, the launcher or another app in front means the viewer has left, usually by Home. The cast then ends as "Stream ended", and Beamos sends nothing more. A reopen where Silk never comes in front keeps waiting, so the recovery goes on as before. Beamos's own Home never counts as the viewer leaving. The same rule applies when the page reports an error during the wait.

Fire TV's own log lines, in addition to the shared ones (which carry the `cast tv=<id>` prefix): `tv=<id> state=<…> power=<on|off|unknown> app=<launcher|silk|other|unknown>` (the reading, never the package name), `tv=<id> sound=on|skipped|failed` (the sound press), `tv=<id> home=sent|skipped|failed`, and `tv=<id> report=other_address` (a page report came from an address that is not the TV's, so it was ignored). The page's repairs appear in the shared line `cast tv=<id> receiver=page_recoveries:<n>`. The player address, the token and the key never appear in a log line.

## Settings (password and TVs)

The browser's Settings can:

- **Change the password.** You give the current password and the new one (12 to 1024 characters). Other signed-in browsers are signed out; the one you changed it from stays signed in.
- **Pair a TV.** Add TV searches first (see [Finding TVs](#finding-tvs)): choose a result, or choose Enter an address instead, then give a name and the TV's IPv4 address. The TV shows a 4-digit PIN, and you enter it on the page. An Apple TV then shows a second PIN for AirPlay, and the page asks for it as its last step. Only one pairing is open at a time, and each step lasts 120 seconds. A PIN that is not 4 digits keeps the pairing open. A PIN the TV refuses ends that step, and nothing from it is saved. An Apple TV is saved after its first step, so one whose AirPlay step never finished shows "Needs pairing again". A Fire TV has no PIN: it is added in two steps and approved on the TV, with 90 seconds to approve (see [Adding a Fire TV](#adding-a-fire-tv)). A Roku shows one PIN and is saved when it is accepted (see [Adding a Roku](#adding-a-roku)).
- **Pair again.** This keeps the saved TV's `companion_port` setting. A Fire TV is approved again on the TV, with the same steps. An Apple TV saved without AirPlay credentials shows "Needs pairing again before it can play. Choose Pair again." For it, Pair again asks only for the AirPlay PIN.
- **Search networks.** Add TV lists the networks it searches. Add one, or remove one you added, from the same panel (see [Finding TVs](#finding-tvs)).
- **Remove a TV.** A TV that a cast is using cannot be removed, and neither can a TV that an open pairing is re-pairing. The last TV cannot be removed. The list holds up to 8 TVs.
- **Move a running cast to another TV.** The cast must be playing from the page. The other TV plays the same stream (over AirPlay on an Apple TV or a Roku, the Default Media Receiver on a Chromecast), and the old TV is handed back: an Apple TV's AirPlay session is closed, so it leaves the player, and then gets its home button, a Chromecast closes its player if the app is the Default Media Receiver, and leaves any other app alone. A Fire TV gets the Home key over ADB, only while its own Silk page is on screen. A Roku's AirPlay session is closed too, and it gets the Home key over ECP only if that session was open. If the move fails, the cast keeps playing on its current TV and the page shows the reason.
- **Allowed devices.** Off by default. See [Allowed devices](#allowed-devices).

Saved changes apply at once, with no restart, including to the project API's TV list.

Saving needs `BEAMOS_WEB_STATE_DIR`. In the container it is the `beamos-web-state` volume at `/var/lib/beamos-web` (see `deploy/README.md`). Without it, saves are refused with `503`, and the server says "Settings can't be saved on this server."

Pairing finds the TV by its address only. For a TV reachable only through `companion_port` (no mDNS), Pair again works when the TV still needs only its AirPlay PIN: the AirPlay step needs no discovery. Pairing such a TV's Companion side, new or again, still needs discovery (see Known gaps).

**AirPlay without discovery.** For AirPlay playback and AirPlay pairing, Beamos first scans the TV's address, unless the TV is saved with `companion_port`, where a scan is skipped because it would find nothing. If there is no scan result, it reads `GET /info` from the TV's port 7000 and builds the AirPlay service from it: the reply carries the TV's own AirPlay discovery record (`txtAirPlay`), with the same properties a scan returns (`features`, `flags`, `model`, `osvers`, `deviceid`). The TV refuses `/info` (HTTP 403) unless the request names an AirPlay client in its User-Agent, so Beamos sends one. If `/info` can't be read or has no usable `features`, playback fails with `tv_unreachable` and pairing says "Can't reach a TV at that address".

**The `pair` command still works, but it only updates the TVs secret file.** Once `tvs.json` exists in the state directory, a running server uses that copy, not the file. To add a TV to a server that has saved state, pair it in the browser. The other route is to go back to the secrets as described in `deploy/README.md`.

## Saved and recent links

The `Stream link` tab keeps the links you use, on the server, so every signed-in device sees the same lists.

- **Recent** holds the last 10 links cast from that tab, newest first. A link is added when the server accepts the cast, even if the stream then fails. Casts from a plugin, the project API or Home Assistant are not added. Remove one link, or all of them with `Clear recent`.
- **Saved** holds up to 100 links with a name of your choice (up to 80 characters). Save one from Recent, or type an address and choose `Save link`. A saved address is not repeated under Recent.

Both are in `links.json` in the state directory. A missing or damaged file counts as empty, and the next change replaces it. Without `BEAMOS_WEB_STATE_DIR` nothing is kept and the tab has only the form.

## Allowed devices

An optional list of the addresses allowed to fetch video from the relay. It is off by default. It sits on top of the relay's firewall (see [Security model](#security-model)).

- Off (the default): the relay serves video to any address its firewall admits. Nothing else changes.
- On: the saved TVs, of every kind, plus the addresses and CIDR ranges you list are allowed. A saved TV is always allowed and is never typed into the list. Adding, pairing or removing a TV updates the relay at once.
- Entries are IPv4 addresses such as `192.168.1.20`, or ranges such as `192.168.1.0/24`. Up to 32 entries, each once. A range must start at its network address (`192.168.1.0/24`, not `192.168.1.20/24`). Loopback (`127.0.0.0/8`), link-local (`169.254.0.0/16`) and multicast (`224.0.0.0/4`) addresses, and any range that overlaps them, are refused with `400 invalid_clients`.
- The relay checks this list on video requests only (playlists and segments). The API routes that Home Assistant and other clients use are never restricted by it.
- The setting is saved in `clients.json` in the state directory. The relay itself keeps the list in memory and forgets it on a restart. The web server pushes it again before every cast, resume or move, so a restart of the relay is handled.
- If the list cannot be applied while it is on, a cast or move is refused with "Couldn't apply the allowed devices list on the Beamos service, so nothing was sent to <TV>." While it is off, a failed push does not block a cast. A failed push can leave the relay with the list it had before, until the next successful push. Pushes go one at a time, so an older list cannot overwrite a newer one.

The setting is read with `GET /api/settings/clients` and changed with `PUT /api/settings/clients` (body `{"restrict": true|false, "clients": [...]}`). The reply has `restrict`, `clients` and `applied`. `applied` is `false` when the setting is saved but the relay could not be told (for example, it is offline). That is still a `200`. Saving needs `BEAMOS_WEB_STATE_DIR` (`503 state_unavailable` otherwise).

## Video buffer

How much memory the relay may use for the video it keeps, which is how far back a viewer can pause or rewind.

- **Automatic** (the default) keeps 2 minutes and uses at most an eighth of the memory the relay may use, 384 MB in a 3 GB container.
- **A size**, from 64 MB to a quarter of that memory, keeps as much as fits, at most 30 minutes. The page says about how long that is, from the bit rate of the current stream, or for 6 Mbit/s when nothing plays.
- A change applies to the running stream at once. A smaller size drops the oldest video.
- A paused viewer is waited for as long as the kept video lasts, at least 3 minutes. So with a large size, a stream whose TV went away without telling Beamos can run on for up to 30 minutes.
- A Fire TV jumps to live when it resumes more than about 20 seconds behind, whatever the size.
- The setting is saved in `buffer.json` in the state directory. A missing or damaged file means Automatic. The relay forgets the size on a restart, so the web server sends it again before every cast, resume or move. If that fails, or the relay is an older version without the setting, the cast goes on.

The setting is read with `GET /api/settings/buffer` and changed with `PUT /api/settings/buffer` (body `{"megabytes": null}` for Automatic, or `{"megabytes": 512}`). The reply has `megabytes`, `applied`, `supported` (`false` for an older relay) and `relay` (the relay's `GET /buffer`, or `null`). A size outside the relay's limits gets `400 invalid_buffer`. While the relay is offline the size is saved unchecked, with `applied: false`.

## Plugins tab

The Plugins tab (`#/plugins`) adds plugins from a GitHub link. Built-in plugins (from `BEAMOS_PLUGINS_DIR`) and installed ones are listed together.

- **Add.** Paste a link such as `https://github.com/owner/repository`, or add `/tree/<ref>` for a branch or tag. Beamos downloads that commit and reads the plugin's description. Then a review shows the name, the description, the repository and the full commit id.
- **Install.** Read the review and choose Install. The password is not asked for: being signed in is enough. The plugin is saved, the streaming service reloads its plugins, and the plugin starts. There is no restart and no new sign-in.
- **Update.** Check for update on an installed plugin. Beamos fetches the commit the link points to and shows it in the same review, next to the old commit. Only the reviewed commit is installed.
- **Remove.** Confirm, and the plugin's routes, files and page additions go away at once.

A plugin is code with full access to Beamos, including the saved TVs and every secret. Anyone who is signed in can install one, so do not leave a signed-in browser open to others. Install only code you trust. See [PLUGINS.md](PLUGINS.md) for what a plugin must contain.

Install, update and remove are refused while something plays: "Something is playing. Stop it first, then try again."

When a plugin fails, nothing stays half-changed:

- A plugin that fails to start on install is removed again, and the review says why.
- An updated plugin that fails to start is replaced by the old version, which keeps working.
- An installed plugin that is broken at startup never stops Beamos. It is left out, and the tab shows its error under its name. The other plugins load.
- In the rare case that putting the old version back fails, the tab asks you to restart Beamos.
- If the streaming service can't take the old version back at once, for example because something started playing, Beamos keeps trying every 30 seconds.

Limits:

- A download is at most 20 MB.
- Unpacked, a plugin is at most 50 MB, 2000 files and 2000 folders.
- Links and special files (symbolic links, hard links, devices, pipes) are refused.
- One change or check runs at a time, and a second one is refused until the first ends. A check replaces an earlier one that is waiting for install. A check is kept for 10 minutes.
- The plugin needs `beamos-plugin.json`, and `relay.cjs` or `web/plugin.py` (see [PLUGINS.md](PLUGINS.md)).

Beamos contacts `api.github.com` and `codeload.github.com` to download a commit, and `github.com` for the sign-in only.

### Private plugins: signing in to GitHub

A private repository needs a sign-in. Beamos uses GitHub's device flow: the tab shows a short code, you open GitHub and enter it, then choose the repositories Beamos may read. No GitHub password passes through Beamos, and no client secret is used. The GitHub App has read-only access to the contents of the repositories you choose. One sign-in is kept per server, and it covers every private plugin on that server.

The sign-in is a pair of tokens. Beamos renews the short-lived one itself. The pair is kept only in `github.json` in the state directory, mode 0600. It never goes to the plugin store, the browser or the log. Sign-out deletes `github.json` and keeps the installed plugins. Updating a private plugin then needs a sign-in again.

Sign-in is offered by default, through the Beamos GitHub App (`beamos-plugins`). It needs `BEAMOS_WEB_STATE_DIR`. The tokens stay on the server that runs Beamos: that server talks to GitHub directly, and no one else receives them, including the people who make Beamos.

To use your own GitHub App, register it with device flow enabled, expiring user tokens turned on, and the permission Contents set to read-only. Set `BEAMOS_GITHUB_CLIENT_ID` to its client ID and `BEAMOS_GITHUB_APP_SLUG` to its URL name, then restart. No client secret is needed. Set both: with only one of them, Beamos refuses to start, so that one app is never mixed with another. A sign-in made with a different app stops working, so sign in again.

To turn sign-in off, set both variables to empty. The tab then has no GitHub card, and only public repositories can be installed.

## Project API

The Project API lets other projects (scripts and services) start, pause, resume and stop casts. It uses the same controller and the same rule as the page: one cast at a time, shared by the page, the API and every project. A project sees and controls only the casts it created. Any other cast, including the page's, returns `404`. While a project's cast is playing, new casts from the page or any project get `409 cast_in_progress` until it is paused, stopped or ends, so its owner never loses control of its stream.

The API is off until you add keys. Each project gets its own key.

**Create a key for a project.** Keep the keys in a dedicated directory:

```sh
mkdir -p ~/.config/beamos/api-keys && chmod 700 ~/.config/beamos/api-keys
podman run --rm --userns=keep-id --user "$(id -u):$(id -g)" -v ~/.config/beamos/api-keys:/keys:Z \
  localhost/beamos-web:latest \
  python -m beamos_web api-key new --project media-bot --keys-file /keys/keys.json --token-file /keys/media-bot.key
```

The key goes to `~/.config/beamos/api-keys/media-bot.key`, and only that project should get it. Keep it mode 600. Never paste it into chat, onto a command line or into a repository. `keys.json` holds only hashes, not keys. Load it once as a Podman file secret:

```sh
podman secret create beamos-api-keys ~/.config/beamos/api-keys/keys.json
```

It is mounted with the other secrets (see [Secrets](#secrets)). The file is read only at startup.

**Rotate a key.** Run `new` again for the same project with a new token file name, for example `--token-file /keys/media-bot-2.key`. This replaces that project's hash in `keys.json`. Rotate the `beamos-api-keys` secret as described in `deploy/README.md`, then restart the controller. The old key stops working after the restart.

**Revoke a key.** Remove the project's hash from `keys.json`, then rotate the `beamos-api-keys` secret and restart the controller as above:

```sh
podman run --rm --userns=keep-id --user "$(id -u):$(id -g)" -v ~/.config/beamos/api-keys:/keys:Z \
  localhost/beamos-web:latest \
  python -m beamos_web api-key revoke --project media-bot --keys-file /keys/keys.json
```

**Routes.** The base path is `https://beamos.example.com/api/v1`. Send the key as `Authorization: Bearer <key>`. The requests, responses and error codes are in [`openapi.yaml`](openapi.yaml).

| Route | Use |
|---|---|
| `GET /api/v1/tvs` | List the TVs |
| `POST /api/v1/casts` | Start a cast. Returns `202` and runs in the background |
| `GET /api/v1/casts/{castId}` | Read a cast's phase |
| `DELETE /api/v1/casts/{castId}` | Stop a cast |
| `POST /api/v1/casts/{castId}/pause` | Pause a playing cast |
| `POST /api/v1/casts/{castId}/resume` | Resume a paused cast |

**Example.** The Go client in `examples/go-client` reads the key from a file, so the key never appears on the command line. `BEAMOS_API_BASE` is required and must be your controller's `https://` origin with no path. The client checks it before reading the key, refuses `http://`, and never follows redirects, so the key goes only to that origin:

```sh
cd examples/go-client
BEAMOS_API_BASE=https://beamos.example.com BEAMOS_API_KEY_FILE=~/.config/beamos/api-keys/media-bot.key go run . tvs
```

**Pause and resume.** On a Chromecast, pause closes its player, and resume starts it again from the live edge. On a Fire TV, pause sends Home, which closes the player page, and resume opens a new one. The rest of this paragraph is for an Apple TV. Pause stops only this cast's own relay stream and ends its AirPlay session, so the TV leaves the player within seconds. It does not send play, pause or toggle commands to the TV. Resume starts a fresh stream from the same link at the live edge and opens a new AirPlay session. Missed content is skipped and nothing is replayed. The TV is handed the stream again only if it is idle. Resume never wakes the TV, and it can take as long as a first cast. If the TV is busy, unknown or asleep, the cast stays `paused` with `error` set, so you can try again. The link is kept in memory only, for at most 3 hours from the cast's start, including while a resume is starting: a resume that reaches that limit stops its own new stream and opens nothing. After that, pause and resume return `409 cast_expired`.

## Diagnostic (read-only)

Use this to test the idle rule on a real TV. It loads the same configuration as the server, so it needs all three secrets mounted as files and the two value files read inside the container, exactly like the service:

```sh
podman run --rm -it --user 10001:10001 \
  --secret beamos-token,type=mount,uid=10001,gid=10001,mode=0400 \
  --secret beamos-web-password-hash,type=mount,uid=10001,gid=10001,mode=0400 \
  --secret beamos-tvs,type=mount,uid=10001,gid=10001,mode=0400 \
  -e BEAMOS_API_SOCKET=/run/beamos/api.sock -e BEAMOS_WEB_ORIGIN=https://beamos.example.com \
  localhost/beamos-web:latest \
  sh -c 'BEAMOS_TOKEN="$(cat /run/secrets/beamos-token)" BEAMOS_WEB_PASSWORD_HASH="$(cat /run/secrets/beamos-web-password-hash)" exec python -m beamos_web diagnose --tv living-room --wait 10'
```

The diagnostic does not use the service socket, so the socket does not need to exist; the variable only has to be set for configuration to load.

It reads the TV state and prints these lines, in this order:

- `tv: <id> (<name>)`
- `kind: appletv`, `kind: chromecast`, `kind: firetv` or `kind: roku`
- `connected: yes`, or `connected: no (<reason>)` and exit code 2 when the TV cannot be found or connected to. A Fire TV whose key is missing or refused prints a "needs pairing" line and exits with code 2.
- `power: on`, `off` or `unknown`.
- `media-control flags event: received`, or `not received within <n> s`. No event at all is different from an explicit idle report, and the diagnostic keeps them apart.
- `flags: 0x<hex> (<flag names>)`, only when an event arrived.
- `classified: idle`, `busy`, `asleep` or `unknown`: the state the service would act on.
- When the TV is on and no event arrived, one more line says an awake TV will be refused until this is understood.

`--wait` sets how many seconds to wait for the flags event (default 10). It applies to Apple TVs only.

For a Chromecast the output is shorter: `tv`, `kind: chromecast`, then `connected: yes` (or `no`, with exit code 2), `power: on` or `off`, and `classified: idle`, `busy` or `unknown`. It only reads the device's status; it does not launch or quit anything, and it does not use the flags event.

For a Fire TV or a Roku the output has the same lines as a Chromecast's, with `connected` read over ADB (a Fire TV) or ECP (a Roku), and `classified` can also read `asleep`. A Roku needs no key. For a Fire TV, it reads the TV's screen and playing media only, and never sends a key. A Fire TV needs the ADB key, `adb-key`, which lives in the state directory, so this run mounts the `beamos-web-state` volume read-only and sets `BEAMOS_WEB_STATE_DIR` to it. Use the id of the Fire TV in place of `<id>`:

```sh
podman run --rm -it --user 10001:10001 \
  --secret beamos-token,type=mount,uid=10001,gid=10001,mode=0400 \
  --secret beamos-web-password-hash,type=mount,uid=10001,gid=10001,mode=0400 \
  --secret beamos-tvs,type=mount,uid=10001,gid=10001,mode=0400 \
  -v beamos-web-state:/var/lib/beamos-web:ro \
  -e BEAMOS_WEB_STATE_DIR=/var/lib/beamos-web \
  -e BEAMOS_API_SOCKET=/run/beamos/api.sock -e BEAMOS_WEB_ORIGIN=https://beamos.example.com \
  localhost/beamos-web:latest \
  sh -c 'BEAMOS_TOKEN="$(cat /run/secrets/beamos-token)" BEAMOS_WEB_PASSWORD_HASH="$(cat /run/secrets/beamos-web-password-hash)" exec python -m beamos_web diagnose --tv <id> --wait 10'
```

The Fire TV is looked up in the saved list (the state directory's `tvs.json`, once it exists), so add it in Settings first. A missing key, or a key the TV refuses, prints `needs pairing: the TV no longer accepts our key. Pair it again from Beamos settings.` and exits with code 2.

Try it in each of these states and compare the output with what the TV is doing:

1. TV on the home screen.
2. TV playing something.
3. TV paused.
4. TV asleep.

The diagnostic never wakes the TV and never launches anything. It opens a Companion session to an Apple TV, or a Cast connection to a Chromecast, while it runs; for a Roku it only reads port 8060.

## Development and tests

Use Python 3.12 with a virtual environment built from the lock file:

```sh
cd web
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt
.venv/bin/python -m unittest discover -s tests -t .
```

The tests are offline. They use a synthetic relay and a fake TV controller, and never contact a real device. The Fire TV tests use a fake ADB device on 127.0.0.1, so the ADB client is exercised against real ADB packets without a TV. The TV page's browser tests are Node tests in the relay (`relay-tvpage.test.cjs`, run by `npm test` in the repository root); they need the Chromium that `npx playwright install chromium` installs. The browser page tests are `node --test web/tests/page.test.cjs`, run from the repository root, and need the same Chromium. The Plugins tab has its own: `node --test web/tests/plugins-page.test.cjs`.

To measure how long a cast takes to start, run `.venv/bin/python ../bench/start.py` from `web/`. It needs the relay's npm packages and Chromium, uses synthetic pages and a scripted TV, and takes a few minutes. On a real server, the `start_times` line of this program and the `start_timing` line of the relay show the same steps for each cast.

To try the page without devices, run the development server. It uses the same synthetic relay and fake TVs. It loads no plugins unless you pass `--plugins ../plugins`, which loads the plugins in the repository's `plugins/` directory:

```sh
cd web
.venv/bin/python -m tests.devserver --scenario success --port 18764
```

The fake TV list has five TVs: Living Room and Alex’s Office (Apple TVs), Bedroom, a Chromecast at `192.0.2.12`, Den, a Fire TV at `192.0.2.13`, and Basement, a Roku at `192.0.2.14`. The fake Chromecast answers at one address only: `192.0.2.40`, named "Kitchen Chromecast". Adding that address as a Chromecast works, and any other address gets `502 tv_unreachable`. Den needs no PIN: its approval comes after 3 polls by default. Basement, the Roku, asks for the PIN `5678`.

It prints the scenario, the address to open (`http://127.0.0.1:18764/`), the password `beamos-dev-password`, the pairing PIN `1234` (any other PIN is refused), a temporary state directory, and the reminder that `192.0.2.40` is the only address that answers as a Chromecast. Settings you save go into that directory. Ctrl-C removes it. SIGTERM stops the process without cleanup, so `beamos-dev-state-*` stays in the temporary directory and you remove it by hand.

Scenarios (`--scenario`, default `success`):

- `success`: the stream is ready after 8 status polls, and the fake TV answers after 1.5 s. The cast plays.
- `slow`: the stream never becomes ready, so the cast ends with the 90-second timeout message.
- `failed`: the relay fails the stream with `no_stream_found`.
- `stale_failed`: the relay still holds a failed stream when the app starts. A new cast goes ahead over it.
- `tv_busy`: the TV reports that it is playing, so nothing is sent to it.
- `tv_unknown`: the TV's state cannot be read, so nothing is sent to it.
- `tv_unreachable`: the TV cannot be reached.
- `asleep`: the TV is asleep. It is woken, then cast to.
- `relay_offline`: the relay address refuses connections, so the page reports the service offline.
- `elsewhere`: a stream started outside the app is already on the relay, so the cast fails with "Another stream is already running. Stop it first."
- `move_fails`: the stream is ready after 3 polls, and Alex’s Office reports busy. Moving a cast there fails, and the cast stays on Living Room.
- `pair_unreachable`: no TV answers at the address you enter, so pairing fails with "Can't reach a TV at that address. Check that it is on." (For a Fire TV the same case gets the Fire TV message.)
- `fire_timeout`: nobody chooses Allow on Den, so the approval runs out with "Nobody chose Allow on the TV in time…"
- `fire_waiting`: Den never approves, so the page keeps waiting on its countdown until the server gives its final answer.
- `fire_refused`: Den refuses the connection, with "The TV refused the connection. Start again and choose Allow."
- `fire_once`: Den allows Beamos only once, with "The TV allowed Beamos only once. Start again and tick Always allow from this computer."
- `fire_needs_pairing`: Den needs pairing again, so casting to it gives `tv_needs_pairing`.
- `roku_asleep`: Basement stays off after the AirPlay launch, so the cast fails with `tv_wake_refused`.
- `roku_needs_pairing`: Basement needs pairing again, so casting to it gives `tv_needs_pairing`.
- `roku_stop`: Basement plays, and after Stop it stays on its AirPlay screen (Home refused), so the page shows "Basement stays on its AirPlay screen until you press Home on its remote."
- `clients_unapplied`: the relay refuses the allowed devices list (`/clients` answers 503), so `applied` is `false`. With the list on, a cast is refused with "Couldn't apply the allowed devices list on the Beamos service, so nothing was sent to <TV>."
- `find`: the search with TVs on 192.168.1.x: an unsaved Apple TV, an unsaved Chromecast, a possible Fire TV, a possible Chromecast that answers on 8008 only, one saved TV that is found, and a speaker and a Mac that are not listed. The find scenarios also have an unsaved Roku at `192.168.1.26`.
- `find_none`: nothing answers on the network, so the search lists nothing.
- `find_first`: the saved TVs are on 192.0.2.x, so no network is known and the search starts in the first-time state.
- `find_slow`: the Chromecast answers after 2.5 s and the Apple TV after 1 s.
- `find_partial`: the search runs out of time (its limit is set to 1 s) because a device answers more slowly than that.
- `find_moved`: Living Room does not answer at its saved address. After about 4 s it is searched for, which takes about 2.5 s, then it is found at another address and plays.
- `find_lost`: Living Room is not found anywhere. The cast fails after about 9 s: 6 s without an answer, then a search of about 3 s.
- `plugins`: the Plugins tab with a temporary plugin store. The fake GitHub has a public `octo/hello` and a private `octo/secret-hello`, and the fake sign-in is approved on the third poll. Writing `b`, `broken-relay` or `broken-web` into `head` in the dev state directory moves `octo/hello` to that version: `broken-relay` has a relay half that fails to start, and `broken-web` has a web half whose `setup` raises.
- `plugins_off`: as `plugins`, without a plugin store, so installing is off.

A plugin can add scenarios of its own (see [PLUGINS.md](PLUGINS.md)).

The Chromecast library, `pychromecast` 14.1.1, is pinned in `requirements.in` and compiled with hashes into `requirements.txt`, like `pyatv`.

To regenerate the lock file after editing `requirements.in`:

```sh
uv pip compile requirements.in --universal --python-version 3.12 --generate-hashes -o requirements.txt
```

## Known gaps

- Idle detection is provisional (see the safety rules above).
- The "Starting stream" and "Reconnecting…" screens were measured with Apple's player on a Mac and hls.js in Chrome, not on a real TV. A TV that asks for the playlist less often can freeze for a moment before the reconnecting screen.
- Sessions are kept in memory, so they reset on restart.
- The login limit is global: five wrong passwords in 15 minutes block all logins, including the owner's, for the rest of that window.
- Waking uses Companion `turn_on` and then waits up to 10 s for the TV to report it is on; this is untested on hardware.
- Single user only.
- Pause, resume and the idle check after an AirPlay session ends are untested on hardware. If the Apple TV keeps a media session after its AirPlay session ends, resume is refused as busy until the player is closed.
- Checked on a real Apple TV (saved with `companion_port`, no discovery): AirPlay pairing through `GET /info` and the AirPlay-only Pair again; play with picture and sound; a 30 s relay freeze, which the TV buffered through alone with no heal; a web restart, back to playing 4 s after start; the receiver reporting `notification:playbackBufferEmpty`, `playbackBufferFull` and `playbackState:playing`; and the remote-control channel reporting Playing with the position advancing one per second.
- Verified on a real Apple TV: Back on the remote is a clean close (`airplay=closed close=clean probe=ok`, then `viewer_stopped` and `phase=ended`, twice), and the player stays closed. During a 50 s relay freeze the TV reports `playbackState:loading` until `playbackState:playing` while its remote-control channel keeps saying it is playing, so the stall signal is the receiver's own state.
- A heal has not yet run on the real TV, so the two-heals-within-two-minutes fix and the 30 s grace after a relay freeze are covered by tests with fakes only.
- The 5 s poll, the 20 s stall threshold, the 2 s to 15 s backoff, the 30 s grace before a replay, the 15 s confirmation and the flap bound are first guesses. The Chromecast mapping is read from pychromecast's status fields, not from a device.
- If a TV's `/info` lacks `txtAirPlay`, the top-level keys still give `features`, `model` and `flags`, but not `osvers`, so pyatv opens no remote-control channel and stall detection by position is lost on that TV.
- Project API keys are read only at startup, so a rotation or revocation takes effect after a restart.
- Project API keys have no rate limit. Each key is 256 bits, so guessing one is not practical, but a leaked key works until it is revoked.
- A real move between two TVs has not been tested against hardware.
- Companion pairing of a TV reachable only through `companion_port` (no mDNS) fails, both for a new TV and for Pair again on a TV that already has AirPlay credentials. Companion pairing looks the TV up by its address, finds nothing, and the page says "Can't reach a TV at that address. Check that it is on." Pair again that asks only for the AirPlay PIN works.
- Chromecast support has offline tests only, with fakes. It has not been checked on a real Chromecast.
- Fire TV: shown on a real Fire TV Stick 4K (Fire OS 8, Silk 156): pairing, a cast from the home screen and from sleep, the picture at 1080p, the page reaching Playing (Silk counts decoded frames), two 50-second relay freezes healed without a replay, Home on the remote ending the cast, Stop from the web page, and a web restart during playback (attached in 2 seconds). After sleep, Play/Pause reaches the player page and turns on sound and full screen; Enter does not arrive, and Select arrives as a click.
- Fire TV: if the viewer presses Back and opens another page in Silk before Beamos has read the page's report (normally about 5 seconds, longer while Beamos cannot reach the relay), the Home that follows closes that page.
- Fire TV: if the web app restarts in the moment between closing and reopening the player during a recovery, the cast ends and has to be started again.
- Fire TV: if Silk crashes back to the launcher during a reopen, that looks the same as the viewer pressing Home, so the cast ends.
- Fire TV, assumed until the checklist below is run: that one Home after Back returns to the home screen, that one press of Select pauses or resumes once and not twice (Silk may show its own video controls in full screen), and that no screensaver starts during a long cast.
- Fire TV: Wake Lock needs https, so it is not available on the player page. The playing video is what keeps the TV awake.
- Fire TV: the adb-shell library (the ADB client Beamos uses) had its last release in 2023. Beamos pins it and reads its source for the behaviour it relies on.
- Fire TV: each cast opens a new Silk tab. Silk does not let the page close it, so old tabs stay open in Silk until the viewer closes them.
- Finding TVs: a TV that is off cannot be found, and neither can a Fire TV with ADB Debugging off.
- Roku: a video someone else plays over AirPlay looks the same as the TV's leftover AirPlay screen, so a cast interrupts it.
- Roku: in limited mode, Stop and a move leave the TV on its AirPlay screen, because Home is refused. That screen never closes by itself (watched for 10 minutes), so only a key press on the remote or another cast clears it. The page tells the user after a Stop. Turning on Network access should let Beamos press Home; this is not tested.
- Roku: the position is never reported, so a stall is seen only from the receiver's own loading state, or from a video the TV drops.
- Roku: Beamos has only cast to a simulated Roku. Some behaviour of a real Roku was measured, but a full cast from this code to a real one has not been run.
- Roku: also not verified yet: pausing from the Roku remote, the viewer pressing Home on the remote, a wrong PIN on a real Roku, a long run with sound on, and Network access turned on (both PowerOn and Home).
- Saved TVs follow their address only once their id has been learned: a TV that has not been reached since it was saved is not followed when its address changes.
- Pausing a cast on a Chromecast closes its player, and resume opens it again from the live edge. When a stream ends on its own, or a paused cast expires, Beamos also closes its player on that Chromecast, best effort. This is untested on hardware.
- A Chromecast counts as busy whenever any app other than the idle backdrop is running. A Default Media Receiver left open by another sender, or by Beamos after the web controller itself restarted mid-cast, still counts as busy until it is closed on the TV.
- Playback of a stream whose server does not send the CORS header is untested.
- Companion-only pairing and connection with pyatv 0.18.0 and srptools 1.0.1 worked on a real Apple TV. The idle rule and a full cast were checked there too (see the safety rules); paused media and wake are not yet tested on hardware.
- Both images (the relay and the web controller) must be built from the same commit, as `deploy/README.md` describes, because the Fire TV player page is served by the relay and the Fire TV controls are in the web app.
- An Apple TV saved without AirPlay credentials shows "Needs pairing again before it can play", and Pair again asks only for the AirPlay PIN.

## After deploying: manual checks

Run these on the real hardware after a deploy that changes settings or casting. Each step says what you should see.

1. **Password.** Sign in on a second browser with the current password. In the first browser, open Settings and change the password. Check that the second browser is now signed out: its next request shows the sign-in view. Sign in on the second browser with the new password.
2. **Pair a TV.** In Settings, add a TV with a name and its IPv4 address. The TV shows a 4-digit PIN. Enter it. An Apple TV then shows a second PIN for AirPlay: enter that too. The TV appears in the cast TV list at once. Then start a second pairing and enter a wrong PIN. Expect the error "The TV didn't accept the pairing. Start again." Reload the page and check that the wrong attempt saved nothing.
3. **Move.** Cast a stream to TV A and wait for "Playing on" with TV A's name. Choose Move to TV B. Expect B to play the same stream over AirPlay, A to leave the player and return to its home screen, and the page to show B. Then start something else in another app on TV A, and choose Move to TV A. Expect the page to show a move error, "… is playing something, so nothing was sent to it.", and the stream to keep playing on TV B.
4. **Remove.** Remove the test TV, and check that it leaves the cast TV list. Then start a cast on a TV and try to remove that TV. Expect "That TV is in use. Stop the cast first.", and the TV stays in the list.
5. **Restart.** Run `systemctl --user restart beamos-web`. Sign in with the new password. Check that the password and the paired and removed TVs are as you left them.
6. **Logs.** Run `journalctl --user CONTAINER_NAME=beamos-web --since -1h | grep -c -i -e credentials -e pin`. Expect 0. `pin` also matches words such as "spinning", so a hit is not automatically a leak. Read each matching line. Report any line that shows a PIN, password, credential or token.


## Apple TV over AirPlay: real-device checks

Run these once on a real Apple TV after deploying. You need the TV, its remote, the Beamos page, and a shell on the host. Follow the log with `journalctl --user CONTAINER_NAME=beamos-web -f` in a second terminal; every line named below comes from there. Before starting, play nothing on the TV and keep it awake on its home screen.

1. **The pinned pyatv is in the image.** Run `podman exec beamos-web python -c "import beamos_web.devices.airplay, pyatv.protocols.airplay as a; print(a.AirPlayVideoV2Player.__mro__[1].__name__)"`. Expect `AirPlayVideoV2Player` and no error.
2. **Apple TV saved without AirPlay credentials.** Open Settings. Each such Apple TV shows "Needs pairing again before it can play." Casting to one fails at once with "… needs to be paired again before it can play." (no wait, no spinner on the TV).
3. **Pair both steps.** In Settings choose **Pair again** on one Apple TV. Because it already has control credentials, the panel asks only for the AirPlay PIN: enter the PIN the TV shows. Then remove a second test TV (or use a new address) and add it with **Add Apple TV**: the TV shows a first PIN (PIN 1 of 2), then a second PIN for AirPlay (PIN 2 of 2). Expect "Paired <name>." and no "Needs pairing" line. In the log expect `pairing finished tv=<id>` twice for the new TV and no PIN or credential anywhere.
   - CLI alternative: `podman run --rm -it --userns=keep-id --user "$(id -u):$(id -g)" -v ~/.config/beamos/pairing:/pairing:Z localhost/beamos-web:latest python -m beamos_web pair --id <id> --name "<name>" --host <ip> --file /pairing/tvs.json` asks for the Companion PIN, then the AirPlay PIN.
4. **Cast.** Cast a live stream to that TV. Expect the native player on the TV (no separate app), picture within the usual stream wait, and the page "Playing on <name> · Playing over AirPlay." Log: `tv=<id> airplay=playing`, then `cast tv=<id> phase=playing`. Let it play at least 10 minutes: the picture keeps going and nothing new is logged for that TV.
5. **Stop.** Press **Stop** on the page. Expect the TV to leave the player within a few seconds. Log: `tv=<id> airplay=ended`.
6. **Move.** With two paired TVs, cast to TV A, then **Move** to TV B. Expect B to start playing, then A to leave the player and go home. Log: `airplay=playing` for B, `airplay=ended` for A.
7. **Viewer leaves with the remote.** Cast again, then press Back (or Menu) on the remote until the player closes. Expect: log `tv=<id> airplay=closed close=clean probe=ok`, then `airplay=left`, `cast tv=<id> viewer_stopped` and `phase=ended`; the page says "Stream ended"; the TV does NOT reopen the player. (Verified on a real Apple TV.)
8. **Pull the plug on the session.** Cast again. Then cut the TV off the network briefly: unplug the TV's network cable (or turn off its Wi-Fi) for about 10 seconds and plug it back in. Expect: log `tv=<id> airplay=closed close=<error:…|none> probe=none` (or no line at all until the OS gives up on the connection) and `airplay=dropped`, then within 5 s `cast tv=<id> stall reason=gone`, `heal step=reconnect`, and the page shows "Reconnecting to <name>…"; once the network is back, `phase=playing reconnected` and the picture returns on its own. If the TV stays off the network for more than about 2 minutes, expect `heal result=gave_up`, `phase=failed code=tv_lost`, the page "Lost the connection to <name>…", and the stream stopped.
9. **Restart the web process while playing.** Cast again and wait for the picture. Run `systemctl --user restart beamos-web`. Expect the TV to leave the player within seconds of the old process exiting, then after the new process starts: `heal step=reconnect ...` (the attach step logs only while the TV can't be read yet, `heal step=attach result=unknown`), then `phase=playing reconnected`, and the picture back on the same TV with the same stream (the relay keeps running). The page shows the cast as playing again.
10. **Restart after the stream is gone.** Stop the cast, then restart beamos-web. Expect no reconnect lines and an idle page.
11. **Asleep TV.** Put the TV to sleep and cast to it. Expect it to wake and play as before. Not yet checked on a real TV: what happens when the TV falls asleep during a reconnect (Beamos never wakes it then; it gives up after about 2 minutes with tv_lost).
12. **Logs hold no secrets.** Run `journalctl --user CONTAINER_NAME=beamos-web --since -1h | grep -i -e credentials -e pin -e m3u8`. Read each hit: none may show a PIN, a credential or a playlist URL.

### Playback health: soak and forced stall (Apple TV and Chromecast)

Beamos reads each playing TV every 5 seconds. It calls it a stall when the player reports buffering, or reports playing with a position that has not moved, for 20 seconds while the viewer has not paused. It then heals in steps with a backoff (2, 4, 8, 15, 15 … seconds) and a 2-minute limit on continuous failure, both reset once the picture is confirmed back: it waits for the TV, then sends play again on the open session, then closes and reopens playback. Before every step it checks that the relay still has this cast's stream ready; if not, it ends the cast instead. The page shows "Reconnecting to <TV>…" while it heals. All of it is logged at info level: `monitor=unknown`, `receiver=<names>`, `stall reason=<buffering|no_progress|gone|error> elapsed=<s>`, `heal step=<wait|replay|reconnect|attach> result=<…> elapsed=<s>`, `phase=playing <healed|reconnected|attached>`, `heal result=<stream_gone|gave_up>` (give-up also logs `failing=<s> heals=<n>`), `recovery confirmed`, `reading=<playing|buffering|paused|stopped|gone|error>` whenever the reading changes kind, and for an Apple TV `airplay=closed close=<clean|error:<Class>|none> probe=<ok|none>`. Every `elapsed` is the time in that heal. The 5 s poll, the 20 s threshold and the backoff are first guesses; tune them from these logs.

Run each step once with an Apple TV and once with the Chromecast.

13. **Soak, 20 minutes or more.** Cast a live stream and leave it. Every few minutes, look at the TV and at `journalctl --user CONTAINER_NAME=beamos-web --since -5min | grep 'tv=<id>'`. Expect: picture throughout; no `stall` lines; `receiver=` lines listing what the TV reports (record the names you see: they decide how stalls are detected on that kind of TV); for the Chromecast, `receiver=state:PLAYING`. Any `stall` line while the picture was fine is a false alarm: note the reason and elapsed time. Any visible freeze longer than about 20 s without a `stall` line is a missed stall: note the time.
14. **Forced stall.** While it plays, stop the TV from reaching the relay for 30 seconds, then allow it again. For example, on the host, as root: `nft add table inet beamostest; nft add chain inet beamostest out '{ type filter hook output priority 0; }'; nft add rule inet beamostest out ip daddr <TV ip> tcp sport 18763 drop`, wait 30 s, then `nft delete table inet beamostest`. Expect: the picture freezes once the TV's buffer runs out; `receiver=…playbackState:loading` and `reading=buffering`; about 20 s later `stall reason=buffering`; the page shows "Reconnecting to <TV>…"; `heal step=wait` rounds (no replay) while the relay is blocked and for up to 30 s after; the TV then plays again by itself (`reading=playing`, `phase=playing healed`, no `replay`). Only if it is still loading 30 s after the block is lifted: `heal step=replay result=sent`, then, if needed, `heal step=reconnect`. If the TV recovers by itself before the 20 s threshold, there is no stall line and nothing is replayed: that is correct. Also freeze twice within two minutes (a minute apart): both must heal; neither may give up. This is the two-heals fix, so far covered by tests only.
15. **Pause is not a stall.** Pause with the TV's remote for 60 seconds, then resume. Expect no `stall` line and no replay. (Apple TV: this relies on the TV reporting Paused over the remote-control channel; record what the log shows.)
16. **Chromecast keeps playing without Beamos.** While the Chromecast plays, run `systemctl --user restart beamos-web`. Expect the picture never to stop, then `heal step=attach` and `phase=playing attached` with no `replay` or `reconnect`. Then start something else on the Chromecast from a phone (another app). Expect `viewer_stopped`, the cast ended, and nothing replayed over the other app.
17. **Give-up.** Block the TV as in step 14 but leave the block for 3 minutes. Expect `heal result=gave_up` after about 2 minutes, the page "Lost the connection to <TV>…", and the stream stopped. Lift the block afterwards.
18. **AirPlay without discovery (production: a TV saved with `companion_port`).** On the server whose container can't discover the TV, choose Pair again on that TV. Expect only the AirPlay PIN step ("Enter the AirPlay PIN"), then "Paired <TV>." and no "Needs pairing again" line; the TVs file keeps its `companion_port`. Then cast to it. Expect it to play as in step 4, and steps 5 (Stop), 8 (pull the plug) and 9 (restart) to behave the same. If the page says it can't reach the TV, check that TCP port 7000 on the TV is reachable from the container.

## Fire TV: real-device checks

Earlier runs on a real Fire TV Stick 4K passed pairing, casts from the home screen and from sleep, the relay freeze (step 11), Home (15), Stop (19) and the web restart (21). Sound after sleep (5, 7), Back (16) and Select (18) failed in those runs and have changed since, so run them again. The other steps have not been run. Run them after deploying. You need the TV, its remote, the Beamos page, and a shell on the host. Follow the log with `journalctl --user CONTAINER_NAME=beamos-web -f` in a second terminal. Before starting, play nothing on the TV, keep it on its home screen, and have ADB Debugging on. Each step says what to see on the TV and which log lines to expect. Lines from the cast carry the `cast tv=<id>` prefix; lines from the Fire TV controller carry `tv=<id>`.

1. **Pair, approve with Always allow.** Add the Fire TV in Settings and tick Always allow on the TV's prompt. Expect "Paired <name>." and the TV in the list as a Fire TV. Log: `tv paired tv=<id> protocol=adb`. No key or address in the log.
2. **Pair, allow once.** Remove that TV, then add it again and choose Allow without ticking Always allow. Expect "The TV allowed Beamos only once…" and nothing saved.
3. **Pair, ignore the prompt.** Add the TV and leave the prompt alone. Expect the countdown to run out at 90 seconds with "Nobody chose Allow on the TV in time…", and nothing saved.
4. **Pair with ADB off.** Turn ADB Debugging off, then add the TV by its address. Expect "No Fire TV answered at <address>…" on the address field.
5. **Cast from asleep.** Put the TV to sleep, then cast to it. Expect the screen to wake, the player to open, and the picture to play. Log: `tv=<id> state=… power=off`, then `tv=<id> sound=on` and `cast tv=<id> phase=playing`.
6. **Cast from Home.** With the TV on its home screen, cast. Expect the same result as step 5, without the wake.
7. **Sound and full screen arrive alone, also after sleep.** In steps 5 and 6, press nothing on the remote. Expect sound and full screen within a few seconds in both, and the picture not to pause afterwards. Log: `tv=<id> sound=on`. The page note "Press Play/Pause on the remote for sound and full screen." should not stay on screen.
8. **Page reaches playing.** Cast from Home and watch the page. Expect "Playing on <name>" within 18 seconds, with the picture moving. Log: `cast tv=<id> phase=playing`. If the picture plays but the page never reaches Playing, record the page and the log: movement now depends on the browser's decoded frame count, so this step is the check for that.
9. **Busy with another app.** Start a video in another app on the TV, then cast. Expect the page to say the TV is playing something, and the other app to keep playing. Log: `tv=<id> state=… app=other`, and no `sound=` line.
10. **20-minute soak.** Cast a live stream and leave it. Expect the picture throughout, no `stall` lines, and no screensaver. Every few minutes, run `journalctl --user CONTAINER_NAME=beamos-web --since -5min | grep 'tv=<id>'`, and note any `receiver=` names and `page_recoveries` counts.
11. **50-second relay freeze.** Run `podman pause` on the relay container, wait 50 seconds, then run `podman unpause`. Expect the picture to freeze, the page to show "Reconnecting to <TV>…" or "Buffering…", and the picture to come back. Log: `cast tv=<id> stall …`, `cast tv=<id> heal step=…` lines, and `cast tv=<id> phase=playing healed` or `… reconnected`. Nothing may be replayed while the relay is still frozen.
12. **Home during a reopen.** Cast and wait for the picture. Run `podman pause` on the relay container, wait 50 seconds, then run `podman unpause`. As soon as Silk shows the player page again, before the picture returns, press Home on the remote. Expect the cast to end with "Stream ended", the TV to show its home screen, and no player page to come back, even after 30 seconds. Log: `tv=<id> viewer_left=opening`, then `cast tv=<id> viewer_stopped` and `cast tv=<id> phase=ended`. A `heal step=reconnect` line may also appear; the cast must still not come back.
13. **Stop during a reopen.** Repeat the freeze from step 12. Press Stop on the page while Silk is opening the player page again, before the picture returns. Then repeat once more and press Stop within one second of the page appearing on the TV, which is the case right after the reopen starts. Expect the TV to go to its home screen within a few seconds, with Silk closed, and to stay there for 30 seconds with no player page. Log: `tv=<id> home=sent` and `cast tv=<id> phase=ended`. Neither run may log `viewer_left`, which marks the viewer's own Home. In a third run, run `systemctl --user restart beamos-web` during the reopen instead of pressing Stop. Expect the picture to come back on the same page, with no second player page and no `home=sent`. Log: `cast tv=<id> phase=playing attached` or the reconnect lines.
14. **Stop soon after a web restart.** Cast and wait for the picture. Run `systemctl --user restart beamos-web`, and press Stop on the page within 5 seconds of the restart finishing. Expect the TV to return to its home screen within a few seconds. Log: `tv=<id> home=sent`. Compare step 21, where nothing is pressed and the picture stays on.
15. **Home.** Press Home on the remote during a cast. Expect the player page to close, the TV to show its home screen, and the page to say "Stream ended". Log: `cast tv=<id> viewer_stopped` and `cast tv=<id> phase=ended`. The player must not reopen.
16. **Back.** Cast again, then press Back once. Expect full screen to end, the page to say "Returning to the home screen…", and the TV to be on its home screen within about 10 seconds, with the web page saying "Stream ended". Log: `cast tv=<id> viewer_stopped`, `cast tv=<id> phase=ended` and one `tv=<id> home=sent`. Then cast again right away: the new player must stay open.
17. **Another app.** Cast again, then open another app from the home screen. Expect the cast to end with "Stream ended", and nothing sent over the other app. Log: `cast tv=<id> viewer_stopped`.
18. **Pause and resume with the remote.** Do this twice: once for a cast from the home screen, once for a cast from sleep. When the sound is on, press Select, wait 60 seconds, and press Select again; then do the same with the Play/Pause key. Expect each press to act once: the picture stops, then restarts, with no `stall` line and no replay. Log: `cast tv=<id> reading=paused`, then `reading=playing`.
19. **Stop from the page.** Cast again, then press Stop on the page. Expect the TV to return to its home screen within a few seconds. Log: `tv=<id> home=sent`.
20. **Move between kinds.** Cast to the Fire TV, move to a Chromecast or Apple TV, then move back. Expect the Fire TV to go home after the first move, and the cast to play again on the second. Log: `tv=<id> home=sent` for the Fire TV.
21. **Web restart while playing.** Cast again and wait for the picture. Run `systemctl --user restart beamos-web`. Expect the picture never to stop, then `cast tv=<id> phase=playing attached` with no `replay` and no `reconnect`.
22. **Fire TV restart while playing.** Cast again and wait for the picture. Restart the Fire TV. Expect the cast to end with "Stream ended" once the TV is back on its home screen, and nothing replayed. Until the TV answers ADB again the log shows `cast tv=<id> monitor=unknown`. This expected result follows from the rules above; it is not yet observed.
23. **Revoked key.** On the TV, open Developer Options and revoke USB debugging authorizations. Cast to the TV. Expect "… needs to be paired again before it can play." and nothing woken or launched. Then open Settings: its row shows "Needs pairing again" after that refused attempt.
24. **Logs hold no secrets.** Run `journalctl --user CONTAINER_NAME=beamos-web --since -1h | grep -i -e m3u8 -e '/player' -e 'PRIVATE KEY'`, and the same for the relay container. Expect no hits. Read any hit: none may show a playlist URL, a player address, a token or a key.

## Roku: real-device checks

Run these after deploying, with the Roku on, its remote to hand, the Beamos page and a shell on the host. Follow the log with `journalctl --user CONTAINER_NAME=beamos-web -f` in a second terminal. Before starting, play nothing on the TV and keep it on its home screen. Steps 6 and 7 change the Roku's Network access setting under Settings › System › Advanced system settings › Control by mobile apps.

A full cast from this code to a real Roku has not been run, so every step below that casts is still to be checked, including those not marked "Not yet verified". The behaviour and times they expect come from measurements on a real Roku and from tests against a simulated one.

1. **Pair.** Add the Roku in Settings and enter the PIN the TV shows. Expect "Paired <name>." and the TV in the list as a Roku. Log: `tv paired tv=<id> protocol=roku`.
2. **Wrong PIN.** Start a pairing and enter a wrong PIN. Expect "The TV didn't accept the pairing. Start again." and nothing saved. Not yet verified on a Roku.
3. **Cast from home.** Cast with the TV on its home screen. Expect "Playing on <name>", with the picture and sound on the TV. Log: `cast tv=<id> phase=playing`.
4. **Cast from HDMI.** Switch the TV to an HDMI input, then cast. Expect the TV to leave the input and show the picture within about 3 seconds.
5. **Cast over another app.** Start a video in another app on the TV, then cast. Expect the page to say the TV is playing something, and the other app to keep playing.
6. **Cast from standby, Network access limited.** Put the TV to standby with Network access limited (the default), then cast. Expect the TV to wake from the AirPlay launch and play within about 15 seconds, with no key press. If the page says the TV didn't wake up (`tv_wake_refused`), record the log and the TV's screen.
7. **Cast from standby, Network access allowed.** Allow Network access on the Roku, put it to standby, then cast. Expect it to wake and play. Not yet verified: record the PowerOn lines in the log.
8. **Stop, Network access allowed.** With Network access allowed, cast, then press Stop on the page. Expect the TV to leave the player and return to its home screen within a few seconds, and the page to show no sentence about the AirPlay screen. Not yet verified. Log: `tv=<id> airplay=ended`.
9. **Stop, Network access limited.** Cast with Network access limited, then press Stop. Expect the TV to leave the player and stay on its AirPlay screen, because Home is refused. This is expected, not a failure. A few seconds after the Stop the page says "<TV> stays on its AirPlay screen until you press Home on its remote." Press Home on the remote to clear it.
10. **40-second relay freeze.** Run `podman pause` on the relay container, wait 40 seconds, then run `podman unpause`. Expect the picture to freeze and the page to show "Reconnecting to <TV>…". About 15 seconds into the freeze the TV drops the video itself. Beamos replays it at once once the relay is healthy, and the picture and sound return within about 2 seconds of the replay. Nothing is replayed while the relay is paused. Log: `cast tv=<id> stall …`, then `phase=playing healed` or `reconnected`.
11. **Back.** Cast, then press Back once. Expect the cast to end as "Stream ended", with nothing replayed. Measured on a real Roku, but not in a cast from this code: the TV reports stopped and closes cleanly. Log: `airplay=left`, then `cast tv=<id> viewer_stopped`.
12. **Home.** Cast, then press Home on the remote. Expect the same as step 11. Not yet verified. Record the log and the TV's screen.
13. **Pause from the remote.** Not yet verified. Pause with the Roku remote for 60 seconds, then resume. Expect no `stall` line and no replay. Log: `cast tv=<id> reading=paused`, then `reading=playing`.
14. **Long run with sound.** Not yet verified. Cast a live stream with sound on and leave it for 20 minutes or more. Expect the picture and sound throughout, and no `stall` line. Every few minutes, run `journalctl --user CONTAINER_NAME=beamos-web --since -5min | grep 'tv=<id>'`.
15. **Move both ways.** With an Apple TV and the Roku both saved, cast to the Roku, move to the Apple TV, then move back. Expect each TV to play in turn. In limited mode the Roku stays on its AirPlay screen after it is moved away from, because Home is refused.
16. **Web restart while playing.** Cast, wait for the picture, then run `systemctl --user restart beamos-web`. Expect the picture to come back on the same TV, and the page to show the cast as playing again. Log: `phase=playing attached` or `reconnected`.
17. **Changed address.** Change the Roku's address on the router, then cast to it. Expect "Looking for <TV>…", then "Playing on <TV>", the status "Found <TV> at a new address.", and `tv=<id> address=updated`. This needs the Roku to have been reached since it was saved (see [Saved TVs follow their address](#saved-tvs-follow-their-address)).

## Finding TVs: real-device checks

Run these after deploying, with the TVs on, and watch the log in a second terminal with `journalctl --user CONTAINER_NAME=beamos-web -f`. Print only key names from the state directory, never values: `jq 'keys' tv-ids.json` in the state directory.

1. **Search lists the TVs.** Choose Add TV with the TVs on the network. Expect the Apple TV, the Chromecast and the Fire TV (with ADB Debugging on) listed within 20 seconds, and no other kind of device listed.
2. **Saved TVs show Added.** Expect each saved TV in the results to show "Added", not "Add".
3. **Add one of each kind from a result.** Expect each to open its own panel with the name filled in and no address field, and to finish as it does when typed by hand.
4. **A TV that is off is not listed.** Turn one off, search, and expect it not to be listed.
5. **Add and remove a network.** Add a network by an address on it, expect the search to start, then remove it and expect the list to shrink.
6. **Cast once to each saved TV.** Then run `jq 'keys' tv-ids.json` and expect one key per saved TV.
7. **A changed address.** Change one TV's DHCP address on the router, cast to that TV, and expect "Looking for <TV>…", then "Playing on <TV>", the status line "Found <TV> at a new address." and the log line `tv=<id> address=updated`. No approval prompt may appear on any other Android device.
8. **A TV that is switched off.** Cast to it and expect the failure. The search adds at most 12 seconds to it. A second try within a minute is not slower.
9. **Stop during the search.** Start a cast to a TV that has moved, press Stop while it is looking, and expect the cast to be stopped with nothing playing.
10. **Cost.** Compare the router's load during a search with the limits above (20 seconds, at most 128 connections at once) before you rely on it.

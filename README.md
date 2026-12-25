<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="brand/derived/beamos-logo-dark-bg-transparent.svg">
    <img src="brand/derived/beamos-logo-light-bg.svg" alt="Beamos" width="280" height="280">
  </picture>
</h1>

Beamos is a self-hosted relay and web page that play a live web stream on the TV you choose. The relay turns the stream into one HLS playlist on your own network. The web page lets you choose the TV, starts the playlist on it and controls the cast.

## What it does

- You paste a page or `.m3u8` link and choose a TV. A plugin can also add a source to choose from.
- You can also watch on the phone or computer you are using, in the browser, while a TV plays something else.
- You can move a running cast to another TV, or stop it.
- It watches playback and reconnects after a stall or a lost connection.
- It finds the TVs on your network.
- It does not start a cast on a TV that it sees playing something else.
- It has a JSON API with keys for your own projects, under `/api/v1`. See [web/README.md](web/README.md), [web/openapi.yaml](web/openapi.yaml) and the example client in [web/examples/go-client](web/examples/go-client).
- It comes with a Home Assistant package. See [home-assistant/README.md](home-assistant/README.md).

It does not bypass DRM, logins or paywalls.

## Supported TVs

| TV | How it plays | How it is added |
| --- | --- | --- |
| Apple TV | AirPlay | Paired with two PINs |
| Roku | AirPlay | Paired with one PIN |
| Chromecast and Google TV | Google's Default Media Receiver | By address or search, no pairing |
| Fire TV | Its Silk browser, from a small player page the relay serves | ADB Debugging on, approved on the TV, no PIN |

The Apple TV and Fire TV are partly checked on real devices. For the Roku, some behaviour of a real one was measured, but Beamos itself has only cast to a simulated Roku: a full cast from this code to a real one has not been run. The Chromecast is covered by offline tests only. See the [known gaps](web/README.md#known-gaps) for what has and has not been checked.

## How it fits together

The browser talks to the web controller (Python, port 18764). The web controller checks the TV and asks the relay (Node.js, port 18763) to start the stream. When the stream is ready, the web controller starts it on the TV, and the TV fetches the playlist from the relay directly. The browser never sees the playlist link. For a stream you watch in the browser, the web controller passes the video on from the relay.

```text
browser -> web controller (Python, port 18764) -> relay (Node.js, port 18763)
                          |                                 ^
                          | starts playback                 | fetches the playlist
                          v                                 |
                          TV -------------------------------+
```

## Quick start

### Try the page without a TV

This runs the web page against fake TVs and a fake relay. From the repository root:

```sh
cd web
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt
.venv/bin/python -m tests.devserver --scenario success --port 18764
```

It prints the address and password to open. The fake TVs and the other scenarios are listed in [web/README.md](web/README.md#development-and-tests).

### Run it with Docker Compose

The published images run under Docker Compose. You need a Linux host with Docker Engine 28 or newer and Docker Compose 2.38 or newer (the oldest version tested). Docker Desktop is not supported: it hides the TVs' own addresses, so the relay's firewall drops them. You do not need a checkout.

1. Make a directory and download the files into it:

   ```sh
   mkdir beamos && cd beamos
   curl -fsSLO https://raw.githubusercontent.com/bobbyrc/beamos/main/deploy/compose/compose.yaml
   curl -fsSLO https://raw.githubusercontent.com/bobbyrc/beamos/main/deploy/compose/seccomp.json
   curl -fsSL https://raw.githubusercontent.com/bobbyrc/beamos/main/deploy/compose/env.example -o .env
   ```

2. Edit `.env`:
   - `BEAMOS_LAN_IP` is this host's own fixed LAN IPv4 address. The TVs fetch the video from `http://<that address>:18763`, so do not use `127.0.0.1` or a container address.
   - `BEAMOS_WEB_ORIGIN` is the `https://` address you will open in the browser. Your own TLS proxy on this host serves it and forwards to `http://127.0.0.1:18764`. Sign-in needs HTTPS.
   - `BEAMOS_VERSION` is `latest` for the last published release, or `edge` for the newest `main`. Use `edge` if there is no release yet.

3. Run the setup once:

   ```sh
   docker compose run --rm setup
   ```

   It asks for the first TV and a password, and makes the relay token. Nothing has a default password or token. An Apple TV is paired right there with two PINs. A Fire TV or Roku is paired afterwards in Settings.

4. **Without a plugin the relay accepts no link at all unless `BEAMOS_PUBLIC_HTTPS=1` is set**, and that setting needs the isolation described in [Residual risks and isolation requirements](docs/relay.md#residual-risks-and-isolation-requirements). Read that section before you set it. `compose.yaml` sets up that isolation. Check it on your own network as that section says. To enable it, set `BEAMOS_PUBLIC_HTTPS=1` in `.env` and run `docker compose up -d` again.

5. Start Beamos and wait until it is healthy:

   ```sh
   docker compose up -d --wait
   ```

   Then open the `https://` address from step 2.

On Docker, a file on the plugin and settings volumes can be executed directly, which the Podman setup blocks, so an installed plugin could run a native program or `.node` module from there. Plugin code is not sandboxed on either setup. See [deploy/README.md section 13](deploy/README.md#13-docker-compose) for all the differences, updating, and Podman Compose.

### Run it with Podman and systemd

[deploy/README.md](deploy/README.md) describes rootless Podman under systemd user units. It uses the same published images, and building from source is described there too.

## Plugins

A plugin adds support for a source to the relay, and can add to the web page. In general a plugin can:

- accept links of its own,
- find the stream on the page it opens,
- add a source to choose from on the page,
- add extra API routes.

You can install a plugin from the **Plugins** tab of the web page by pasting its GitHub link, or layer it into an image. Anyone who is signed in can install code on the server, without entering the password again. Use a strong password, do not leave a signed-in browser open to others, and install only code you have read.

A plugin is code you run with full rights. It is not sandboxed. See [PLUGINS.md](PLUGINS.md) for the relay side and [web/PLUGINS.md](web/PLUGINS.md) for the web side. None ships with the project.

## Security

Beamos is meant for a trusted home network, behind your own TLS proxy. It has one user and one password. The playlist link is the only secret for the video: anyone on the network who has it can watch the stream. Do not expose Beamos to the internet. For the details, read the security sections of [web/README.md](web/README.md#security-model) and [deploy/README.md](deploy/README.md#2-security-model).

## Tests

For the relay:

```sh
npm ci && npx playwright install chromium && npm test
```

For the web controller, from the repository root:

```sh
cd web
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt
.venv/bin/python -m unittest discover -s tests -t .
cd ..
```

The browser page test runs from the repository root, and needs the same Chromium as the relay tests:

```sh
node --test web/tests/page.test.cjs
```

## Documentation

| Document | Contents |
| --- | --- |
| [docs/relay.md](docs/relay.md) | Relay reference: variables, API, playlist, lifecycle, sources, network protections, isolation requirements |
| [web/README.md](web/README.md) | Web controller: configuration, TVs, pairing, security model, tests, known gaps |
| [deploy/README.md](deploy/README.md) | Installing, updating and rolling back both containers on rootless Podman, and on Docker Compose (section 13) |
| [PLUGINS.md](PLUGINS.md) | Relay plugin contract: accepted links, stream discovery, API routes |
| [web/PLUGINS.md](web/PLUGINS.md) | Web plugin contract: server routes, page scripts, source choices |
| [web/DEVICES.md](web/DEVICES.md) | How a TV kind is found, paired and played, and what a new kind needs |
| [web/SPEC.md](web/SPEC.md) | Web controller specification: cast phases, rules and error codes |
| [web/DESIGN.md](web/DESIGN.md) | Why the web page looks and behaves as it does |
| [brand/README.md](brand/README.md) | Logo files, colours and fonts |
| [web/openapi.yaml](web/openapi.yaml) | OpenAPI description of the project API under `/api/v1` |
| [home-assistant/README.md](home-assistant/README.md) | Home Assistant package: a script that starts a cast and plays it |

## Licence

Beamos is under the MIT licence ([LICENSE](LICENSE)). Third-party files in the repository keep their own licences. Montserrat and Inter are under the SIL Open Font License 1.1 ([montserrat-OFL.txt](web/beamos_web/static/montserrat-OFL.txt), [inter-OFL.txt](web/beamos_web/static/inter-OFL.txt)). [deploy/compose/seccomp.json](deploy/compose/seccomp.json), based on Docker's default profile, is under Apache-2.0 ([seccomp.LICENSE](deploy/compose/seccomp.LICENSE)). [hls.js](https://github.com/video-dev/hls.js), which plays video in the browser, is under Apache-2.0 ([hls.light-LICENSE.txt](web/beamos_web/static/hls.light-LICENSE.txt)). The Apple, Google, Roku and Amazon logos on the web page are paths from [Simple Icons](https://simpleicons.org), under CC0 1.0. The logos are trademarks of their owners. Beamos uses them only to name the kind of TV, and their owners do not endorse it. The images also contain third-party software under its own licences.

# Beamos on rootless Podman

## 1. What this is

This directory packages two containers as rootless Podman containers on a Linux host. Each runs under its own systemd user unit. No root daemon is involved after setup. Docker Compose is section 13.

The images are published as `ghcr.io/bobbyrc/beamos` and `ghcr.io/bobbyrc/beamos-web`, for linux/amd64 and linux/arm64. Each version has the same tags from the same commit: `X.Y.Z` for a release, `latest` for the last published release (a patch to an older version moves it too) and `edge` for the newest `main`. The units run them under the local names `localhost/beamos` and `localhost/beamos-web`, which section 4 sets up. You can build them from this repo instead.

- **Relay** (`beamos.service`, image `localhost/beamos:latest`): the Beamos HLS relay (`service.cjs`). It listens on port 18763. It is published as `ghcr.io/bobbyrc/beamos`, or built from this repo's `Containerfile`.
- **Web controller** (`beamos-web.service`, image `localhost/beamos-web:latest`): the web controller. It is published as `ghcr.io/bobbyrc/beamos-web`, or built from this repo's `web/` directory, which has its own Containerfile. It listens on port 18764, published only on `127.0.0.1`. A private TLS proxy that you already run fronts it. The proxy is a prerequisite and is not configured here. Do not change what already listens on port 443, or the proxy configuration.

## 2. Security model

- **Relay image:** based on `node:24-bookworm-slim`. It bundles Playwright 1.66's headless Chromium shell at `/opt/ms-playwright`. The app lives in `/app`, which is read-only. The runtime user is uid 10001.
- **Relay entrypoint:** `deploy/entrypoint.sh` starts as container root. In rootless Podman, container root is your own unprivileged host user. It installs an nftables policy in the container's private network namespace, then runs the service with `setpriv` as uid 10001, with every capability dropped, an empty bounding set and `no_new_privs`. The service and Chromium cannot change the firewall.
- **Relay outbound:** only TCP 443 to public IPv4, plus DNS (UDP and TCP 53) to the container's own resolvers. Everything else is rejected: loopback (including the service's own port), the container's own and gateway addresses, private, CGNAT, link-local (cloud metadata at 169.254.169.254), reserved and multicast IPv4 ranges, `BEAMOS_EGRESS_DENY` entries, and all IPv6. The rules match destination IPs, so a DNS answer or HTTP redirect that points at a private address is blocked too. This applies to Node and Chromium alike.
- **Relay inbound (firewall, layer 1):** new TCP connections to port 18763 are accepted in one of two modes, chosen by `BEAMOS_ALLOWED_CLIENTS` in the env file. Unset or empty: any private IPv4 address (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16). TVs change address, and editing an address list for every TV is more trouble than it is worth. Set: only the listed IPv4 addresses (Home Assistant, the web controller if it calls the API from its own address, and any device you choose). Everything else is dropped. In both modes, connections from the container's own address and its gateway are dropped first. Host-local connections arrive as the gateway through slirp4netns and pasta, so admitting it would admit every local process on the host. With the list unset, the IPv4 address in `BEAMOS_BASE_URL` is dropped too, because on Docker a program on the host arrives with that address.
- **Bridge networks:** on a host that uses a Podman bridge network instead of the shipped slirp4netns or pasta modes, other containers on that bridge have private addresses. In the unset mode they would be admitted, so set `BEAMOS_ALLOWED_CLIENTS` there.
- **Relay fail closed:** when `BEAMOS_ALLOWED_CLIENTS` is set, the container exits before the service starts if it holds an invalid address, or lists a loopback, link-local, multicast, or the container's own or gateway address (exit 64). It also exits if no IPv4 resolver is found (65), if the token file is present but unreadable (66), or if nft fails (70). An unset variable is not an error. systemd retries every 10 seconds.
- **What protects a stream:** the authenticated API (`/streams`, `/clients`, `/plugins` and plugin routes) needs the bearer token. The video itself (`/<64 hex>/live.m3u8` and its `.ts` segments) needs no token. The unguessable 64-hex path is new for each stream, and it is the only secret for that video. The network layers in this section and the next limit who can reach it. Playlist and segment responses send `access-control-allow-origin: *`, because the Chromecast receiver fetches them cross-origin. API responses do not send it.
- **Allowed devices list (layer 2, Settings):** the web Settings page can hold a list of addresses allowed to fetch video. It is off by default. When it is on, the relay itself answers 403 to any playlist or segment request from an address that is not on the list. Saved TVs of both kinds are always included automatically. The web controller saves the list as `clients.json` in the state volume (mode 0600, beside the password hash and TV list) and pushes it to the relay over the authenticated API (`PUT /clients`). The relay holds the list in memory only and forgets it on restart. The web controller puts it back before handing any playlist to a TV. If the list is on but cannot be applied, it refuses to start a cast (`clients_not_applied`). API routes are never restricted by this list, so Home Assistant cannot be locked out by a Settings change. When the list is off, the relay serves video to anyone who has the link and gets through the firewall.
- **Relay capabilities granted:** NET_ADMIN, SETUID, SETGID and SETPCAP (to install the firewall and drop privileges), SYS_CHROOT, which only lets Podman's seccomp profile allow the chroot that Chromium's sandbox performs inside its own user namespace, CHOWN, which prepares the control-socket directory `/run/beamos` (section 9), and KILL, which lets the container's init process, running as root, pass the stop signal on to the service, running as uid 10001. Without KILL every stop takes 10 seconds and ends in SIGKILL. The entrypoint drops all of them before node starts. There is no privileged mode and no host networking.
- **Where a stop is still forced:** with rootful Podman on Ubuntu 24.04 (seen with Podman 4.9.3 and crun 1.14.1), every stop of the relay takes 10 seconds and ends in SIGKILL, also with KILL. Ubuntu's AppArmor profile for crun and `no-new-privileges` together give the container a combined label, and Podman's own profile does not allow signals between processes with that label, so the kernel denies the init process's signal (`apparmor="DENIED" operation="signal"` in the kernel log). Rootless Podman, which the units use, is not affected. Do not turn AppArmor off for this: a forced stop only costs the 10 seconds.
- **Relay hardening:** read-only root filesystem, 256 MiB tmpfs at `/tmp`, 256 MiB `/dev/shm`, `--init`, `no-new-privileges`, 3 GiB memory with no swap (room for two streams at once, each with a browser), 2 CPUs, 512 PIDs, logs to journald.
- **Web controller:** runs as uid 10001 with all capabilities dropped, a read-only root filesystem, `no-new-privileges`, and 512 MiB memory. It publishes 18764 on `127.0.0.1` only, and mounts the `beamos-control` volume read-only. It opens no other ports.
- **Saved settings:** the named volume `beamos-web-state` is mounted at `/var/lib/beamos-web`. It holds the password hash, the TV list (including the TV credentials) and the allowed devices list (`clients.json`). The directory is 0700 and the files are 0600, all owned by uid 10001. On first start the web controller seeds them from the two secrets. The browser settings page writes them. The GitHub sign-in for private plugin repositories is saved there too. The rest of the container stays read-only.
- **Plugin store:** the named volume `beamos-plugins` is mounted at `/var/lib/beamos-plugins`, read-write in the web container and read-only in the relay, always with `nosuid,nodev,noexec`. It is owned by uid 10001, mode 0700. Both images carry the empty directory, so whichever container starts first gives the volume that owner. Only the web program writes to it: `installed/` (the installed plugins), `.staging/`, `.previous/` and `plugins.json` (the web program's record, which the relay does not read). `noexec` means a plugin cannot run a program or load a native `.node` module from the volume. The volume holds plugin code, which may come from private repositories, so keep any copy of it private. A plugin is code and is not sandboxed. A relay half runs in the relay and can read the relay token. A web half runs in the web program and can read the relay token, the saved TV credentials, the password hash and the GitHub sign-in. Anyone who is signed in can install code, so use a strong password, do not leave a signed-in browser open to others, and install only code you have read.
- **Secrets:** three Podman secrets are mounted as 0400 files, never as environment variables. Podman 3.4 shows `type=env` secret values in `podman inspect`, so env-type secrets are not used. The relay reads `beamos-token` as root and only then drops privileges. The web controller reads `beamos-token`, `beamos-web-password-hash` and `beamos-tvs` as uid 10001. Section 6 covers rotation.
- **Token:** Podman secret `beamos-token`, mounted as a root-only 0400 file for the relay and as a uid 10001 0400 file for the web controller.
- **Public HTTPS mode is off:** the shipped unit does not set `BEAMOS_PUBLIC_HTTPS`, so the service stays in its restricted source mode. Enable it only after the verification in section 10 passes on the target host. To enable it, add `--env=BEAMOS_PUBLIC_HTTPS=1` to the unit.

## 3. Host requirements

Tested target: Ubuntu 22.04, Podman 3.4.4, kernel 5.19, cgroup v2.

1. Rootless Podman 3.4 or newer with `slirp4netns`, `fuse-overlayfs`, `uidmap`, and subuid/subgid entries for your user.
2. systemd user lingering, so your user services run at boot without a login. This needs no reboot:
   ```sh
   loginctl enable-linger "$USER"
   ```
3. nf_tables support. The conntrack and reject expressions load on demand (verified on the target).
4. A fixed LAN IPv4 address for the host, for example a DHCP reservation.
5. **Blocker, needs root once:** the user systemd manager must delegate the `cpu` cgroup controller. Without it, `--cpus` fails with "the requested cgroup controller `cpu` is not available". Ubuntu 22.04 delegates only memory and pids by default. Add a drop-in for the service account only, not for every user. Run this as the account that runs Beamos, and stop if the file already exists, so you do not overwrite someone else's settings:
   ```sh
   U=$(id -u)
   F=/etc/systemd/system/user@$U.service.d/90-beamos-cpu.conf
   if sudo test -e "$F"; then
     echo "$F exists; inspect it, do not overwrite"
   else
     sudo mkdir -p "/etc/systemd/system/user@$U.service.d"
     printf '[Service]\nDelegate=cpu memory pids\n' | sudo tee "$F" >/dev/null
     sudo systemctl daemon-reload
   fi
   ```
   Check it after the reload:
   ```sh
   cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers
   ```
   The output must include `cpu`. On Ubuntu 22.04 with Podman 3.4.4 it appears after `daemon-reload` alone. Rootless `--cpus=1` then gives a container `cpu.max` of `100000 100000`, and `--cpus=2` gives `200000 100000`. Only if `cpu` is still missing, plan a restart of that user's manager (`sudo systemctl restart user@$U.service`, which stops all of that user's services) or a reboot.
6. Podman 5 or newer: set `BEAMOS_PODMAN_NETWORK=pasta` in the relay env file, and `BEAMOS_WEB_PODMAN_NETWORK=pasta` in the web env file. Newer Podman removed slirp4netns.
7. A checkout of this repo, only to get the files in `deploy/` or to build the images (section 4). The published web image runs the `hash-password` and `pair` commands.

## 4. Install

### Relay

1. Get the image. Pull the published one, and give it the local name the units use:
   ```sh
   podman pull ghcr.io/bobbyrc/beamos:<version>
   podman tag ghcr.io/bobbyrc/beamos:<version> localhost/beamos:latest
   ```
   Or build it from source. On a build machine, from a checkout of this repo:
   ```sh
   podman build --platform linux/amd64 -t localhost/beamos:$(git rev-parse --short HEAD) .
   ```
   Copy the built image to the host:
   ```sh
   podman save localhost/beamos:<tag> | ssh <host> podman load
   ```
   Or clone the repo on the host and run the same build command there.
   Optional, amd64 only: to run Google Chrome stable instead of the bundled Chromium, layer `Containerfile.chrome` on that image. It downloads one pinned Chrome package, checks its SHA256 and sets `BEAMOS_BROWSER_CHANNEL=chrome`. This variant is not published, because Google Chrome is presumed not redistributable, so you build it locally. The base can be the published image (`BASE_IMAGE=ghcr.io/bobbyrc/beamos:<version>`) or a locally built one. Use its tag in place of `<tag>` below:
   ```sh
   podman build --platform linux/amd64 -f Containerfile.chrome --build-arg BASE_IMAGE=ghcr.io/bobbyrc/beamos:<version> -t localhost/beamos:<tag>-chrome .
   ```
   Verify it with `EXPECT_CHROME_VERSION=159.0.8154.112` (section 10). The Chrome variant is amd64 only. It also carries Playwright's own Firefox, as a second browser a plugin may use, because a plugin cannot install programs itself. That makes the image larger. The default image has no Firefox.

   **Optional: add a plugin.** Site support is not in this image. The simplest way is the **Plugins** tab of the web page: paste the plugin's GitHub link, check the exact commit it shows, and choose Install. No image rebuild or container restart is needed. Read [PLUGINS.md](../PLUGINS.md) first: a plugin is code you run with the full rights of the programs that load it, and it is not sandboxed. Anyone who is signed in can install one, so do not leave a signed-in browser open to others. Install only code you have read.

   To layer it into an image instead, a plugin is a directory `plugins/<name>` with a relay half (`relay.cjs` and `relay/`), a web half, or both. Layer the relay half on the image built above, from a checkout of the plugin:
   ```sh
   podman build --platform linux/amd64 -f plugins/<name>/Containerfile.relay --build-arg BASE_IMAGE=localhost/beamos:<tag> -t localhost/beamos:<tag>-<name> plugins/<name>
   ```
   Then tag the result as `latest` in place of the base image, and copy it to the host as in this step. The base can also be the published image, `BASE_IMAGE=ghcr.io/bobbyrc/beamos:<version>`. The web half is built the same way from `plugins/<name>/Containerfile.web`, on the web image (see the web controller section). Without a plugin the relay accepts nothing in the shipped config, because `BEAMOS_PUBLIC_HTTPS` is off.
2. If you built the image, tag it on the host as latest. A pulled image is already tagged in step 1:
   ```sh
   podman tag localhost/beamos:<tag> localhost/beamos:latest
   ```
3. Create the config directory and the relay env file:
   ```sh
   mkdir -p ~/.config/beamos && chmod 700 ~/.config/beamos
   cp deploy/beamos.env.example ~/.config/beamos/beamos.env
   chmod 600 ~/.config/beamos/beamos.env
   ```
   Edit `beamos.env`. Set `BEAMOS_LAN_IP` to the host's address. `BEAMOS_ALLOWED_CLIENTS` is optional. Leave it empty or remove it to accept any private IPv4 address, which suits TVs that change address. Set it to a comma-separated list of addresses, such as Home Assistant's, to accept only those. Do not list the container's own or gateway address (see section 9).
4. Create the token. Write it to a private file, then load that file into a Podman secret. The file holds the token and nothing else:
   ```sh
   umask 077; printf %s "$(openssl rand -hex 32)" > ~/.config/beamos/token
   podman secret create beamos-token ~/.config/beamos/token
   ```
   Give the same token to Home Assistant. That configuration lives outside this repo.
5. Install and start the relay unit:
   ```sh
   mkdir -p ~/.config/systemd/user
   install -m 644 deploy/beamos.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now beamos.service
   ```
6. Check it:
   ```sh
   systemctl --user status beamos
   journalctl --user -u beamos
   journalctl --user CONTAINER_NAME=beamos
   ```
   From the Home Assistant host, with `TOKEN` set to the token value:
   ```sh
   curl -sS -H "Authorization: Bearer $TOKEN" http://192.0.2.10:18763/streams/current
   ```
   It must return `{"state":"idle","error":null}`.
   With `BEAMOS_ALLOWED_CLIENTS` set, a device that is NOT in the allow list must time out on the same command. Unset, any private address gets through, so the check applies only in set mode. This is the check that confirms source addresses are preserved. If the allowed device is refused, or an unlisted device gets through, stop and fix it before relying on the relay.

### Web controller

The relay must be installed first. The web controller's socket comes from the relay (section 9).

1. Get the web image the same way as the relay image. Pull the published one, and give it the local name the units use:
   ```sh
   podman pull ghcr.io/bobbyrc/beamos-web:<version>
   podman tag ghcr.io/bobbyrc/beamos-web:<version> localhost/beamos-web:latest
   ```
   Or build it from this repo's `web/` directory, which has its own Containerfile. Run this on the build machine:
   ```sh
   cd web
   podman build --platform linux/amd64 -t localhost/beamos-web:$(git rev-parse --short HEAD) .
   ```
   Copy the built image to the host the same way as the relay image, then tag it as latest:
   ```sh
   podman save localhost/beamos-web:<tag> | ssh <host> podman load
   podman tag localhost/beamos-web:<tag> localhost/beamos-web:latest
   ```
   If a plugin has a web half, layer `plugins/<name>/Containerfile.web` on this image in the same way, with `--build-arg BASE_IMAGE=localhost/beamos-web:<tag>`, and tag that result as `latest` in place of the base. See [PLUGINS.md](../PLUGINS.md) for the trust note.
2. Create the password hash secret. Run the hash command from the image, `podman run --rm -it --user 10001:10001 localhost/beamos-web:latest python -m beamos_web hash-password`, and write its output with an editor to a mode-600 file on the host, `~/.config/beamos/password-hash`. Then load it:
   ```sh
   chmod 600 ~/.config/beamos/password-hash
   podman secret create beamos-web-password-hash ~/.config/beamos/password-hash
   ```
   Once the `beamos-web-state` volume exists, the saved password hash in it wins over this secret. Changing the secret has no effect until you go back to the secrets (see "Go back to the secrets" in section 6).
3. Create the TV credential secret. Run the `pair` command, which writes `tvs.json`. Copy that file to `~/.config/beamos/tvs.json`, then load it:
   ```sh
   chmod 600 ~/.config/beamos/tvs.json
   podman secret create beamos-tvs ~/.config/beamos/tvs.json
   ```
4. Copy the web env file and check it. It holds the origin, the network and the three secret names, which are the defaults:
   ```sh
   cp deploy/beamos-web.env.example ~/.config/beamos/beamos-web.env
   chmod 600 ~/.config/beamos/beamos-web.env
   ```
   Edit `beamos-web.env` to set `BEAMOS_WEB_ORIGIN` to the https origin your proxy serves.
5. Install and start both units. The web unit starts after the relay:
   ```sh
   install -m 644 deploy/beamos-web.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now beamos.service beamos-web.service
   ```
   The web unit has `Wants=` and `After=beamos.service`. The relay creates the control socket that the web controller uses. Until the socket exists, the web page shows "Can't reach the Beamos service". This is expected and clears once the relay is up.
   The first start also creates the `beamos-web-state` volume automatically, and seeds it from the password hash and TV secrets. Later changes made in the browser are saved there (section 2, "Saved settings").
6. Check it:
   ```sh
   systemctl --user status beamos-web
   journalctl --user CONTAINER_NAME=beamos-web
   ```
   From the host, the health endpoint must answer:
   ```sh
   curl -sS http://127.0.0.1:18764/healthz
   ```

## 5. Update and rollback

Update the relay:

1. Get the new image on the host. Pull it with `podman pull ghcr.io/bobbyrc/beamos:<new>`, or load a self-built one (see section 4, relay step 1), for example `podman save localhost/beamos:<new> | ssh <host> podman load`.
2. Keep the current image as the rollback target:
   ```sh
   podman tag localhost/beamos:latest localhost/beamos:previous
   ```
3. Point latest at the new image. For a pulled image, use its version tag as the source:
   ```sh
   podman tag ghcr.io/bobbyrc/beamos:<new> localhost/beamos:latest
   ```
   Use the version number for `<new>`, not `latest`, so the tag shows which version runs. A self-built image is tagged from `localhost/beamos:<new>` in the same way.
4. Restart and check:
   ```sh
   systemctl --user restart beamos
   systemctl --user status beamos
   ```

Update the web controller the same way, with `localhost/beamos-web`. Keep `localhost/beamos-web:previous` as the rollback target. Restarting the web controller signs browser sessions out. When updating both, update the relay first and web controller second while idle, then smoke-check the pair. Roll back the web image first, then the relay image, if the pair fails verification.

From the first published version on, a relay with `BEAMOS_ALLOWED_CLIENTS` unset also refuses connections that arrive from its own address, the one in `BEAMOS_BASE_URL`. If a program on the relay host itself, such as Home Assistant, can no longer reach it after the update, list that address and every TV in `BEAMOS_ALLOWED_CLIENTS`.

Running the update twice overwrites `:previous`, so roll back before updating again if the current image is bad.

Rollback:

```sh
podman tag localhost/beamos-web:previous localhost/beamos-web:latest && systemctl --user restart beamos-web
podman tag localhost/beamos:previous localhost/beamos:latest && systemctl --user restart beamos
```

To change a unit file itself, copy the new unit into `~/.config/systemd/user/`, run `systemctl --user daemon-reload`, then restart the unit. Keep the previous unit file so you can copy it back.

### Add the plugin store to an existing install

1. Load both new images on the host (section 4), and tag them as `latest`. Keep the old images as `previous` (section 5).
2. Copy both new unit files into `~/.config/systemd/user/`:
   ```sh
   install -m 644 deploy/beamos.service deploy/beamos-web.service ~/.config/systemd/user/
   ```
3. Reload the user manager, then restart the relay first and the web controller second:
   ```sh
   systemctl --user daemon-reload
   systemctl --user restart beamos
   systemctl --user restart beamos-web
   ```

The `beamos-plugins` volume is created on the first start. Mount it only with the new images. An older image has no `/var/lib/beamos-plugins` directory, so the volume would take the wrong owner. If that happened, stop both units with `systemctl --user stop beamos-web beamos`, run `podman volume rm beamos-plugins`, and start again with the new images.

### When an installed plugin misbehaves

First remove the plugin in the Plugins tab. If the web page or the relay then does not start, stop both units, remove the store and start again:

```sh
systemctl --user stop beamos-web beamos
podman volume rm beamos-plugins
systemctl --user start beamos beamos-web
```

This removes every installed plugin. TVs, the Beamos password, the GitHub sign-in (which is kept in the web state volume) and built-in plugins stay.

### Back up installed plugins

To copy the store, export it under a restrictive umask:

```sh
umask 077; podman volume export beamos-plugins > <file>
```

The export holds plugin code, which may come from private repositories, so keep it private. Reinstalling from the Plugins tab is the simpler way back. `podman volume import` does not keep the owner and modes (section 12 shows the `cp -a` method).

## 6. Secret rotation and rollback (Podman 3.4 has no secret --replace)

Podman 3.4 cannot overwrite a secret. A rotation creates a new secret under a new name, points the unit at it, and restarts. The mount inside the container stays at the same path, because each unit uses `target=` in its `--secret` option. Rollback points the variable back to the old name. Keep the old secret until the new one is proven.

| Secret | Env variable and file | Mounted at (in the container) | Units |
|---|---|---|---|
| `beamos-token` | `BEAMOS_TOKEN_SECRET` in both `beamos.env` and `beamos-web.env` | `/run/secrets/beamos-token`, root-only (0400) in the relay, uid 10001 (0400) in the web controller | `beamos.service`, `beamos-web.service` |
| `beamos-web-password-hash` | `BEAMOS_WEB_PASSWORD_HASH_SECRET` in `beamos-web.env` | `/run/secrets/beamos-web-password-hash`, uid 10001 (0400) | `beamos-web.service` |
| `beamos-tvs` | `BEAMOS_TVS_SECRET` in `beamos-web.env` | `/run/secrets/beamos-tvs`, uid 10001 (0400) | `beamos-web.service` |
| `beamos-api-keys` (optional) | set by the drop-in in section 7, not an env file | `/run/secrets/beamos-api-keys`, uid 10001 (0400) | `beamos-web.service` only |

The env file names the secret. Only the name changes during rotation, never the path.

**TV credential rotation** (`beamos-tvs`). Once the `beamos-web-state` volume exists, the saved TV list in it wins over `beamos-tvs`, so this rotation has no effect until you go back to the secrets (see "Go back to the secrets" below):

1. Write the new `tvs.json` to `~/.config/beamos/tvs.json` (for example with `pair`), then create a dated secret:
   ```sh
   podman secret create beamos-tvs-$(date +%Y%m%d%H%M) ~/.config/beamos/tvs.json
   ```
2. In `~/.config/beamos/beamos-web.env`, set `BEAMOS_TVS_SECRET=beamos-tvs-<stamp>` (the name from step 1).
3. Restart and check:
   ```sh
   systemctl --user restart beamos-web
   systemctl --user status beamos-web
   curl -sS http://127.0.0.1:18764/healthz
   ```
4. Rollback: set `BEAMOS_TVS_SECRET` back to the previous name, then restart as in step 3.
5. After you are sure, remove the old secret: `podman secret rm <old name>`. Never remove a secret that a running unit references.

**Token rotation** (`beamos-token`): the relay and Home Assistant must change together, so expect a short window where calls fail.

1. Create a new token file and a dated secret:
   ```sh
   umask 077; printf %s "$(openssl rand -hex 32)" > ~/.config/beamos/token
   podman secret create beamos-token-$(date +%Y%m%d%H%M) ~/.config/beamos/token
   ```
2. Set `BEAMOS_TOKEN_SECRET=beamos-token-<stamp>` in both `beamos.env` and `beamos-web.env`.
3. Update the token in Home Assistant.
4. Restart the relay first, then the web controller:
   ```sh
   systemctl --user restart beamos
   systemctl --user restart beamos-web
   ```
5. Rollback: set both variables back to the previous name, restore the old token in Home Assistant, and restart the relay and then the web controller.
6. After you are sure, remove the old secret.

To list secrets, run `podman secret ls`. It shows names and dates, never values.

**Go back to the secrets.** Use this to make the web controller use the current secrets again. It discards the TVs paired and the password set in the browser:

```sh
systemctl --user stop beamos-web
podman volume rm beamos-web-state
systemctl --user start beamos-web
```

The start seeds the volume again from the current `beamos-tvs` and `beamos-web-password-hash` secrets. To keep the saved settings, back them up first with `podman volume export beamos-web-state > <file>`. The backup holds the TV credentials and the GitHub sign-in, so keep it private: create it with mode 600 (for example `umask 077` before the export).

## 7. Optional private casting API keys (web only)

The web controller can accept API calls from a project if you set up an API key for it. Each project gets a random token. The host stores only the SHA-256 digest of that token, so a copy of the secret does not reveal the tokens. Keep the raw token only with the caller. The file path it reads is `/run/secrets/beamos-api-keys`.

No extra ports are opened. The default web startup works without API keys, so skip this section unless you need it.

1. Create the project's key with the web image's `api-key` command (web README, "API keys"). It writes the raw key to its own mode-600 file and only the SHA-256 digest to `keys.json`, so the key never passes through your terminal:
   ```sh
   mkdir -p ~/.config/beamos/api-keys && chmod 700 ~/.config/beamos/api-keys
   podman run --rm --userns=keep-id --user "$(id -u):$(id -g)" -v ~/.config/beamos/api-keys:/keys:Z \
     localhost/beamos-web:latest python -m beamos_web api-key new --project <project-id> \
     --keys-file /keys/keys.json --token-file /keys/<project-id>.key
   ```
   Give `<project-id>.key` to that project only.
2. Load the digests file as a secret:
   ```sh
   podman secret create beamos-api-keys ~/.config/beamos/api-keys/keys.json
   ```
3. Enable it with a drop-in. The drop-in adds one mount to the web unit. No env file changes:
   ```sh
   mkdir -p ~/.config/systemd/user/beamos-web.service.d
   cat > ~/.config/systemd/user/beamos-web.service.d/api-keys.conf <<'EOF'
   [Service]
   Environment="BEAMOS_WEB_EXTRA_ARGS=--secret=beamos-api-keys,type=mount,target=beamos-api-keys,uid=10001,gid=10001,mode=0400"
   EOF
   systemctl --user daemon-reload && systemctl --user restart beamos-web
   ```
   Do not put `BEAMOS_WEB_EXTRA_ARGS` in an env file. An `EnvironmentFile=` setting would override the drop-in.

**Rotate or revoke a key.** First update `keys.json` with the same `podman run ... -v ~/.config/beamos/api-keys:/keys:Z localhost/beamos-web:latest` wrapper as step 1:

- Rotate: `python -m beamos_web api-key new --project <project-id> --keys-file /keys/keys.json --token-file /keys/<project-id>-2.key`. Use a token file name that does not exist yet, because the command refuses to overwrite one.
- Revoke: `python -m beamos_web api-key revoke --project <project-id> --keys-file /keys/keys.json`.

Then load the updated `keys.json` as a new dated secret and point the drop-in at it. Keep `target=beamos-api-keys` so the path does not change. The old key stops working at the restart, which `deploy/verify/units-systemd.sh` verifies:

```sh
grep -o -- '--secret=[^,]*' ~/.config/systemd/user/beamos-web.service.d/api-keys.conf   # note the current secret name
podman secret create beamos-api-keys-$(date +%Y%m%d%H%M) ~/.config/beamos/api-keys/keys.json
# edit the drop-in: --secret=beamos-api-keys-<stamp>,type=mount,target=beamos-api-keys,...
systemctl --user daemon-reload && systemctl --user restart beamos-web
podman secret rm <the previous name noted above>   # only after the restart succeeded
```

To roll back, put the previous name back in the drop-in before removing it, then reload and restart.

**Disable:** note the secret name the drop-in uses, delete the drop-in, then reload and restart. The web controller starts without API keys:

```sh
grep -o -- '--secret=[^,]*' ~/.config/systemd/user/beamos-web.service.d/api-keys.conf   # note the current secret name
rm -r ~/.config/systemd/user/beamos-web.service.d
systemctl --user daemon-reload && systemctl --user restart beamos-web
podman secret rm <the name noted above>
```

## 8. Uninstall

1. Stop both services and remove the units and the drop-in:
   ```sh
   systemctl --user disable --now beamos-web.service beamos.service
   rm -f ~/.config/systemd/user/beamos.service ~/.config/systemd/user/beamos-web.service
   rm -rf ~/.config/systemd/user/beamos-web.service.d
   systemctl --user daemon-reload
   ```
2. Remove the secrets, the images and the volumes (the control socket, the saved settings and the installed plugins). Run `podman secret ls` first. Remove the dated names too, for example `beamos-tvs-<stamp>`:
   ```sh
   podman secret rm beamos-token beamos-web-password-hash beamos-tvs beamos-api-keys
   podman rmi localhost/beamos:latest localhost/beamos:previous localhost/beamos-web:latest localhost/beamos-web:previous
   podman rmi ghcr.io/bobbyrc/beamos:<version> ghcr.io/bobbyrc/beamos-web:<version>
   podman volume rm beamos-control
   podman volume rm beamos-web-state
   podman volume rm beamos-plugins
   ```
3. Remove the config directory. It holds the token and the web credentials:
   ```sh
   rm -rf ~/.config/beamos
   ```
4. Optional, needs root: remove only the delegation drop-in that section 3 created, then reload. Run it as the service account:
   ```sh
   sudo rm -f "/etc/systemd/system/user@$(id -u).service.d/90-beamos-cpu.conf" && sudo systemctl daemon-reload
   ```
   Leave the `user@<uid>.service.d` directory and any other files in it alone.
5. Optional: if no other user service needs to start at boot, turn off lingering:
   ```sh
   loginctl disable-linger "$USER"
   ```
   Find leftover dated tags and remove any you no longer need:
   ```sh
   podman images localhost/beamos
   podman rmi localhost/beamos:<tag>
   ```

## 9. Web controller and TV access

- The web controller (`web/`) listens on port 18764 for internal HTTP only. Publish it on the host's loopback address only, behind a private TLS reverse proxy that you provide. The proxy is a prerequisite and is not shipped in this repo.
- Access to the relay has two layers. The firewall (`BEAMOS_ALLOWED_CLIENTS` in the env file) decides which addresses may open a connection to port 18763. In the unset mode, any private IPv4 address may. The allowed devices list in Settings (section 2) then decides which addresses may fetch video. Saved TVs are always included in that list.
- Apple TVs, Chromecasts and Rokus all fetch the stream from the relay on port 18763. Each one must reach that port. In set mode its IP must be in the firewall list, or it cannot fetch the stream.
- Chromecasts are saved in Settings by IPv4 address, with no pairing. The web controller talks to a Chromecast on TCP 8009 (Google Cast) and reads its name over HTTPS 8443 or HTTP 8008. It uses only the saved address, with no mDNS discovery, so it works from the container. The Chromecast plays the relay's HLS link in Google's Default Media Receiver.
- Rokus are saved in Settings by IPv4 address, with no key. The web controller talks to a Roku on TCP 8060 (ECP) and 7000 (AirPlay). A Roku plays the relay's HLS link over AirPlay, so it needs the same path to port 18763 as an Apple TV.
- The web controller's API calls to the relay use the control socket (below), so they need no entry in `BEAMOS_ALLOWED_CLIENTS`.
- **Warning:** connections that start on the relay host itself appear as the container's gateway (`10.41.0.2` with the shipped `cidr`). The entrypoint always drops that address as a source, even in the unset mode, since allowing it would admit every local process on the host.
- The playlist URL the relay advertises is `BEAMOS_BASE_URL = http://<BEAMOS_LAN_IP>:18763`.

### Private control socket

- The unit mounts the named volume `beamos-control` at `/run/beamos` (read-write, `nosuid,nodev,noexec`) and sets `BEAMOS_API_SOCKET=/run/beamos/api.sock`.
- The entrypoint checks that `/run/beamos` is either fresh (root-owned) or already prepared (mode 0700, owned by uid 10001), and makes it 0700 owned by uid 10001 on first start. Any other owner or mode stops the container with exit 67, so a directory held by someone else is never taken over.
- The service listens on `/run/beamos/api.sock` (mode 0600), with the same bearer-authenticated `/streams` API as TCP. It replaces a stale socket it owns and refuses to start over a live one.
- The web controller runs as `--user 10001:10001` with `-v beamos-control:/run/beamos:ro` and talks HTTP over the socket. It needs no `BEAMOS_ALLOWED_CLIENTS` entry and is never allowlisted through the gateway.
- HLS for TVs and Home Assistant's TCP API on port 18763 are unchanged.
- **Rollback of the socket feature:** remove the two lines (the `BEAMOS_API_SOCKET` env and the `beamos-control` volume) from the unit, then `systemctl --user daemon-reload` and `systemctl --user restart beamos`. Once the controller is stopped, run `podman volume rm beamos-control`.

## 10. Verification

**Do not run the smoke scripts on a host that holds real Beamos secrets.** `verify.sh`, `service-smoke.sh`, `socket-smoke.sh` and `web-smoke.sh` create and then remove Podman secrets with fixed names: `beamos-token` in all four, and also `beamos-web-password-hash` and `beamos-tvs` in `web-smoke.sh`. `units-systemd.sh` creates the same secrets and more, and runs the real unit names (`beamos.service` and `beamos-web.service`) under `systemd --user`. Each script checks for existing names first, but that check is a safety net, not permission to run on a host with real secrets. Use a disposable host.

The scripts live in `deploy/verify/`. They are reproducible and disposable. They create only uniquely named resources (prefixed with `RUN_ID`) and remove exactly those when they finish.

**`verify.sh`** checks the relay image itself:

- firewall: egress and ingress rules, and that the unit's flags match the script's list
- ingress: allowed and denied source addresses, using real client containers
- ingress, unset mode: `ruleset-private` (private ranges admitted, own and gateway addresses dropped first), `ingress-private-allowed` (a client on a private bridge is admitted), `ingress-private-denied-public` (a client on a 100.64.x.0/24 bridge, which is not a private range, is dropped), and with `PUBLISHED_NETWORK` set, `published-private-denied-local` (a host-local client through the published port is refused)
- limits: memory, PIDs, read-only root, CPU
- fail-closed: exits without running the service when the client list is invalid or lists a forbidden address, or the capabilities are missing
- control socket: a fresh volume is prepared as 0700 uid 10001, a restart on the same volume is accepted, a volume first created by the web container (0755 uid 10001) is tightened to 0700, a directory owned by another uid exits 67, and uid 10001 has no effective capabilities
- secret handling: the token reaches the service, and never appears in `podman inspect` or logs
- Chromium sandbox, and which browser ran: the bundled Chromium by default, or with `EXPECT_CHROME_VERSION` set, Google Chrome of exactly that version (a Chrome image fails without it)
- positive controls: a bystander is reachable where expected, so a "blocked" result means something

Environment inputs (read from the script header): `PODMAN` (command, default `podman`), `REMOTE` (SSH host to run on), `IMAGE` (default `localhost/beamos:latest`), `PEER_IMAGE`, `RUN_ID`, `PUBLIC_CHECKS` (set `0` to skip the public-network probes), `PUBLIC_NETWORK` (production network, for public DNS and 443 controls), `PUBLISHED_NETWORK` and `VERIFY_PORT` (published-port test), `CLIENT_LOOPBACK_NETWORK`, `CLIENT_LOOPBACK_ADDR`, `VERIFY_NETWORK` (reuse an existing network), `VERIFY_NO_CPU_LIMIT` (set `1` when the host lacks cpu delegation), `EXPECT_CHROME_VERSION` (set `159.0.8154.112` when testing a `Containerfile.chrome` image).

Example, local host with Podman 5 or newer:

```sh
PODMAN="podman" PUBLIC_NETWORK=pasta bash deploy/verify/verify.sh
```

Example, remote Podman 3.4 host with isolated storage:

```sh
D=$(ssh host mktemp -d)
PODMAN="podman --root $D/root --runroot $D/run --tmpdir $D/tmp" REMOTE=host VERIFY_NETWORK=podman VERIFY_NO_CPU_LIMIT=1 PUBLIC_NETWORK=slirp4netns:port_handler=slirp4netns,enable_ipv6=false,allow_host_loopback=false,cidr=10.41.0.0/24 PUBLISHED_NETWORK=slirp4netns:port_handler=slirp4netns,enable_ipv6=false,allow_host_loopback=false,cidr=10.41.0.0/24 bash deploy/verify/verify.sh
ssh host podman unshare rm -rf $D
```

Podman 3.4 on Ubuntu 22.04 cannot create new networks (it writes CNI config 1.0.0, which its plugins reject). That is why the remote example sets `VERIFY_NETWORK=podman` to reuse an existing network.

**`service-smoke.sh`** tests the real relay API in the same hardened container, using a synthetic token and synthetic hosts mapped to a private bystander. It runs the service twice, in default mode and with `BEAMOS_PUBLIC_HTTPS=1`. Its inputs `STREAM_URL` (a link a plugin in the image accepts in default mode; empty for a core image without plugins), `STREAM_HOSTS` (host names to point at the bystander) and `PLUGIN_GET` and `PLUGIN_GET_STATUS` (a path a plugin in the image serves in public mode, empty by default, and its wanted status there, default 200; in default mode the path must give 404) let a plugin run its own check: it ships a wrapper in `plugins/<name>/verify/`. It checks 401, 200, 400, 404, 202 and 409 responses, that the state never reports `ready` prematurely, that DELETE is idempotent, and that neither the token nor the source URL appears in logs. `service-browser-launch` runs the service's own browser launch as uid 10001 behind the firewall and checks which browser ran with the sandbox on: the bundled Chromium by default, or Google Chrome of exactly `EXPECT_CHROME_VERSION` when that is set. Its inputs are `PODMAN`, `REMOTE`, `IMAGE` (default `localhost/beamos:latest`, so set it to the image you are testing), `PEER_IMAGE`, `RUN_ID`, `VERIFY_NETWORK`, `VERIFY_NO_CPU_LIMIT` and `EXPECT_CHROME_VERSION`. Run it the same way as `verify.sh`.

**`web-smoke.sh`** starts both containers from the real unit `ExecStart` lines of `beamos.service` and `beamos-web.service`, with synthetic secrets. It checks:

- secret file permissions: each web secret is 0400, owned by uid 10001, and the relay's token is root-only
- plugin store: `beamos-plugins` is owned by uid 10001 with mode 0700 whichever container starts first, the relay mounts it read-only, and a reload over the control socket picks up a plugin added to the store and drops one removed from it
- socket authentication: a request with the token gets 200 and an idle state, and a request without it gets 401. Both go over the read-only control socket mount
- the web volume is read-only, and the web process runs as uid 10001 with no capabilities
- saved settings: the state directory and its two files are 0700 and 0600, owned by uid 10001 (`web-state-perms`)
- the root filesystem is read-only, so a write to `/app` fails (`web-rootfs-ro`)
- the seeded TV list in the state volume parses as JSON and holds the synthetic TV (`web-state-seeded`)
- the web port is published on loopback only
- fail-closed: the web container exits 66 when the TV secret is missing, and when it is empty (skipped if Podman refuses to create an empty secret)
- rotation: a new secret name mounted with `target=beamos-tvs` still serves the web controller, with the same mode and owner
- no leaks: the synthetic values appear in neither `podman inspect` nor the logs
- stopping: with the web container connected, the relay ends by itself on the stop signal (`relay-stops-on-sigterm`; skipped only when the stop was forced and the container has the AppArmor label described in section 2)

It creates three secrets with the fixed names `beamos-token`, `beamos-web-password-hash` and `beamos-tvs`. It refuses to run if any of them already exists, so do not run it on a host that holds real secrets. It removes everything it created when it finishes. Inputs: `PODMAN`, `REMOTE`, `IMAGE` (the relay image), `WEB_IMAGE` (the web image), `PEER_IMAGE` (the image used to generate the password hash, default `WEB_IMAGE`), `RUN_ID`, `RELAY_NETWORK` and `WEB_NETWORK` (default to slirp4netns; set `pasta` on Podman 5 or newer), `RELAY_PORT` and `WEB_PORT` (loopback test ports), `VERIFY_NO_CPU_LIMIT`, `WEB_EXTRA_ARGS` (podman arguments for the optional API key mount; empty by default), and `UNIT_DIR` (the directory holding the unit files; defaults to this `deploy/` directory).

Example, local host with Podman 5 or newer:

```sh
PODMAN="podman" IMAGE=localhost/beamos:latest WEB_IMAGE=localhost/beamos-web:latest RELAY_NETWORK=pasta WEB_NETWORK=pasta RUN_ID=smoke1 bash deploy/verify/web-smoke.sh
```

**`units-systemd.sh`** runs the two real unit files under `systemd --user` in a disposable Podman 5+ user session, for example the `core` user of a local `podman machine` VM. It never runs on the target host. It swaps only the image names and uses pasta with the relay published on 127.0.0.1. It checks:

- systemd's `$$`, `${VAR}` and empty `$BEAMOS_WEB_EXTRA_ARGS` expansion (zero words, not an empty argument)
- ordering, and restart on failure for both units
- the web login and a session status that reaches the relay through the socket
- the plugin store: the same owner and mode, the read-only relay mount, and a reload that picks up and drops a plugin
- API keys: off by default (401); enabled by the drop-in (200); wrong key, relay token or no header (401); rotation (old key 401, new key 200), revocation and disabling
- TV secret rotation and rollback through the env file
- saved settings: the state directory and its files are 0700 and 0600, owned by uid 10001 (`web-state-perms`), and the root filesystem is read-only (`web-rootfs-ro`)
- after the TV secret is rotated, the saved TV list still wins (`state-wins-over-rotated-secret`); deleting the state volume re-seeds it from the current secret (`state-reset-reseeds`)
- a missing secret fails the unit, and no synthetic value appears in the journal or the container logs

It aborts if any beamos unit, config directory, container, volume or secret exists, and removes everything it created on exit. Run it inside the session: `UNIT_SRC=<dir with both units> RELAY_IMAGE=... WEB_IMAGE=... bash units-systemd.sh`.

**`compose-smoke.sh`** follows the Docker Compose quick start (section 13) in a temporary directory, with local images in place of the published ones. It checks setup, health, sign-in, that the page reaches the relay, the hardening flags, the volume owners and modes, the firewall, and that the relay ends by itself on the stop signal. Its inputs are `ENGINE`, `VERSION`, `RUN_ID`, `LAN_CLIENT` and `PUBLIC_CHECKS`. It creates no fixed-name resources, but it needs ports 18763 and 18764 free.

GitHub Actions (`.github/workflows/ci.yml`) runs `verify.sh`, `service-smoke.sh`, `socket-smoke.sh` and `web-smoke.sh` with rootful Podman, `web-smoke.sh` also with rootless Podman, where the stop check must pass, and `compose-smoke.sh` with Docker, on amd64 and arm64, before anything is published. `units-systemd.sh` is not run there, because it needs Podman 5 and the runners have 4.9.

### Tested with

Results from test hosts. Run the scripts on your own host too.

| Where | Script | Result |
|---|---|---|
| Local Podman 6.1.4, rootful machine (libkrun) | `verify.sh` | SUMMARY 0 failed, 24 checks passed. The published-path checks were skipped: `PUBLISHED_NETWORK` unset, this Podman has no slirp4netns, and its rootful mode rejects pasta. |
| Ubuntu 22.04, Podman 3.4.4, isolated `--root` storage | `verify.sh` | 24 PASS, 0 failed (`VERIFY_NO_CPU_LIMIT=1`, `PUBLIC_CHECKS=0`) |
| same | `service-smoke.sh` | 13 PASS, 0 failed, 2 SKIP (409 race, sandbox process; Chromium's sandbox is covered by `verify.sh`) |
| same | `socket-smoke.sh` | 19 PASS, 0 failed |
| same | `web-smoke.sh` | 14 PASS, 0 failed, 1 SKIP: `podman secret create` exits 125 with `secret data must be larger than 0 and less than 512000 bytes` |
| Local Podman 6 (pasta), arm64 | all four scripts | 0 failed (`api-busy-409` skipped as a logged race in every run) |
| Local Podman 6 VM, `systemd --user` | `units-systemd.sh` | 31 PASS, 0 failed; with a pre-existing unit, drop-in, config symlink, secret, volume, container or a failing inventory it aborts (exit 2) and leaves the pre-existing resource untouched |
| Local Podman 6.1.4 machine VM, arm64, bridge networks | `web-smoke.sh` | 24 PASS, 0 failed, 1 SKIP: Podman refuses the empty secret |
| same | `socket-smoke.sh` | 20 PASS, 0 failed |
| same | `service-smoke.sh` | 21 PASS, 0 failed, 2 SKIP (409 race, sandbox process) |
| same | `verify.sh` | 25 PASS, 0 failed; the published-path checks were skipped (`PUBLISHED_NETWORK` unset) |
| same VM, `systemd --user` | `units-systemd.sh` | 38 PASS, 0 failed |

All values were synthetic.

The host-local refusal through a published port in the unset mode is therefore not verified on a real host (section 11).

## 11. Known gaps

- Source-address preservation through slirp4netns's port handler was observed only over a VPN test (the allowed peer arrived with its own address, an unlisted one was dropped), not from real LAN clients. Host-local connections show up as the container gateway (`10.41.0.2` with the shipped `cidr`) and are refused. Confirm at install with the allowed and unlisted curl checks in section 4. If sources are rewritten, the unlisted check fails closed.
- Ubuntu 22.04 does not delegate the cgroup `cpu` controller to users, so `--cpus` fails until the root drop-in in section 3 is added. The Podman 3.4 suites ran without the CPU limit; a later disposable check with the per-account drop-in confirmed rootless `--cpus=1` and `--cpus=2` set `cpu.max` to `100000 100000` and `200000 100000`.
- `beamos-web` uses `Wants=beamos.service`, so the web still starts if the relay fails and then reports the relay as unavailable. If the web creates the `beamos-control` volume first, Podman makes it 0755 uid 10001; the relay tightens it to 0700 on its next start (`verify.sh` socket-dir-web-first).
- `service-smoke.sh` never reaches the 409 busy path: the synthetic source fails before the second request, which frees the slot. The script skips only when the log shows that failure before the second request. The service's own tests cover 409.
- The web unit's empty-secret guard is untested, because Podman 3.4.4 and 6 refuse to create an empty secret (`secret data must be larger than 0 and less than 512000 bytes`). The missing-secret path is tested.
- Podman 3.4 creates `~/.config/cni/net.d/cni.lock` on first use, outside the isolated storage.
- Redirects to private addresses are blocked by construction, since the rules match IPs. Names that resolve to private addresses were tested. No public redirector was used.
- A host or router public IP that is reachable on 443 must be listed in `BEAMOS_EGRESS_DENY`.
- The token is readable by the container's runtime user, from its environment. The web controller can read the token, the password hash and the TV credentials as uid 10001. Podman stores the secrets in plain form under your home directory.
- Base images are pinned by tag, not by digest.
- The unset-mode published-port check (`published-private-denied-local`, with `PUBLISHED_NETWORK` set) has not run on a production host. Until it passes there, the refusal of host-local connections through a published port in unset mode is unverified.
- The first-mount ownership of `beamos-plugins` (0700, uid 10001) was tested on Podman 6.1.4 only, not on Podman 3.4. After the first start, check it with `podman exec beamos stat -c '%a %u %g' /var/lib/beamos-plugins`, which must print `700 10001 10001`.
- The Chrome image is built on amd64 in CI, where `verify.sh` starts Chrome in its sandbox. Its Firefox has only been started on arm64, as uid 10001.
- Chromecast playback without the cross-origin header (`access-control-allow-origin: *`) was never tried, so it is not known whether the Chromecast needs that header.

## 12. Moving from Castaway

Beamos was called Castaway before. Ports, HTTP paths, error codes, the plugin API version and the files in the state directory did not change, so your TVs stay paired and your password stays the same. The names below did change, and Beamos does not read the old ones.

| Old | New |
|---|---|
| `CASTAWAY_*` environment variables | `BEAMOS_*`, same rest of the name |
| `castaway.service`, `castaway-web.service` and their containers | `beamos.service`, `beamos-web.service` |
| images `localhost/castaway`, `localhost/castaway-web` | `localhost/beamos`, `localhost/beamos-web` |
| volumes `castaway-web-state`, `castaway-control` | `beamos-web-state`, `beamos-control` |
| `~/.config/castaway/` | `~/.config/beamos/` |
| `/run/castaway/api.sock`, `/var/lib/castaway-web`, `/run/secrets/castaway-*` in the containers | `/run/beamos/api.sock`, `/var/lib/beamos-web`, `/run/secrets/beamos-*` |
| Python package `castaway_web`, page global `CW`, page events `cw:*` (plugins use these) | `beamos_web`, `BW`, `bw:*` |
| Home Assistant `castaway.yaml`, `script.castaway_*`, `sensor.castaway_status`, `castaway_*` keys in `secrets.yaml` | the same names with `beamos`; `script.cast_livestream` keeps its name |

Run these steps on the host, as the account that runs the services:

1. Load the new images, with your plugin layered on them if you use one, and tag them `latest` (section 4).
2. Stop the old services. Both names use the same ports, so they cannot run together:
   ```sh
   systemctl --user disable --now castaway-web.service castaway.service
   ```
3. Copy the state volume. `cp -a` keeps the owner and modes that Beamos needs; `podman volume import` does not. The old volume stays as it is, as your way back:
   ```sh
   podman volume create beamos-web-state
   podman run --rm --user 0 --network none -v castaway-web-state:/old:ro -v beamos-web-state:/new localhost/beamos-web:latest cp -a /old/. /new/
   ```
4. Copy the config directory and rename the variables. The Podman secrets can keep their old names, because the env files name them:
   ```sh
   cp -a ~/.config/castaway ~/.config/beamos
   cd ~/.config/beamos
   sed 's/^CASTAWAY_/BEAMOS_/' castaway.env > beamos.env
   sed 's/^CASTAWAY_/BEAMOS_/' castaway-web.env > beamos-web.env
   chmod 600 beamos.env beamos-web.env && rm castaway.env castaway-web.env
   ```
   Compare both files with the examples in `deploy/`, in case an example has a newer setting. If you use API keys, create the drop-in from section 7 again. Put the old secret name after `--secret=` and keep `target=beamos-api-keys`.
5. Install and start the new units (section 4). Sign in with the same password; the browser has to sign in once, because the cookie has a new name. In Settings, check that your TVs are listed and that none newly asks for pairing.
6. If you use the Home Assistant package, replace it and rename its four keys in `secrets.yaml`.

To go back, stop the new units and enable the old ones. When you no longer need that, remove the old units, images, volumes and config directory. Remove an old secret only when no env file names it.

## 13. Docker Compose

Docker Compose runs the same two published images, with the same protections where Docker allows them. The quick start is in the main [README.md](../README.md#run-it-with-docker-compose). This section says what Docker does differently.

### The files

- `compose.yaml`: the two services (`relay` and `web`), the `setup` service and the volumes.
- `seccomp.json`: the seccomp profile for the relay (see below).
- `env.example`: the variables for `.env`. Copy it to `.env` beside `compose.yaml`.
- `podman.yaml`: an override for Podman Compose (see "Compose with Podman").

### What Docker does differently

- **Root.** The Docker daemon is root. The relay's entrypoint therefore starts as real root on the host, limited to the seven capabilities it needs, until it drops to uid 10001 with none before the service starts. In rootless Podman that root is your own user. The setup command also runs as root, with `CHOWN` only.
- **noexec.** Docker's named volumes cannot take `nosuid`, `nodev` or `noexec`. `no-new-privileges` and the dropped `MKNOD` capability cover the first two. `noexec` is lost on the plugin store and the web state volume: a file there can be executed directly, so an installed plugin could run a native program or `.node` module from there. Plugin code is unsandboxed on either setup. The control-socket volume keeps all three flags, because it is a tmpfs. Docker also mounts `/tmp` with `noexec`, which the Podman units do not.
- **Secrets.** Compose cannot set the owner and mode of file secrets, so the setup command writes them as 0400 files into two volumes: `relay-secrets` (the token, root only) and `web-secrets` (uid 10001). They are never environment values in the container configuration. Docker keeps volumes unencrypted under `/var/lib/docker`, readable by root.
- **Seccomp** (the kernel's system call filter). Docker's default profile blocks the user namespaces that Chromium's sandbox needs, so the relay uses `seccomp.json`. It is Docker's default profile from moby/profiles commit `8c7b0d245fcc96dcb12ded02e1c2a976933cda90`, plus `clone` and `unshare`. Podman's default profile already allows both. The file does not follow later changes to Docker's profile.
- **Network.** The relay is on Docker's default bridge, because on its own networks Docker answers DNS on loopback, which the firewall blocks. So with `BEAMOS_ALLOWED_CLIENTS` unset, other containers on the default bridge can open a connection to port 18763. Set the list if you run containers there that you do not trust. Containers on other networks and programs on the host are refused, as on Podman. If a program on the host itself, such as Home Assistant, must call the relay, list `BEAMOS_LAN_IP` and every TV in `BEAMOS_ALLOWED_CLIENTS`.
- **Ports.** Docker opens published ports past `ufw` and `firewalld`. Engine 28 or newer is required: older versions let neighbours on the LAN reach ports published on `127.0.0.1`.
- **Client addresses.** Docker Desktop and rootless Docker's default port forwarder hide client addresses: every TV arrives as the gateway and is dropped. Use Docker Engine on Linux.
- **Logs.** Podman's units log to the journal, which limits its own size. Docker's default log driver never rotates. To limit it, set `log-opts` (`max-size`, `max-file`) in Docker's `daemon.json`, above all if you use `BEAMOS_HLS_LOG`.

### Optional: noexec for the plugin store

This recipe puts the plugin store on a host directory mounted with `noexec`. It was tested on Docker Engine 29.10 with util-linux `mount`. Without the mount, the volume works without `noexec`, and nothing reports it.

1. Stop Beamos: `docker compose down`. The store starts empty, so reinstall plugins from the Plugins tab afterwards.
2. Remove the volume: `docker volume rm beamos_plugins`.
3. Create the host directory: `sudo install -d -m 0700 -o 10001 -g 10001 /srv/beamos-plugins`.
4. Add this line to `/etc/fstab`: `/srv/beamos-plugins /srv/beamos-plugins none bind,nosuid,nodev,noexec 0 0`.
5. Mount it: `sudo mount /srv/beamos-plugins`.
6. Write `compose.override.yaml` beside `compose.yaml`, so that the `plugins` volume uses that directory:
   ```yaml
   volumes:
     plugins:
       driver_opts:
         type: none
         o: bind
         device: /srv/beamos-plugins
   ```
7. Start again: `docker compose up -d --wait`.
8. Check the mount: `docker compose exec web grep beamos-plugins /proc/self/mountinfo` must show `noexec`. Check again after a reboot.

### Everyday commands

- **Update.** Set `BEAMOS_VERSION` in `.env` to the new version, then run `docker compose pull && docker compose up -d --wait`. To roll back, set the old version and run the same two commands.
- **Show the token for Home Assistant.** `docker compose exec relay cat /run/secrets/beamos-token`.
- **New token.** Run `docker compose down`, then `docker volume rm beamos_relay-secrets beamos_web-secrets`, then `docker compose run --rm setup`, then `docker compose up -d --wait`. The TVs and the password saved in the web state volume stay, and they win over what setup asked.
- **Start over completely.** `docker compose down -v` deletes the TVs, the password and the installed plugins. Then run setup again.
- **A plugin-layered or Chrome image.** Set `image:` for the service in `compose.override.yaml`, for example `image: localhost/beamos-web:<tag>-<name>`.

### Compose with Podman

Podman Compose can run the same files. Download `podman.yaml` as well, and put `COMPOSE_FILE=compose.yaml:podman.yaml` in `.env`. Then use `podman compose` in place of `docker compose`. It was tested with Podman 6.1.4 (rootful machine) and Docker Compose 5.8 as the provider. The difference in noexec is the same, including on the control-socket volume. On Podman, the systemd units in sections 4 and 5 are the better choice.

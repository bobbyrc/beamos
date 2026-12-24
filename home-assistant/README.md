# Home Assistant package for Beamos

`beamos.yaml` adds `script.cast_livestream`, which a dashboard button calls with a `player` field. The players `media_player.living_room` and `media_player.office` in `beamos.yaml` are examples: replace them with your own Apple TV players.

## What a button press does

1. It refuses a player other than `media_player.living_room` or `media_player.office`, an empty `input_text.livestream_url`, or a TV that is playing, paused, buffering or unavailable.
2. It sends the helper's URL, minus surrounding spaces, to the relay with `POST /streams`. The relay decides which sources it supports.
3. It polls `GET /streams/current` every 3 seconds for up to 90 seconds.
4. Only when the relay reports `ready` does it open VLC on the TV with `media_player.play_media`, type `url`, and `vlc-x-callback://x-callback-url/stream?url=<encoded playlist URL>`. It checks the TV again first, so it never interrupts something that started meanwhile.
5. Failures appear as a persistent notification titled Beamos. If the stream fails, times out or the TV became busy, the script stops the stream it started, identified by the relay's `streamId`; a stale request cannot stop a newer stream. If the relay is already busy (HTTP 409), or another request replaced the stream while it waited, it changes nothing.

`script.beamos_stop` stops the current stream. `sensor.beamos_status` shows `idle`, `starting`, `ready`, `recovering` or `failed`, with the error text as an attribute.

## Prerequisites

- The Beamos service is running and both Home Assistant and each Apple TV can reach its advertised LAN address. If they are on different subnets or VLANs, allow TCP 18763 from both to the relay host.
- Home Assistant 2024.8 or newer (`rest_command` responses and `continue_on_error`). Tested on 2026.12.3 in an isolated container.
- VLC is installed on each Apple TV.
- `input_text.livestream_url` exists: a text helper that holds the link to play.
- Packages are enabled: `homeassistant: packages: !include_dir_named packages` in `configuration.yaml`.

## Install

1. Take a backup.
2. If you already have a script named `cast_livestream`, copy it from Settings > Automations & scenes > Scripts (three-dot menu > Edit in YAML) into a safe file, then delete it, because two scripts cannot share an ID.
3. Add four keys to `secrets.yaml`, using the relay host's LAN address:

   ```yaml
   beamos_streams_url: http://192.168.1.20:18763/streams
   beamos_current_url: http://192.168.1.20:18763/streams/current
   beamos_stop_url: "http://192.168.1.20:18763/streams/current?streamId={{ stream_id | urlencode | replace('/', '%2F') }}"
   beamos_authorization: Bearer <same value as the service's BEAMOS_TOKEN>
   ```

   Copy `beamos_stop_url` exactly, braces included: Home Assistant inserts the secret before it fills in the template, so the script can stop only the stream it started.

   The address above is an example. The token only lives in `secrets.yaml`; the package never logs or stores it.
4. Copy `beamos.yaml` to `<config>/packages/beamos.yaml`.
5. Recommended: Home Assistant logs the request body, which contains the source URL, when the relay answers with an error status. To keep source URLs out of the log, add:

   ```yaml
   logger:
     logs:
       homeassistant.components.rest_command: error
   ```

   Also recommended: keep the helper's past values out of history by adding it to the recorder exclusions in `configuration.yaml` (merge with any existing `recorder:` block):

   ```yaml
   recorder:
     exclude:
       entities:
         - input_text.livestream_url
   ```

   This stops new history only. To remove history already recorded, run the `recorder.purge_entities` action for `input_text.livestream_url`.

6. Developer tools > YAML > Check configuration, then restart Home Assistant. Reloading scripts alone does not load `rest_command` or the sensor the first time.
7. Run the script from a dashboard button with a supported page URL in the helper and watch for the Beamos notification.

## Rollback

1. Run `script.beamos_stop` if a stream is running, then remove `<config>/packages/beamos.yaml` and restart.
2. If you had your own `script.cast_livestream`, recreate it from the copy you saved, then reload scripts.
3. Optionally delete the four `beamos_*` keys from `secrets.yaml`.

## Limits and privacy

- `input_text.livestream_url` holds at most 255 characters. 255 is Home Assistant's ceiling for text helpers, and it rejects a longer value when you set it rather than truncating it, so a longer link cannot be cast. Use a shorter link.
- Supported sources are whatever the relay accepts: links its plugins support, and other public HTTPS pages or direct unencrypted HLS when the relay is configured for them. DRM-protected streams, sign-in pages and encrypted HLS are not supported. The notification shows the relay's reason.
- The source URL you paste is not secret to Home Assistant. Without the steps above, it stays in the helper's history and logbook, and in the log when the relay rejects it. The helper also keeps its last value across restarts. Don't cast URLs that embed credentials or private tokens.
- The playlist URL contains a per-stream token. The script stores no traces, and the sensor records only the state and error text. The URL does reach the Apple TV and VLC, and becomes useless once the stream stops.
- `script.beamos_stop` stops whatever stream is running, by design: it is the manual stop. If a cast ends with "the relay is unreachable" or HA restarts mid-wait, the relay may still be starting a stream; run `script.beamos_stop` before casting again.
- The relay serves plain HTTP on the LAN. Anyone on that network with the playlist URL can watch while the stream runs.

## Tests

`bash home-assistant/test/run.sh` runs the package in a throwaway Home Assistant container against a fake relay and fake TVs. It needs Podman, Node 22+ and the `ghcr.io/home-assistant/home-assistant:stable` image, and touches no real Home Assistant or TV.

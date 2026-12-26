# TV kinds

A TV kind is one way Beamos finds, pairs and plays a family of TVs: Apple TV, Roku, Chromecast, Fire TV.
Each kind is one Python module in `web/beamos_web/devices/` that ends with `DEVICE = <Class>()`, and one
browser file in `web/beamos_web/static/devices/`. The shared code asks a kind through its `Device` object
and never names a kind itself.

- `Device` (`devices/base.py`): the kind's description, its pairing steps and its probe.
- Controller: the object that talks to TVs of the kind. It implements `TvController` (`tv.py`).
- Probe: a function that asks one address on the network and returns the raw reply.

## Dependency rule

Devices import only the leaf modules `tv`, `files` and `relay`, and each other (`devices.base`,
`devices.airplay`, `devices.pairing`). The shared modules (`discovery`, `config`, `cast`, `settings`, `app`,
`finder`, `diagnose`) import `devices`; devices never import them. `devices/__init__.py` holds the ordered
`DEVICES` tuple, the lookups, and `RoutingController`.

## The `Device` object

| Field or method | Meaning | Default |
|---|---|---|
| `kind` | Name in the TVs file and the browser, lower case. | required |
| `label` | Human name, such as "Apple TV", for messages and logs. | required |
| `required` | Fields a TVs file entry must have, in the order written. | `("id", "name", "host", "kind")` |
| `optional` | Fields read when present and written when set. `kind` is never written from here. | `()` |
| `credential` | The saved field without which the TV can't play. `config.needs_airplay` checks it. | `None` |
| `pairing` | `PairStep`s that pair the TV, in order. | `()` |
| `add_timeout` | Seconds `identify` may take when adding the TV with no key. `None`: the kind is paired, not added. | `None` |
| `early_launch` | `True`: the player is opened while the stream still starts, and shows the "Starting stream" screen until then. `False` turns this off for the kind: the player is opened when the stream is ready. | `True` |
| `resume_wakes` | `True`: "asleep" can also mean that our app is closed, so a resume may wake the TV too. | `False` |
| `wake_interrupts` | `True`: waking opens our app over whatever is on the screen, so a cast that had to wait for a browser does not do it. | `False` |
| `messages` | Error texts that differ for this kind during a pairing, by error code. Adding by address uses the shared texts. | `{}` |
| `replaces` | A kind whose saved TVs can switch to this one at the same address. They keep their id, name and address, and the two kinds have the same `label`. | `None` |
| `cast_messages` | Cast error texts only this kind can cause, by error code. | `{}` |
| `hooks` | Optional controller methods this kind has (see below). | `()` |
| `ports` | Every TCP port `probe` may try. | `()` |
| `probe` | `probe(net, host, timeout, slots)`: asks one address. Each kind sets it. | none, required |
| `compare_ids` | `False`: the status check already proves which TV answers, so the id is only learned. | `True` |
| `search_unpaired` | `True`: when a TV refuses our key, search for it at its new address. | `False` |
| `controller(state_dir)` | Returns the kind's controller. | raises |
| `match(net, host, replies, saved, slots)` | Reads one address from every probe's reply. Returns a `Found` or `None`. `saved`: a TV of this kind is in the list. | raises |
| `read_id(net, host, slots)` | The device id at the address, or `None`. | raises |
| `repair(saved)` | The protocol that pairs a saved TV again. | the first `pairing` protocol |
| `paired(entry, protocol, identifier, credentials, saved)` | The `TvConfig` to save after a PIN step, or `None` if the TV is no longer in the list. | raises |
| `keyless(entry)` | A `TvConfig` with no secret, for kinds added without a key. | built from `entry` |
| `diagnose(tv, wait, controller_factory, state_dir)` | The read-only check that `diagnose.py` prints. | a generic check |

`PairStep` (`devices/base.py`) has five fields:

- `protocol`: the name the browser API uses. It is unique across all kinds.
- `approval`: `False` (default): the viewer types the PIN shown on the TV. `True`: the viewer chooses Allow on the TV.
- `code`: `True`: the PIN is a code of our own app. The session reads what was typed, and a wrong code can be typed again.
- `ttl`: seconds the TV waits. `None` (default): the server's PIN limit.
- `next`: the protocol of the step that follows, or `None`.

## What a cast may interrupt

A cast never takes the screen from something else: `check` and `launch_if_idle` report a busy TV, and nothing is sent to it.

The exception is a Fire TV with the Beamos app (`firetvapp`). A cast to it takes over the screen at once, also when another
app plays something there. Only a cast or a move that a person starts does this. An API client that starts or resumes a cast
counts as a person. A retry, a recovery, an automatic restart of a stream, or a start that had to wait for the desktop app to download a browser never opens the app over something else.

How the code keeps this: the controller reports a closed app as asleep, and `wake` opens it. Only a new cast, a move or a
resume calls `check` and `wake`. A recovery calls `launch_if_idle` and `replay`, which find the app closed and stop there. When
the app is open and shows another Beamos' video, only the first launch after a `check` takes over.

## Optional controller hooks

`hooks` lists the optional controller methods a kind has. `RoutingController` calls a method only on the
controller of a kind that lists it, so a method the kind doesn't list is never looked up.

- `use_relay(current)`: gives the controller a coroutine function that returns the current relay.
- `restored(tv)`: a cast resumed after a restart.
- `nobody_asks(tv)`: the cast had to wait for a browser, so its launch does not count as one that a person asks for now.
- `needs_pairing(tv)`: `True` when the TV must be paired again before a cast.
- `serial(host)` and `identify(host)`: take only an address, so at most one kind may have each.
  `serial` returns the device id for discovery. `identify` returns the friendly name when a TV is added by address.
- `close()`: shutdown.

The controller's other methods are listed in `TvController` in `tv.py`.

## Discovery

- `probe` functions are plain functions. Kinds that name the same one share it: `discovery.py` runs each
  distinct probe once per address, and every `match` reads that one reply. Apple TV and Roku both name AirPlay's
  `probe` (port 7000), so it runs once; Fire TV's `match` reads that reply too.
- Each probe takes one slot from the sweep (`async with slots`), so the sweep's socket limit holds.
- `match` is called for each kind in `DEVICES` order. The first kind that returns a `Found` owns the address,
  and the rest are not asked. A Roku with port 5555 open is a Roku, not a possible Fire TV.
- `read_id` reads the id of a known TV at one address. It takes a reserved slot, so a sweep never makes it wait.
- `ports` counts toward the sweep's connect timeout. The timeout is at most 0.8 s and shrinks so that a whole sweep
  fits 14 s: `14 * slots / (hosts * ports)`, where `ports` is the number of distinct ports over all kinds.
  A new port makes every connect timeout shorter.

## Browser file

`web/beamos_web/static/devices/<kind>.js` is loaded after `app.js`, and before the plugin scripts and
`settings.js`. It is served at `/static/devices/<name>` with the same checks as `/static/<name>`. It calls:

```js
BW.registerDevice({ kind, label, icon, playing, setup })
```

- `kind`: the same name as in Python.
- `label`: the shown name.
- `icon`: the symbol id in `index.html` without the `i-` prefix.
- `playing`: the sentence shown while the TV plays.
- `afterWait` (optional): replaces "The video then starts on <TV> by itself." while the desktop app downloads a browser.
- `setup(ui)`: called once by `settings.js`. It returns the panel `{ el, open(found), resume(), clear(), reset() }`.
  Without `resume`, the kind is added, not paired (Chromecast is added by address).
- `ui.pinPanel({ title, steps, hostHelp, note, body, unreachable, code })` builds the PIN panel that Apple TV, Roku and the Fire TV app share.
  `code: true` asks for a code of letters and digits.

Panel markup and icon symbols stay in `index.html`. An unknown kind shows the
plain TV symbol `i-tv` and the `playing` sentence of the first registered device.

Plugins cannot add a TV kind. There is no plugin hook for TV kinds.

## Add a TV kind

1. Python: create `web/beamos_web/devices/<kind>.py` with a controller class that implements `TvController`,
   and a `Device` subclass that sets `kind`, `label`, `probe` and `ports`, and implements `controller`, `match`
   and `read_id`. Add `pairing`, `hooks`, `paired` and the rest only as the kind needs them. End the module with
   `DEVICE = <Class>()`.
2. Registry: import the module in `devices/__init__.py` and add its `DEVICE` to `DEVICES` at the position that
   sets its priority.
3. Browser: create `web/beamos_web/static/devices/<kind>.js` that calls `BW.registerDevice({...})`.
4. `index.html`: add the script tag for `/static/devices/<kind>.js` between `app.js` and `settings.js`, with
   the other kinds' tags.
5. `index.html`: add the symbol `<symbol id="i-<icon>" viewBox="0 0 20 20">`, a button with class `kind-option` in
   the kind chooser (with its name and help text; `firetvapp` has none, because it is offered only where its app answers), and any panel markup the kind's `setup` looks up.
   Every id that `settings.js` looks up must exist once.
6. Tests: `tests/test_devices.py`, `tests/test_static_devices.py` and `tests/page.test.cjs` fail until steps
   1 to 5 are done; the first and last also spell out the expected kinds and their order, so add yours. Add a test module for the kind, like `tests/test_roku.py`.
7. Docs: add the kind to `README.md` (pairing, finding TVs, and real-device checks) and `SPEC.md`
   (its module section and tests).

Run the Python tests from `web/` with `python -m unittest discover -s tests -t .`, and the browser test from
the repository root with `node --test web/tests/page.test.cjs`.

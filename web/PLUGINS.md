# Plugins: the web and browser contract (API version 1)

A plugin adds to the web controller without changing its core code: a route on the Python server, a script or stylesheet on the page, or a choice beside "Paste a stream link". The relay half of a plugin is documented by the relay.

## 1. What a plugin is

A plugin is a directory. Its web half is the file `web/plugin.py` and the files in `web/static/`. A directory with no `web/` folder is ignored here.

There are two kinds:

- A **built-in** plugin is a directory in `BEAMOS_PLUGINS_DIR` (section 3). It ships with the server's image or deployment. Its error stops startup.
- An **installed** plugin is installed from the Plugins tab, from a GitHub link. It lives in the plugin store, in `installed/<name>/` under `BEAMOS_PLUGIN_STORE`. Its error is shown in the tab, and the program keeps running.

The name must match `[a-z][a-z0-9-]{0,31}`: lowercase letters, digits and hyphens, starting with a letter, at most 32 characters. A built-in directory whose name breaks this stops startup (section 4).

### The manifest

An installed plugin needs `beamos-plugin.json` at the top of its folder. A built-in plugin does not need it. Example:

```json
{
  "name": "hello",
  "title": "Hello",
  "description": "Says hello.",
  "apiVersion": 1
}
```

- `name` follows the name rule above. An update must keep the same name.
- `title` is 1 to 40 characters and not blank. `description` is optional, at most 200 characters.
- `title` and `description` have no control characters and no bidirectional text controls.
- `apiVersion` must be `1`, the version in section 5.
- Other keys are ignored.
- The file is at most 64 KiB and must not be a symbolic link.

The folder also needs `relay.cjs` (the relay half), or `web/plugin.py`, or both.

A built-in plugin's name must be different from every installed plugin's name. An installed plugin with a built-in's name is not loaded.

## 2. Trust

Plugins are the operator's own code. They run with the controller's rights and are not sandboxed. They can read every secret the controller has, including the password hash, the service token and the ADB key. Install only code you wrote or reviewed. An installed plugin is the same kind of code: the Plugins tab shows the exact commit and asks you to confirm before it installs anything. It does not ask for the password: anyone who is signed in can install code on the server, so do not leave a signed-in browser open to others.

## 3. Where they are found

Built-in plugins are read from the directory named by `BEAMOS_PLUGINS_DIR` (an absolute path). If it is not set, the directory is `plugins/` beside the package. In the container image that is `/app/plugins`.

Installed plugins are read from `installed/` under `BEAMOS_PLUGIN_STORE` (an absolute path). It is unset in a plain setup, and then installing from the tab is off.

Built-in plugins load once at startup, in name order, and there is no setting to turn one off. A missing directory means no built-in plugins, so a mistyped `BEAMOS_PLUGINS_DIR` starts without any. Plain files in the directory are ignored.

Installed plugins load at startup, after the built-in ones. From then on the tab loads, replaces and drops them while the program runs, with no restart. A built-in plugin wins a name clash. A route that clashes with core's routes or with another plugin's stops only that installed plugin, and the tab says so.

## 4. What stops startup

A built-in plugin's error stops startup. An installed plugin's error never does (see the last paragraph of this section). The server prints one line on stderr that names the plugin, then exits with code 2. These are the cases:

- `BEAMOS_PLUGINS_DIR` or `BEAMOS_PLUGIN_STORE` is not an absolute path.
- `Can't read the plugins directory`: the directory cannot be listed, for example because the path is a file.
- `Plugin '<name>' has a bad name`: a directory name breaks the name rule.
- `Plugin <name> has a symlink that leaves the plugins directory`: the plugin, its `web/`, its `plugin.py` or its `static/` points outside the plugins directory.
- `Plugin <name> is not a directory`: the entry is a symlink to a file.
- `Plugin <name> has no web/plugin.py`.
- `Plugin <name> needs plugin API version <n>, this server has 1`.
- `Plugin <name> has no setup function`, or `Plugin <name>: setup must return None`.
- `Plugin <name> failed to load: <error>`: the file raised an error while it loaded or while `setup` ran. This includes a bad argument to an `api` method, which raises `ValueError`.
- `Plugin <name>: route <METHOD> <path> clashes with <owner> <path>`: section 5 explains the clash rule.
- `Plugin <name>: route <METHOD> <path> can't be added`.

An installed plugin that fails at startup is left out. The other plugins load, and the tab shows the error under the plugin's name, without server paths or secrets. If the plugin store can't be used (for example, its folder is not writable), the program starts with installing off, and the tab says so.

## 5. The Python `api`

A plugin's `web/plugin.py` has `API_VERSION = 1` and a function `def setup(api) -> None`. Core calls `setup` once at startup with an `api` object that has:

| Name | Use |
|---|---|
| `api.name` | The plugin's name. |
| `api.add_route(method, path, handler)` | `method` is one of `GET`, `POST`, `PUT`, `PATCH`, `DELETE`. `path` starts with `/api/` and has plain segments, or `{name}` for one segment. `handler` is `async def handler(request) -> aiohttp.web.Response`. |
| `api.add_css(name)`, `api.add_js(name)` | `name` is a file directly inside `web/static/`, ending in `.css` or `.js`. It is added to the page (section 6). |
| `api.error(status, code, message, headers=None)` | A JSON error response in core's form: `{"error": {"code", "message"}}`. |
| `await api.read_json(request)` | The request body as a JSON object. Anything else gets core's `400 bad_request`. |
| `api.relay(method, path, **kwargs)` | The authenticated call to the relay, as an async context manager: `async with api.relay("GET", "/x") as resp:`. The timeout is 5 s and redirects are not followed. `kwargs` go to aiohttp, for example `json=` or `params=`. |
| `api.RelayError(code, status=None, retry_after=None)` | The exception for a relay failure. |
| `api.relay_failed(failure)` | Core's `502` response for a `RelayError`. |

Core does these checks for every plugin route before the handler runs, and a plugin cannot switch them off:

- The session is checked first.
- For every method except `GET`, the `Origin` header is checked, then the CSRF token.

Also, for every response:

- The security headers are added. A route may set its own `Cache-Control`; otherwise it is `no-store`.
- A request body over 16 KiB is refused with `413`.

`api.relay` works only while a request is being handled. It is not available in `setup`.

Errors other than `RelayError` (`aiohttp.ClientError`, `TimeoutError` and `OSError`) are the plugin's to catch. Core turns a `RelayError` into a response only when the plugin passes it to `api.relay_failed`.

A plugin may import the standard library and aiohttp. It must not import `beamos_web`. Its Python is one file, `plugin.py`, and it cannot import other files from its own directory.

Route clash rule: two routes clash when they have the same method and paths of the same length whose segments are equal in every position, where a `{name}` segment matches any segment. This applies to routes of the same plugin and to core's routes, so a plugin cannot replace a core route. Core's routes are added first, so a clash with them stops startup.

Installed plugins are loaded, replaced and dropped while the program runs. Each install or update runs `setup` again for the updated version, and there is no close hook. So `setup` must not start anything that keeps running after the plugin is gone: no background task, timer or thread. When a plugin is replaced or removed, its routes and files stop answering at once. A request that was already running finishes with the code it started with.

Example plugin, `plugins/example/web/plugin.py`:

```python
"""Example plugin: one POST route and one script."""

from aiohttp import web

API_VERSION = 1


def setup(api) -> None:
    async def hello(request: web.Request) -> web.Response:
        body = await api.read_json(request)
        return web.json_response({"hello": str(body.get("name", ""))[:40]})

    api.add_route("POST", "/api/example/hello", hello)
    api.add_js("example.js")
```

The browser calls it with `BW.request("POST", "/api/example/hello", { name: "x" })`, which sends the CSRF token.

## 6. Files

Files in `web/static/` of a plugin are served at `/plugins/<name>/<file>`. Their names and extensions follow the same rules as core's `/static/`: `.js`, `.css`, `.svg`, `.png`, `.webp` and `.woff2` only, a regular file directly inside `static/`, and no `..`. They need no session. Other extensions give `404`.

On the page, plugin stylesheets come after core's stylesheet. Plugin scripts come after `app.js` and the TV kinds' device files in `/static/devices/`, and before `settings.js`, in load order and then the order of `add_js` calls. Scripts use `defer`. The device files are core's, not a plugin's, and this does not change the plugin contract.

After an install, update or removal from the Plugins tab, the page reloads, so the scripts and styles it loads are the ones of the plugins that are installed. A script that was already running cannot be unloaded, which is why the reload is needed.

The Content Security Policy is unchanged: no inline script or style, and no outside hosts.

## 7. Browser

A plugin adds a tab to the Watch page, after "Stream link", with `BW.registerSource({ id, label, readyHint, mount(side, main) })`. Call it while the script loads.

- `id` matches `[a-z][a-z0-9-]*`, must be unique, and cannot be `link`. A bad id throws an error.
- `mount(side, main)` runs at once, before the two containers are in the page. Keep the node references it is given. Do not use `getElementById` for them. If `mount` throws, nothing is added.
- `label` is the tab's text. Tabs are in registration order. A long label wraps in the sidebar (1024 px and wider) and makes the row scroll below that width.
- Only the selected tab shows, at every width. Both containers are in the source's own panel: `side` first and `main` under it, each as wide as the panel. An empty container leaves no gap. The panel is hidden, not rebuilt, when another tab is chosen.
- The panel and everything around it are not scroll containers, so `position: sticky` works against the page. The page header covers the top 56 px.
- The tab's address is `#/watch/<id>`. `#/` opens the last tab used in this browser, else the first registered source.
- `readyHint` is optional. The idle status card reads "`<readyHint>` or paste a stream link." When no source gives one, it reads "Paste a stream link." The first source in registration order that gives one wins. A missing, empty or non-string `readyHint` counts as not given. It is shown as text, never as HTML.
- Without any source there is one column and no tab list.

Other members of `BW` that a plugin may use, from `app.js`:

| Member | Use |
|---|---|
| `BW.request(method, path, body, signal)` | A call to the browser API. It sends the CSRF token on every method except `GET`. Returns `{status, headers, data}`. |
| `BW.errorMessage(res, fallback)`, `BW.errorCode(res)` | The error message or code of a response. |
| `BW.setError(node, input, message)` | Shows or clears an error next to a field or control. An empty message hides it. |
| `BW.unauthorized()` | Shows the sign-in view. Call it when a request answers `401`. |
| `BW.startCast(body, ui)` | Starts a cast. `body` is `{ choiceId }` or `{ url }`. `ui` is `{ button, error }`. It goes to what is chosen in `Cast to`, a TV or this browser. It returns `false` when a cast is already starting. |
| `BW.castActive()` | True while the chosen target is taken. Always false for this browser, also while a TV plays. |
| `BW.selectedTv()`, `BW.tvs` | What is chosen for the next cast, and the saved TVs. The chosen one can also be this browser: `{id: "@device", name: "This device", kind: "browser"}`, which is never in `BW.tvs`. |
| `BW.openPicker("target", opener)` | Opens the TV picker for the next cast from `opener`. Use `"move"` only for moving a cast. |
| `BW.formatAge(seconds)` | A short text for an age, such as "just now", "5 min" or "2 h 3 min". |
| `BW.reducedMotion()` | True when the person asks for reduced motion. |

`choiceId` is an opaque 32-character lowercase hex value that the relay resolves. Core checks its shape in `POST /api/cast`.

Document events, dispatched on `document`:

- `bw:signedin`: the session started.
- `bw:signedout`: the session ended. Everything a plugin shows must be cleared here.
- `bw:view`: `detail.view` is `"watch"`, `"settings"` or `"plugins"`. For `"watch"`, `detail.tab` is the selected tab: a source's id, or `"link"`. It also fires, with `"watch"`, each time the tab changes.
- `bw:tvs`: the saved TV list or the chosen target changed.
- `bw:cast`: `detail.active` is what `BW.castActive()` returns. It also fires when the chosen target changes.

The sprite symbols and CSS tokens in `index.html` and `app.css` may be used.

## 8. Images

The core web image has no plugin. An image that adds one copies the plugin's web half to `/app/plugins/<name>`, owned by root and not writable by uid 10001.

## 9. Development and tests

Run the development server from `web/` with the repository's plugins:

```sh
cd web
.venv/bin/python -m tests.devserver --plugins ../plugins
```

A plugin can add dev scenarios with a hook file, `web/tests/dev.py`, inside its own directory. The server loads each plugin's hook by path. The hook defines `RelayMixin`, a class mixed into the fake relay; `SCENARIOS`, a tuple of extra scenario names; and `prepare(relay, scenario)`, which sets the fake relay up for a scenario.

A plugin's Python tests run from core's `web/` directory, so that `beamos_web` and core's `tests` package can be imported. Put the plugin's test folder on `PYTHONPATH`, for example:

```sh
cd web
PYTHONPATH=../plugins/<name>/web/tests .venv/bin/python -m unittest test_<module>
```

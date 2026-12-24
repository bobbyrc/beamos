"""Loads the operator's plugins (PLUGINS.md). They are trusted code: they run with this program's rights."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import inspect
import os
import re
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from aiohttp.web import Request, UrlDispatcher

from beamos_web.config import ConfigError
from beamos_web.relay import RelayError

API_VERSION = 1
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
PLUGIN_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]*|\{[A-Za-z_][A-Za-z0-9_]*\}")
_LEAVES = "has a symlink that leaves the plugins directory"


class PluginError(ConfigError):
    """A plugin that must stop startup; the message is one line and names the plugin."""


def store_dir(env: Mapping[str, str]) -> Path | None:
    value = env.get("BEAMOS_PLUGIN_STORE", "")
    if not value:
        return None
    if not os.path.isabs(value) or "\0" in value:
        raise ConfigError("BEAMOS_PLUGIN_STORE must be an absolute path")
    return Path(value)


def plugins_dir(env: Mapping[str, str]) -> Path:
    value = env.get("BEAMOS_PLUGINS_DIR", "")
    if value:
        if not os.path.isabs(value) or "\0" in value:
            raise ConfigError("BEAMOS_PLUGINS_DIR must be an absolute path")
        return Path(value)
    return Path(__file__).resolve().parent.parent / "plugins"


def file_in(directory: Path, name: str) -> Path | None:
    """The file `name` directly inside `directory`; None for a name or symlink that points anywhere else."""
    if not FILE_NAME.fullmatch(name) or ".." in name:
        return None
    path = directory / name
    if not path.is_file() or path.resolve().parent != directory.resolve():
        return None
    return path


class _Source(importlib.machinery.SourceFileLoader):
    """Compiles the plugin from its source every time: a cached __pycache__ could run old or foreign code."""

    def get_code(self, fullname):
        return self.source_to_code(self.get_data(self.path), self.path)


class PluginApi:
    """What one plugin may use; the names are the contract in PLUGINS.md."""

    RelayError = RelayError

    def __init__(self, name: str, static: Path, *, error: Callable, read_json: Callable,
                 relay: Callable, relay_failed: Callable):
        self.name = name
        self.static = static
        self.error = error
        self.read_json = read_json
        self.relay = relay
        self.relay_failed = relay_failed
        self.routes: list[tuple[str, str, Callable]] = []
        self.css: list[str] = []
        self.js: list[str] = []
        self._module = None

    def add_route(self, method: str, path: str, handler: Callable) -> None:
        if method not in METHODS:
            raise ValueError(f"method {method!r} is not one of {METHODS}")
        if not isinstance(path, str) or not path.startswith("/api/") or not all(
            _SEGMENT.fullmatch(segment) for segment in path[1:].split("/")
        ):
            raise ValueError(f"path {path!r} must start with /api/ and use plain segments")
        if not inspect.iscoroutinefunction(handler):
            raise ValueError("the handler must be an async def function")
        self.routes.append((method, path, handler))

    def add_css(self, name: str) -> None:
        self._add_asset(name, ".css", self.css)

    def add_js(self, name: str) -> None:
        self._add_asset(name, ".js", self.js)

    def _add_asset(self, name: str, suffix: str, into: list[str]) -> None:
        if not isinstance(name, str) or not name.endswith(suffix) or file_in(self.static, name) is None:
            raise ValueError(f"{name!r} is not a {suffix} file in the plugin's static folder")
        into.append(name)


def load_plugin(root: Path, name: str, helpers: dict[str, Any]) -> PluginApi | None:
    if not PLUGIN_NAME.fullmatch(name):  # a name with a slash would make a path outside the root
        raise PluginError(f"Plugin {name!r} has a bad name")
    root = root.resolve()
    return _load_one(root, root / name, helpers)


def load_plugins(directory: Path | None, **helpers: Any) -> list[PluginApi]:
    if directory is None:
        return []
    try:
        root = directory.resolve()
        entries = sorted(root.iterdir(), key=lambda entry: entry.name)
    except FileNotFoundError:
        return []
    except (OSError, RuntimeError):  # RuntimeError: a symlink loop
        raise PluginError("Can't read the plugins directory")
    apis = []
    for entry in entries:
        api = _load_one(root, entry, helpers)
        if api is not None:
            apis.append(api)
    return apis


def _load_one(root: Path, entry: Path, helpers: dict[str, Any]) -> PluginApi | None:
    name = entry.name
    try:
        if not (entry.is_dir() or entry.is_symlink()):
            return None  # README, .DS_Store and other plain files
        if not PLUGIN_NAME.fullmatch(name):
            raise PluginError(f"Plugin {name!r} has a bad name")
        return _load(root, entry, name, helpers)
    except PluginError:
        raise
    except (Exception, SystemExit) as exc:
        message = " ".join(str(exc).split())
        raise PluginError(f"Plugin {name} failed to load: {type(exc).__name__}: {message}") from exc


def _load(root: Path, entry: Path, name: str, helpers: dict[str, Any]) -> PluginApi | None:
    def escapes(path: Path) -> bool:
        return not path.resolve().is_relative_to(root)

    if escapes(entry):
        raise PluginError(f"Plugin {name} {_LEAVES}")
    if not entry.is_dir():
        raise PluginError(f"Plugin {name} is not a directory")
    web = entry / "web"
    if not os.path.lexists(web):
        return None  # a plugin with no web half is not ours to load
    if any(escapes(path) for path in (web, web / "plugin.py", web / "static")):
        raise PluginError(f"Plugin {name} {_LEAVES}")
    plugin_py = web / "plugin.py"
    if not plugin_py.is_file():
        raise PluginError(f"Plugin {name} has no web/plugin.py")

    module_name = _module_name(name)
    spec = importlib.util.spec_from_file_location(module_name, plugin_py, loader=_Source(module_name, str(plugin_py)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)

    found = getattr(module, "API_VERSION", None)
    if found != API_VERSION:
        raise PluginError(f"Plugin {name} needs plugin API version {found!r}, this server has {API_VERSION}")
    setup = getattr(module, "setup", None)
    if not callable(setup):
        raise PluginError(f"Plugin {name} has no setup function")
    api = PluginApi(name, web / "static", **helpers)
    api._module = module
    result = setup(api)
    if result is not None:
        close = getattr(result, "close", None)  # an `async def setup` leaves a coroutine behind
        if close is not None:
            close()
        raise PluginError(f"Plugin {name}: setup must return None")
    return api


def _module_name(name: str) -> str:
    return "beamos_plugin_" + name.replace("-", "_")


def _overlap(a: str, b: str) -> bool:
    left, right = a.split("/"), b.split("/")
    return len(left) == len(right) and all(
        x == y or x.startswith("{") or y.startswith("{") for x, y in zip(left, right)
    )


def register_routes(router: Any, plugins: list[PluginApi], guard: Callable, core: Any = None) -> None:
    owner = router if core is None else core
    taken = [(route.method, route.resource.canonical, "Beamos") for route in owner.routes()
             if route.resource is not None]
    for api in plugins:
        for method, path, handler in api.routes:
            for taken_method, taken_path, owner in taken:
                if taken_method == method and _overlap(path, taken_path):
                    raise PluginError(f"Plugin {api.name}: route {method} {path} clashes with {owner} {taken_path}")
            try:
                if method == "GET":
                    router.add_get(path, guard(method, handler))
                else:
                    router.add_route(method, path, guard(method, handler))
            except ValueError:
                raise PluginError(f"Plugin {api.name}: route {method} {path} can't be added")
            taken.append((method, path, f"plugin {api.name}"))


def add_tags(page: str, plugins: list[PluginApi]) -> str:
    # Plugin scripts go after the device files and before settings.js, which uses the devices they register.
    head, app_js, rest = page.partition('  <script src="/static/app.js" defer></script>\n')
    settings, settings_js, end = rest.partition('  <script src="/static/settings.js" defer></script>\n')
    css = "".join(f'  <link rel="stylesheet" href="/plugins/{api.name}/{file}">\n'
                  for api in plugins for file in api.css)
    js = "".join(f'  <script src="/plugins/{api.name}/{file}" defer></script>\n'
                 for api in plugins for file in api.js)
    return head + css + app_js + settings + js + settings_js + end


class LivePlugins:
    """The plugins running now. aiohttp freezes an application's router when it starts, so plugin routes
    live in a router of their own, and show() replaces that whole router at once."""

    def __init__(self, core: UrlDispatcher, guard: Callable, page: str, builtin: list[PluginApi]):
        self._core = core
        self._guard = guard
        self._page_text = page
        self.builtin = builtin
        self.installed: dict[str, PluginApi] = {}
        self.show({})

    def show(self, installed: dict[str, PluginApi]) -> None:
        plugins = [*self.builtin, *installed.values()]
        router = UrlDispatcher()
        register_routes(router, plugins, self._guard, core=self._core)  # a clash raises before anything changes

        for name in self.installed.keys() - installed.keys():
            sys.modules.pop(_module_name(name), None)
        for api in plugins:
            if api._module is not None:
                sys.modules[_module_name(api.name)] = api._module
        ordered = [*self.builtin, *(installed[name] for name in sorted(installed))]
        self.installed = dict(installed)
        self._router = router
        self.static = {api.name: api.static for api in plugins}
        self.page = add_tags(self._page_text, ordered).encode("utf-8")

    async def resolve(self, request: Request) -> Any:
        return await self._router.resolve(request)

import re
from pathlib import Path
from unittest import TestCase

from beamos_web.devices import DEVICES, KINDS

STATIC_DIR = Path(__file__).resolve().parent.parent / "beamos_web" / "static"


class StaticMarkupTests(TestCase):
    def setUp(self):
        self.html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    def device_files(self):
        return sorted((STATIC_DIR / "devices").glob("*.js"))

    def test_settings_js_looks_up_only_ids_that_exist(self):
        js = "".join((STATIC_DIR / name).read_text(encoding="utf-8")
                     for name in ["settings.js", "plugins.js"]
                     + [f.relative_to(STATIC_DIR).as_posix() for f in self.device_files()])
        ids = set(re.findall(r'\$\("([^"]+)"\)', js)) | set(re.findall(r'getElementById\("([^"]+)"\)', js))
        self.assertTrue(ids)
        for node_id in sorted(ids):
            self.assertIn('id="%s"' % node_id, self.html, node_id)

    def test_every_kind_has_a_symbol(self):
        for kind in KINDS:
            icon = re.search(r'icon: "(\w+)"', (STATIC_DIR / "devices" / f"{kind}.js").read_text(encoding="utf-8"))
            self.assertIn('<symbol id="i-%s"' % (icon[1] if icon else kind), self.html, kind)

    def test_find_panel_has_its_markup(self):
        for node_id in ("find-panel", "find-title", "find-status", "find-spinner", "find-list", "find-error",
                        "find-tips", "find-fire", "find-network-list", "find-network-open", "find-network-form",
                        "find-first", "find-network", "find-network-error", "find-network-submit",
                        "find-network-cancel", "find-again", "find-manual", "find-cancel", "fire-setup"):
            self.assertEqual(self.html.count('id="%s"' % node_id), 1, node_id)

    def test_roku_panel_has_its_markup(self):
        for node_id in ("roku-start", "pair-step1-title", "pair-step1-count", "pair-roku-note"):
            self.assertEqual(self.html.count('id="%s"' % node_id), 1, node_id)

    def test_no_inline_style_or_script_and_no_markup_strings(self):
        # CSP: no inline style attributes or inline script; rows are built with DOM calls, not HTML strings.
        self.assertNotIn(" style=", self.html)
        self.assertNotIn("<script>", self.html)
        for path in [STATIC_DIR / "settings.js", STATIC_DIR / "plugins.js", STATIC_DIR / "app.js"] + self.device_files():
            js = path.read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", js, path.name)

    def test_one_device_file_per_kind_and_each_registers_its_kind(self):
        self.assertEqual({f.stem for f in self.device_files()}, set(KINDS))
        for kind in KINDS:
            js = (STATIC_DIR / "devices" / f"{kind}.js").read_text(encoding="utf-8")
            self.assertIn(f'kind: "{kind}"', js, kind)

    def test_only_a_paired_kind_has_a_panel_that_resumes_a_pairing(self):
        # Without `resume` the page treats a kind as added by address, and offers no Pair again.
        for device in DEVICES:
            js = (STATIC_DIR / "devices" / f"{device.kind}.js").read_text(encoding="utf-8")
            self.assertEqual("ui.pinPanel(" in js or "resume:" in js, bool(device.pairing), device.kind)

    def test_device_scripts_load_after_app_js_and_before_settings_js(self):
        scripts = re.findall(r'<script src="(/static/[^"]+)"', self.html)
        self.assertEqual(scripts.count("/static/app.js"), 1)
        app_at = scripts.index("/static/app.js")
        settings_at = scripts.index("/static/settings.js")
        between = scripts[app_at + 1:settings_at]
        self.assertEqual(sorted(between), sorted("/static/devices/%s.js" % kind for kind in KINDS))

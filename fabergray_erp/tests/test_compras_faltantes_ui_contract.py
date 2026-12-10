# -*- coding: utf-8 -*-
"""Centro de Faltantes y Compras -- Fase 1: UI contract (source checks).

Guards the fixes found in the visual review of page/compras_faltantes:
the script is isolated in an IIFE (never overwrites the global flt/cint),
frappe.call is wrapped in a native Promise (a jQuery Deferred has no
.finally), saves of the same row are queued, the originals become what was
SENT, the server-side money parser is the only one used, and every server
string goes through esc()."""

import os
import re
import shutil
import subprocess
import unittest

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(APP, "fabrigray_erp", "page", "compras_faltantes")
# The screen is one shared component (standalone page + embedded in Jefe de Bodega).
PANEL_JS = os.path.join(APP, "public", "js", "compras_faltantes_panel.js")
PANEL_CSS = os.path.join(APP, "public", "css", "compras_faltantes_panel.css")


def _read(path):
	with open(path, encoding="utf-8") as f:
		return f.read()


class TestComprasFaltantesUIContract(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.js = _read(PANEL_JS)
		cls.css = _read(PANEL_CSS)
		cls.page_js = _read(os.path.join(PAGE, "compras_faltantes.js"))

	def test_script_is_isolated_in_iife(self):
		for name, source in (("panel", self.js), ("page", self.page_js)):
			code = re.sub(r"^\s*//.*$", "", source, flags=re.M).strip()
			head, sep, body = code.partition("(function () {")
			self.assertTrue(sep, f"{name}: the script must open an IIFE")
			self.assertEqual(head.strip(), 'frappe.provide("fabergray_erp");', f"{name}: only the namespace may live outside the IIFE")
			self.assertTrue(code.endswith("})();"), f"{name}: the script must close its IIFE")

	def test_standalone_route_kept_and_mounts_the_shared_component(self):
		self.assertIn('frappe.pages["compras-faltantes"].on_page_load', self.page_js)
		self.assertIn("new fabergray_erp.ComprasFaltantes({ parent: page.body, standalone: true })", self.page_js)
		self.assertIn("/assets/fabergray_erp/js/compras_faltantes_panel.js", self.page_js)
		self.assertIn("/assets/fabergray_erp/css/compras_faltantes_panel.css", self.page_js)
		self.assertNotIn("class ComprasFaltantes", self.page_js)  # never a second copy
		self.assertFalse(os.path.exists(os.path.join(PAGE, "compras_faltantes.css")))

	def test_grouped_by_product_by_default_and_can_be_turned_off(self):
		self.assertIn("this.agrupar = true;", self.js)
		self.assertIn('class="cf2-agrupar" ${this.agrupar ? "checked" : ""}', self.js)
		self.assertIn("this.agrupar = e.currentTarget.checked;", self.js)

	def test_embedded_mode(self):
		self.assertIn("set_tab(tab) {", self.js)
		self.assertIn("if (!this.opts.standalone) {", self.js)
		self.assertIn("this.opts.show_kpis = this.opts.standalone", self.js)
		self.assertIn('class="cf2-open-report" data-reporte="${esc(r.reporte)}"', self.js)

	def test_frappe_call_wrapped_in_native_promise(self):
		self.assertRegex(self.js, r"Promise\.resolve\(\s*frappe\.call\(")
		# A raw `frappe.call(...).then(...).finally` would crash (jQuery Deferred).
		self.assertNotRegex(self.js, r"frappe\.call\([^;]*\)\s*\.then\([^;]*\.finally")

	def test_row_saves_are_queued(self):
		self.assertIn("this._save_queue", self.js)
		self.assertIn("_save_now($tr)", self.js)

	def test_originals_are_what_was_sent(self):
		self.assertIn("dataset.original = prov)", self.js)
		self.assertIn("dataset.original = val_raw)", self.js)
		self.assertNotIn("dataset.original = $prov.val()", self.js)

	def test_only_two_editable_inputs_per_row(self):
		# shortages: only supplier + unit cost (quantity comes from the order)
		shortage = self.js.split("render_row_html(r, child) {", 1)[1].split("render_group_html(g) {", 1)[0]
		self.assertEqual(set(re.findall(r'data-col="([a-z_]+)"', shortage)), {"prov", "valor"})
		# Gestión de Bodega: the quantity to buy is typed too
		bodega = self.js.split("render_bodega_row_html(r) {", 1)[1].split("bind_bodega() {", 1)[0]
		self.assertEqual(set(re.findall(r'data-col="([a-z_]+)"', bodega)), {"cant", "prov", "valor"})

	def test_generate_button_and_double_click_guard(self):
		self.assertIn("GENERAR HOJA DE COMPRAS", self.js)
		self.assertIn("client_request_id", self.js)

	def test_no_innerhtml_from_server_without_escape(self):
		self.assertIn("function esc(", self.js)
		self.assertNotIn(".innerHTML =", self.js)

	def test_mobile_layout_rules_present(self):
		self.assertIn("@media (max-width: 760px)", self.css)
		self.assertIn(".cf2-preview-wrap", self.css)

	@unittest.skipUnless(shutil.which("node"), "node not available")
	def test_script_parses(self):
		out = subprocess.run(
			["node", "--check", PANEL_JS],
			capture_output=True,
			text=True,
		)
		self.assertEqual(out.returncode, 0, out.stderr)
		out = subprocess.run(["node", "--check", os.path.join(PAGE, "compras_faltantes.js")], capture_output=True, text=True)
		self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
	unittest.main()

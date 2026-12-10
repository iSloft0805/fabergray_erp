# -*- coding: utf-8 -*-
"""Jefe de Bodega -- navigation by tabs (interface only).

Header + the five KPIs, then a horizontal bar: Gestión de faltantes (default)
| Hojas de compras | Pedidos | Inventario. The purchasing tabs embed the
SAME component as /app/compras-faltantes (public/js/compras_faltantes_panel.js),
the active pick lists ("Pedidos") keep their behaviour, the redundant
"Compras de faltantes" quick button is gone and every row of the table still
reaches the previous shortage procedure (open_shortage_detail)."""

import os
import re
import shutil
import subprocess
import unittest

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JEFE = os.path.join(APP, "fabrigray_erp", "page", "jefe_de_bodega")


def _read(*parts):
	with open(os.path.join(*parts), encoding="utf-8") as f:
		return f.read()


class TestJefeBodegaTabsContract(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.js = _read(JEFE, "jefe_de_bodega.js")
		cls.css = _read(JEFE, "jefe_de_bodega.css")

	def test_tabs_in_order_and_gestion_is_the_default(self):
		keys = re.findall(r'\{ key: "([a-z]+)", label: __\("([^"]+)"\)', self.js)
		self.assertEqual(
			keys,
			[
				("gestion", "Gestión de faltantes"),
				("bodega", "Gestión de Bodega"),
				("hojas", "Hojas de compras"),
				("pedidos", "Pedidos"),
				("inventario", "Inventario"),
			],
		)
		self.assertIn('this.tab = "gestion";', self.js)

	def test_header_and_five_kpis_stay_above_the_tabs(self):
		layout = self.js.split("render_layout() {", 1)[1].split("\n\t}\n", 1)[0]
		self.assertLess(layout.index("fg-jb-top"), layout.index("fg-jb-nav"))
		self.assertIn("this.$top.html(`${this.render_force_policy()}${this.render_kpis()}`)", self.js)
		for bucket in ("pendientes", "en_alistamiento", "con_faltantes", "listos", "faltantes_abiertos"):
			self.assertIn(f'bucket: "{bucket}"', self.js)

	def test_purchasing_tabs_embed_the_shared_component_once(self):
		self.assertIn('"/assets/fabergray_erp/js/compras_faltantes_panel.js"', self.js)
		self.assertIn("standalone: false", self.js)
		self.assertEqual(self.js.count("new fabergray_erp.ComprasFaltantes("), 1)
		self.assertNotIn("guardar_plan", self.js)  # no duplicated purchasing logic
		self.assertNotIn("generar_hoja", self.js)
		self.assertIn("this.panel.set_tab(tab)", self.js)
		self.assertIn('const JB_PURCHASE_TABS = ["gestion", "bodega", "hojas"];', self.js)
		# a refresh never destroys the component (selection/edits survive)
		body = self.js.split("render_body() {", 1)[1].split("\n\t}\n", 1)[0]
		self.assertNotIn("this.$body.html(", body)

	def test_attention_cards_replaced_but_detail_still_reachable(self):
		self.assertNotIn("render_attention_section", self.js)
		self.assertNotIn("get_open_shortage_reports", self.js)
		self.assertIn("on_open_report: (reporte) => this.open_shortage_detail(reporte)", self.js)
		self.assertIn('frappe.set_route("Form", "Reporte de Faltante", status.shortage_report)', self.js)
		self.assertIn('this.call("receive_shortage_purchase", {', self.js)

	def test_orders_tab_keeps_the_active_pick_lists(self):
		self.assertIn('.fg-jb-pane[data-pane="pedidos"]\').html(this.render_active_section())', self.js)
		self.assertIn('frappe.set_route("Form", "Pick List", name)', self.js)

	def test_inventory_tab_opens_the_existing_pages(self):
		self.assertIn('card("inventario", "package"', self.js)
		self.assertIn('card("almacenes", "house"', self.js)
		self.assertIn("frappe.set_route($(e.currentTarget).data(\"route\"))", self.js)

	def test_redundant_quick_button_removed_and_others_kept(self):
		self.assertNotIn('data-quick="purchases"', self.js)
		self.assertNotIn('frappe.set_route("compras-faltantes")', self.js)
		for quick in ("pick_lists", "shortage_reports", "inventory", "warehouses", "reports"):
			self.assertIn(f'data-quick="{quick}"', self.js)
		self.assertIn('data-action="validate_resolved_shortages"', self.js)

	def test_mobile_tab_bar_scrolls_instead_of_wrapping(self):
		self.assertIn("flex-wrap: nowrap;", self.css)
		self.assertIn("overflow-x: auto;", self.css)
		self.assertIn("@media (max-width: 760px)", self.css)

	@unittest.skipUnless(shutil.which("node"), "node not available")
	def test_script_parses(self):
		out = subprocess.run(["node", "--check", os.path.join(JEFE, "jefe_de_bodega.js")], capture_output=True, text=True)
		self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
	unittest.main()

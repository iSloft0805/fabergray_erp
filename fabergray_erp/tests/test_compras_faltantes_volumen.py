# -*- coding: utf-8 -*-
"""Centro de Faltantes y Compras -- Fase 1, volume: 100 and 1.000 open
shortages (server-side pagination, consolidated view, select-all, KPI
summary) and purchase sheets of 10, 50 and 100 products (generation,
print HTML: one header row repeated by the print engine, one checkbox per
consolidated row, exact budget). Timings are printed for the report.

Set FG_CF_EXPORT_DIR to also write each sheet's HTML there (used to render
the review PDFs)."""

import os
import time

import frappe
from frappe.utils import flt

from fabergray_erp import compras_faltantes_service as svc
from fabergray_erp.api import compras_faltantes as api
from fabergray_erp.tests.test_compras_faltantes_fase1 import ComprasTestBase

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []

SUPPLIERS = ("Distribuidora Andina", "Plásticos el Siglo", "Distribuciones Castro", "Suministros del Oriente", "Ferretería Central")
PRODUCTS = (
	"CAFÉ SELLO ROJO X 450 g INSTITUCIONAL",
	"AZÚCAR MORENA X 1000 g",
	"ENVASE DOSIFICADOR 810 ML CON PISTOLA INDUSTRIAL",
	"PAQUETE BOLSA 90X150 FABOL X 10 UND NEGRA",
	"JABÓN AGENTEX X 1000 g",
	"DESENGRASANTE INDUSTRIAL GALÓN 3.785 L",
	"TOALLA DE MANOS Z BLANCA X 150 HOJAS",
	"LIMPIADOR MULTIUSOS LAVANDA X 2 L",
)


class TestComprasFaltantesVolumen(ComprasTestBase):
	timings = {}

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.items = []
		for i in range(40):
			code = f"FGCF-{cls.sfx}-V{i:03d}"
			cls.world.item(code)
			frappe.db.set_value("Item", code, "item_name", f"{PRODUCTS[i % len(PRODUCTS)]} V{i:03d}")
			cls.items.append(code)
		# 10 orders x 40 lines: the shortages below reuse these lines.
		cls.orders = []
		for c in range(10):
			customer = cls.world.customer(f"FGCF {cls.sfx} Volumen {c:02d}").name
			so = cls.world.multi_item_sales_order(
				customer, [{"item_code": code, "warehouse": cls.wh, "qty": 5, "rate": 100} for code in cls.items]
			)
			cls.orders.append((so, {row.item_code: row.name for row in so.items}))
		cls.reports = []
		started = time.monotonic()
		for n in range(1000):
			so, rows = cls.orders[n % 10]
			code = cls.items[n % 40]
			cls.reports.append(
				cls.world.shortage_report(
					item_code=code,
					warehouse=cls.wh,
					sales_order=so.name,
					sales_order_item=rows[code],
					qty_solicitada=(n % 4) + 1,
					qty_disponible=0,
					detected_by="Fulfillment Engine",
				).name
			)
		cls.timings["crear 1000 reportes (+gestión automática)"] = time.monotonic() - started
		cls.gestiones = dict(
			frappe.db.sql(
				"SELECT reporte, name FROM `tabGestion Faltante` WHERE reporte IN %s", [tuple(cls.reports)]
			)
		)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		lines = [f"{k}: {v:.3f} s" for k, v in cls.timings.items()]
		print("\nTIEMPOS:\n  " + "\n  ".join(lines))
		export = os.environ.get("FG_CF_EXPORT_DIR")
		if export:
			with open(os.path.join(export, "tiempos_volumen.txt"), "w") as f:
				f.write("\n".join(lines) + "\n")
		super().tearDownClass()

	def _timed(self, label, fn):
		started = time.monotonic()
		result = fn()
		self.timings[label] = time.monotonic() - started
		return result

	def _plan_all(self, reports):
		frappe.set_user(self.jefe)
		rows = []
		for i, report in enumerate(reports):
			rows.append(
				{
					"name": self.gestiones[report],
					# 40 products x 5 suppliers = 200 distinct (product,
					# supplier, value) references; each repeats every 200
					# shortages (consolidated on the printed sheet).
					"proveedor_texto": SUPPLIERS[(i // 40) % len(SUPPLIERS)],
					"valor_unitario_estimado": 1000 + (i % 40) * 250 + ((i // 40) % 5) * 50,
				}
			)
		saved = 0
		for start in range(0, len(rows), 200):
			saved += len(api.guardar_plan(rows[start : start + 200])["saved"])
		frappe.set_user("Administrator")
		return saved

	def test_01_every_report_got_its_gestion(self):
		self.assertEqual(len(self.gestiones), 1000)

	def test_02_lists_100_and_1000(self):
		frappe.set_user(self.jefe)
		for size in (100, 1000):
			# 1000: every shortage of this run; 100: one customer's shortages.
			filters = {"txt": self.sfx} if size == 1000 else {"txt": f"FGCF {self.sfx} Volumen 03"}
			first = self._timed(f"lista {size} - página 1 (100 filas)", lambda: api.get_gestiones(filters, 0, 100))
			self.assertEqual(first["total"], size)
			self.assertEqual(len(first["rows"]), 100)
			last_start = (first["total"] - 1) // 100 * 100
			last = self._timed(f"lista {size} - última página", lambda: api.get_gestiones(filters, last_start, 100))
			self.assertEqual(len(last["rows"]), first["total"] - last_start)
			grouped = self._timed(f"lista {size} - agrupada por producto", lambda: api.get_gestiones(filters, 0, 100, 1))
			self.assertTrue(all(len({r["stock_uom"] for r in g["rows"]}) == 1 for g in grouped["groups"]))
		self.assertEqual(api.get_gestiones({"txt": self.sfx}, 0, 20)["total"], 1000)
		grouped = api.get_gestiones({"txt": self.sfx}, 0, 100, 1)
		self.assertEqual(grouped["total"], 40)
		self.assertEqual(sum(len(g["rows"]) for g in grouped["groups"]), 1000)
		self._timed("resumen KPI", api.get_resumen)

	def test_03_plan_1000_select_all_and_sheets_10_50_100(self):
		saved = self._timed("guardar plan 1000 filas (5 lotes de 200)", lambda: self._plan_all(self.reports))
		self.assertEqual(saved, 1000)
		frappe.set_user(self.jefe)
		sel = self._timed("seleccionar todos los preparados (1000)", lambda: api.get_seleccionables({"txt": self.sfx}))
		self.assertEqual(len(sel["items"]), 500)  # capped to one sheet's maximum
		frappe.set_user("Administrator")

		export = os.environ.get("FG_CF_EXPORT_DIR")
		used = set()
		for products in (10, 50, 100):
			# `products` distinct printed references: pick shortages of
			# distinct (item, supplier) pairs, plus repeats of the same pair
			# for other customers (consolidated into the same row).
			chosen, keys = [], set()
			for i, report in enumerate(self.reports):
				if self.gestiones[report] in used:
					continue
				g = frappe.db.get_value(
					"Gestion Faltante", self.gestiones[report], ["item_code", "proveedor_clave", "valor_unitario_estimado"]
				)
				key = tuple(g)
				if key not in keys and len(keys) >= products:
					continue
				keys.add(key)
				chosen.append(self.gestiones[report])
				if len(keys) >= products and len(chosen) >= products + 10:
					break
			used.update(chosen)
			res = self._timed(
				f"generar hoja de {products} productos ({len(chosen)} faltantes)",
				lambda: self._generate(chosen, comprador=self.comprador, observaciones=f"Hoja de prueba de volumen: {products} productos."),
			)
			hoja = frappe.get_doc("Hoja de Compras", res["name"])
			self.assertEqual(hoja.total_referencias, products)
			self.assertEqual(hoja.total_lineas, len(chosen))
			expected_budget = sum(
				flt(v)
				for v in frappe.get_all("Gestion Faltante", filters={"name": ["in", chosen]}, pluck="valor_total_estimado")
			)
			self.assertAlmostEqual(flt(hoja.presupuesto_total), expected_budget, places=2)
			html = self._timed(f"render HTML hoja {products}", lambda: svc.render_sheet_html(hoja))
			self.assertEqual(html.count('class="chk"'), products)
			# one table per supplier: its header (with the supplier's name)
			# repeats when that supplier's list continues on the next page
			self.assertEqual(html.count("<thead>"), hoja.total_proveedores)
			self.assertIn("display: table-header-group", html)
			self.assertIn(svc.fmt_money(hoja.presupuesto_total), html)
			if export:
				with open(os.path.join(export, f"hoja_{products}_productos.html"), "w") as f:
					f.write(html)
		# every shortage is in at most one active sheet
		dupes = frappe.db.sql(
			"""SELECT bloqueo_activo, COUNT(*) FROM `tabHoja de Compras Linea`
			WHERE IFNULL(bloqueo_activo, '') != '' GROUP BY bloqueo_activo HAVING COUNT(*) > 1"""
		)
		self.assertEqual(dupes, ())

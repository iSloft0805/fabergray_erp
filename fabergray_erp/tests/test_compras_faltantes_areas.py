# -*- coding: utf-8 -*-
"""Gestión de faltantes -- areas LÍQUIDOS / VARIOS and ENVIAR A PRODUCCIÓN.

Area = first word of the product name (cuñete, galón, litro, botella,
envase, muestra, esencia; "PROMO GALÓN ..." too); the SQL filter and the
Python label are the same rule. VARIOS is the published purchase table,
unchanged. In LÍQUIDOS a shortage can be sent to Producción without supplier
or price: the EXISTING routing (production_service.route_shortage) creates
or reuses the Work Order only for a product set up to be manufactured (policy
Manufacture + BOM) -- projections only, never a Stock Entry / Stock Ledger /
GL movement -- and otherwise only marks it "Enviado a producción". It can be
returned to purchase while no Work Order is active."""

import re
import uuid

import frappe
from frappe.utils import flt

from fabergray_erp import compras_faltantes_service as svc
from fabergray_erp.api import compras_faltantes as api
from fabergray_erp.api import produccion as prod_api
from fabergray_erp.tests import fixtures as fx
from fabergray_erp.tests.test_compras_faltantes_fase1 import ComprasTestBase

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []


class TestComprasFaltantesAreas(ComprasTestBase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.wh_raw = cls.world.warehouse(f"FGCF {cls.sfx} MP").name
		cls.raw = cls.world.item(f"FGCF-{cls.sfx}-RAW", default_material_request_type="Purchase").name
		cls.produccion = cls.world.user(f"fgcf-{cls.sfx.lower()}-prod@example.com", ["Producción"], "Operario Producción")
		cls.jefe_produccion = cls.world.user(f"fgcf-{cls.sfx.lower()}-jprod@example.com", ["Jefe de Producción"])
		cls.more_customers = [cls.world.customer(f"FGCF {cls.sfx} Cliente X{i}").name for i in range(5)]

	# -- helpers ---------------------------------------------------------------------

	def _as(self, user, fn, *args, **kwargs):
		frappe.set_user(user)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	def _list(self, area, view="por_gestionar", agrupar=False, txt=None):
		filters = {"area": area, "view": view, "txt": txt or self.sfx}
		return self._as(self.jefe, api.get_gestiones, filters, 0, 100, 1 if agrupar else 0)

	def _send(self, gestiones, user=None):
		return self._as(user or self.jefe, api.enviar_a_produccion, gestiones)

	def _ledger_counts(self):
		return tuple(frappe.db.count(dt) for dt in ("Stock Entry", "Stock Ledger Entry", "GL Entry"))

	def _manufactured(self, label):
		"""A liquid set up to be made in-house: policy Manufacture, finished
		goods into the shortage's warehouse, a BOM whose component has a source."""
		item = self._item(label)
		frappe.db.set_value("Item", item, "default_material_request_type", "Manufacture")
		doc = frappe.get_doc("Item", item)
		doc.append("item_defaults", {"company": fx.COMPANY, "default_warehouse": self.wh})
		doc.save()
		currency = frappe.db.get_value("Company", fx.COMPANY, "default_currency")
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": item,
				"quantity": 1,
				"company": fx.COMPANY,
				"currency": currency,
				"conversion_rate": 1,
				"items": [{"item_code": self.raw, "qty": 1, "uom": fx.UOM, "rate": 10, "source_warehouse": self.wh_raw}],
			}
		)
		bom.insert()
		bom.submit()
		self.world._track(bom)
		return item

	def _track_work_order(self, name):
		if name and ("Work Order", name) not in self.world._created:
			self.world.track_existing("Work Order", name)

	# -- 1. the rule -----------------------------------------------------------------

	def test_01_area_rule_first_word(self):
		for name in ("CUÑETE JABON NEUTRO", "Cuñetes x 2", "GALON AMONIO", "GALÓN JABÓN", "galon x 3785", "LITRO CERA",
				"BOTELLA ALCOHOL 810ML", "ENVASE DOSIFICADOR 500 ML", "MUESTRA AMONIO", "ESENCIA Y/O FRAGANCIA 150 ml",
				"PROMO GALON LIMPIA VIDRIOS"):
			self.assertEqual(svc.area_of(name), svc.AREA_LIQUIDOS, name)
		for name in ("GALONERA PLASTICA", "CANECA PAPELERA 10 LT", "PROBETA 250 ML", "CAFE SELLO ROJO", "BOLSA 90X150",
				"AEROSOL 400ML", "", None):
			self.assertEqual(svc.area_of(name), svc.AREA_VARIOS, name)

	def test_02_sql_and_python_rule_agree_on_every_product(self):
		rows = frappe.db.sql("SELECT name, item_name FROM `tabItem`", as_dict=True)
		in_sql = set(
			frappe.db.sql(
				"SELECT name FROM `tabItem` WHERE UPPER(TRIM(item_name)) REGEXP %s", svc.AREA_LIQUIDOS_SQL, pluck=True
			)
		)
		in_py = {r.name for r in rows if svc.area_of(r.item_name) == svc.AREA_LIQUIDOS}
		self.assertEqual(in_sql, in_py)

	# -- 2. two areas, grouped by product ------------------------------------------------

	def test_03_areas_split_the_list_and_group_by_product(self):
		galon = self._item("GALON JABON COCO")
		cafe = self._item("CAFE SELLO ROJO")
		for cust in range(3):
			self._report(galon, cust + 1, customer=self.customers[cust])
		self._report(cafe, 4)
		liq = self._list("liquidos", agrupar=True)
		var = self._list("varios", agrupar=True)
		self.assertEqual([g["item_code"] for g in liq["groups"]], [galon])
		self.assertEqual([g["item_code"] for g in var["groups"]], [cafe])
		group = liq["groups"][0]
		self.assertEqual((flt(group["qty_pendiente"]), group["clientes"], len(group["rows"])), (6, 3, 3))
		self.assertTrue(all(r["area"] == "liquidos" and r["produccion"] for r in group["rows"]))
		# VARIOS: no production action at all, the purchase table as published
		self.assertTrue(all(r["area"] == "varios" and not r["produccion"] for r in var["groups"][0]["rows"]))
		# ungrouped too
		self.assertEqual({r["item_code"] for r in self._list("liquidos")["rows"]}, {galon})
		resumen = self._as(self.jefe, api.get_resumen)
		self.assertGreaterEqual(resumen["por_area"]["liquidos"], 3)
		self.assertGreaterEqual(resumen["por_area"]["varios"], 1)

	def test_04_inline_plan_and_sheet_unchanged_in_both_areas(self):
		galon = self._item("GALON DESENGRASANTE")
		r = self._report(galon, 2)
		self.assertFalse(self._plan(r.name, "Químicos del Valle", "21.500")["errors"])
		g = self._gestion(r.name)
		self.assertEqual((g.estado_compra, flt(g.valor_total_estimado)), ("Preparado para comprar", 43000))
		row = self._list("liquidos")["rows"][0]
		self.assertTrue(row["seleccionable"] and row["produccion"])  # either action
		hoja = self._generate([g.name], client_request_id=str(uuid.uuid4()))
		self.assertEqual(flt(hoja["presupuesto_total"]), 43000)
		# once on a sheet it can no longer be sent to production
		res = self._send([g.name])
		self.assertEqual((res["enviados"], res["errores"]), (0, 1))

	# -- 3. ENVIAR A PRODUCCIÓN ------------------------------------------------------------

	def test_05_liquid_without_bom_is_marked_without_work_order_or_movements(self):
		item = self._item("CUÑETE HIPOCLORITO")
		r = self._report(item, 5)
		g = self._gestion(r.name)
		before = self._ledger_counts()
		wo_before = frappe.db.count("Work Order")
		res = self._send([g.name])
		self.assertEqual((res["enviados"], res["con_orden"], res["errores"]), (1, 0, 0))
		self.assertEqual(self._ledger_counts(), before)
		self.assertEqual(frappe.db.count("Work Order"), wo_before)
		g.reload()
		self.assertEqual(g.estado_compra, "Enviado a producción")
		self.assertEqual(g.enviado_produccion_por, self.jefe)
		self.assertTrue(g.enviado_produccion_en)
		self.assertIn("Pendiente de Producción", g.resultado_produccion)
		report = frappe.get_doc("Reporte de Faltante", r.name)
		self.assertEqual((report.status, report.work_order or None), ("Abierto", None))
		# out of the purchase list, in "En producción"
		self.assertNotIn(g.name, [x["name"] for x in self._list("liquidos")["rows"]])
		row = next(x for x in self._list("liquidos", view="produccion")["rows"] if x["name"] == g.name)
		self.assertTrue(row["devolver_compra"])
		self.assertFalse(row["editable"] or row["seleccionable"] or row["produccion"])
		# no supplier/price can be typed on it, it cannot go on a sheet
		self.assertTrue(self._plan(r.name, "Alguien", 1000)["errors"])
		with self.assertRaises(frappe.ValidationError):
			self._generate([g.name], client_request_id=str(uuid.uuid4()))
		self.assertGreaterEqual(self._as(self.jefe, api.get_resumen)["en_produccion"], 1)

	def test_06_liquid_with_bom_gets_its_work_order_and_still_no_stock_movement(self):
		item = self._manufactured("GALON HIPOCLORITO 13")
		r = self._report(item, 4)
		g = self._gestion(r.name)
		before = self._ledger_counts()
		res = self._send([g.name])
		wo = res["results"][0].get("work_order")
		self._track_work_order(wo)
		self.assertEqual((res["enviados"], res["con_orden"]), (1, 1), res)
		self.assertEqual(self._ledger_counts(), before)  # submit books projections only
		work_order = frappe.get_doc("Work Order", wo)
		self.assertEqual((work_order.docstatus, work_order.production_item, flt(work_order.qty)), (1, item, 4))
		report = frappe.get_doc("Reporte de Faltante", r.name)
		self.assertEqual((report.status, report.work_order, report.procurement_route), ("En Proceso", wo, "Manufacture"))
		g.reload()
		self.assertEqual(g.estado_compra, "Enviado a producción")
		self.assertIn(wo, g.resultado_produccion)
		row = next(x for x in self._list("liquidos", view="produccion")["rows"] if x["name"] == g.name)
		self.assertFalse(row["devolver_compra"])  # cancel the Work Order in Producción first
		self.assertTrue(self._as(self.jefe, api.devolver_a_compra, [g.name])["errors"])
		# sending again never creates a second Work Order
		again = self._send([g.name])
		self.assertEqual(again["enviados"], 0)
		self.assertEqual(frappe.db.count("Work Order", {"production_item": item}), 1)

	def test_07_mass_send_is_per_shortage(self):
		ok1 = self._gestion(self._report(self._item("LITRO CERA BLANCA"), 2).name).name
		ok2 = self._gestion(self._report(self._item("BOTELLA ALCOHOL"), 3).name).name
		varios = self._gestion(self._report(self._item("TRAPERO MICROFIBRA"), 1).name).name
		res = self._send([ok1, ok2, varios])
		self.assertEqual((res["enviados"], res["errores"]), (2, 1))
		bad = next(x for x in res["results"] if x["name"] == varios)
		self.assertIn("LÍQUIDOS", bad["message"])
		self.assertEqual(frappe.db.get_value("Gestion Faltante", varios, "estado_compra"), "Pendiente de gestionar")
		self.assertEqual(
			{frappe.db.get_value("Gestion Faltante", n, "estado_compra") for n in (ok1, ok2)}, {"Enviado a producción"}
		)

	def test_08_return_to_purchase_for_an_external_purchase(self):
		r = self._report(self._item("ENVASE DOSIFICADOR 810"), 6)
		self.assertFalse(self._plan(r.name, "Plásticos el Siglo", 3800)["errors"])
		g = self._gestion(r.name)
		self._send([g.name])
		out = self._as(self.jefe, api.devolver_a_compra, [g.name], "No se fabrica: se compra")
		self.assertEqual((len(out["returned"]), out["errors"]), (1, []))
		g.reload()
		# back with its own supplier and price, ready for the sheet again
		self.assertEqual((g.estado_compra, g.proveedor_texto, flt(g.valor_unitario_estimado)), ("Preparado para comprar", "Plásticos el Siglo", 3800))
		self.assertIn("Devuelto a compra", g.resultado_produccion)
		row = next(x for x in self._list("liquidos")["rows"] if x["name"] == g.name)
		self.assertEqual(row["enviado_produccion_label"], "")  # history stays in resultado_produccion only
		self.assertIn("No se fabrica", g.resultado_produccion)
		hoja = self._generate([g.name], client_request_id=str(uuid.uuid4()))
		self.assertEqual(flt(hoja["presupuesto_total"]), 22800)

	def test_09_report_solved_another_way_wins(self):
		r = self._report(self._item("MUESTRA AMONIO"), 1)
		g = self._gestion(r.name)
		self._send([g.name])
		report = frappe.get_doc("Reporte de Faltante", r.name)
		report.status = "Resuelto"
		report.resolution_note = "Llegó por traslado"
		report.save()
		g.reload()
		self.assertEqual(g.estado_compra, "Solucionado")
		self.assertTrue(self._as(self.jefe, api.devolver_a_compra, [g.name])["errors"])

	# -- 4. access ---------------------------------------------------------------------------

	def test_10_only_jefe_de_bodega_or_system_manager_and_post_only(self):
		g = self._gestion(self._report(self._item("ESENCIA LAVANDA"), 1).name).name
		for user in (self.bodega, self.comprador, self.facturacion, self.vendedora):
			with self.assertRaises(frappe.PermissionError):
				self._send([g], user=user)
			with self.assertRaises(frappe.PermissionError):
				self._as(user, api.devolver_a_compra, [g])
		self.assertEqual(frappe.db.get_value("Gestion Faltante", g, "estado_compra"), "Pendiente de gestionar")
		for fn in (api.enviar_a_produccion, api.devolver_a_compra):
			self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func.get(fn), ["POST"])
		self.assertEqual(self._send([g], user=self.sm)["enviados"], 1)

	def test_11_production_fields_closed_to_desk(self):
		g = self._gestion(self._report(self._item("CUÑETE SUAVIZANTE"), 1).name)
		g.estado_compra = "Enviado a producción"
		g.resultado_produccion = "manual"
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			g.save()

	# -- 5. UI contract ----------------------------------------------------------------------

	def test_12_ui_contract(self):
		path = frappe.get_app_path("fabergray_erp", "public", "js", "compras_faltantes_panel.js")
		with open(path, encoding="utf-8") as f:
			js = f.read()
		self.assertIn('{ key: "liquidos", label: __("LÍQUIDOS")', js)
		self.assertIn('{ key: "varios", label: __("VARIOS")', js)
		self.assertIn('area: "liquidos"', js)
		self.assertNotIn("Gestionar compra", js)  # VARIOS keeps inline editing, no extra screen
		# shortages (LÍQUIDOS and VARIOS): only supplier + unit cost are typed
		shortage = js.split("render_row_html(r, child) {", 1)[1].split("render_group_html(g) {", 1)[0]
		self.assertEqual(set(re.findall(r'data-col="([a-z_]+)"', shortage)), {"prov", "valor"})
		self.assertIn('"enviar_a_produccion"', js)
		self.assertIn('"devolver_a_compra"', js)
		# production actions only exist where the server says so (LÍQUIDOS rows)
		self.assertIn("const prod_actions = r.produccion", js)
		self.assertIn('${liquidos ? `<button type="button" class="fg-btn cf2-btn-prod cf2-to-prod-selected">', js)

	# -- 6. Producción: SOLICITUDES DE BODEGA ------------------------------------------------

	def _requests(self, user=None, item=None):
		data = self._as(user or self.produccion, prod_api.get_warehouse_requests)
		return [g for g in data["groups"] if item is None or g["item_code"] == item]

	def test_13_one_consolidated_row_per_product_without_bom(self):
		"""9 orders, 8 clients, 12 galones -> ONE row of 12, orders on demand."""
		item = self._item("GALON ALCOHOL ETILICO INDUSTRIAL 70%")
		customers = self.customers + self.more_customers  # 8 clients
		qtys = [2, 1, 1, 2, 1, 1, 1, 2, 1]  # 9 orders, 12 galones
		gestiones = [
			self._gestion(self._report(item, q, customer=customers[min(i, 7)]).name).name for i, q in enumerate(qtys)
		]
		before = self._ledger_counts()
		wo_before = frappe.db.count("Work Order")
		self.assertEqual(self._send(gestiones)["enviados"], 9)
		(group,) = self._requests(item=item)
		self.assertEqual(
			(flt(group["qty"]), group["pedidos"], group["clientes"], len(group["rows"]), group["sin_orden"], group["work_orders"]),
			(12, 9, 8, 9, 9, []),
		)
		self.assertEqual(group["estado"], "Pendiente de planificación")
		self.assertEqual(sorted(flt(r["qty"]) for r in group["rows"]), sorted(qtys))
		# operational request only: no Work Order, no fictitious BOM, no movement
		self.assertEqual(frappe.db.count("Work Order"), wo_before)
		self.assertFalse(frappe.db.exists("BOM", {"item": item}))
		self.assertEqual(self._ledger_counts(), before)

	def test_14_work_orders_kept_individually_but_shown_in_one_row(self):
		item = self._manufactured("CUÑETE DESINFECTANTE")
		gestiones = [self._gestion(self._report(item, q, customer=self.customers[i]).name).name for i, q in enumerate((2, 3))]
		res = self._send(gestiones)
		wos = [r["work_order"] for r in res["results"]]
		for wo in wos:
			self._track_work_order(wo)
		self.assertEqual(res["con_orden"], 2)
		(group,) = self._requests(item=item)
		self.assertEqual((flt(group["qty"]), group["pedidos"], group["sin_orden"]), (5, 2, 0))
		self.assertEqual(group["work_orders"], sorted(set(wos)))
		self.assertEqual(group["estado"], "Con orden de trabajo")
		# approved Work Order quantities untouched, nothing duplicated
		self.assertEqual(sorted(flt(frappe.db.get_value("Work Order", wo, "qty")) for wo in set(wos)), [2, 3])
		self.assertEqual(frappe.db.count("Work Order", {"production_item": item, "docstatus": 1}), len(set(wos)))

	def test_15_nothing_trapped_return_and_cancelled_work_order(self):
		plain = self._item("GALON SUAVIZANTE")
		g1 = self._gestion(self._report(plain, 2).name).name
		self._send([g1])
		self.assertTrue(self._requests(item=plain))
		# a request not started can go back to purchase -> it leaves Producción
		self.assertFalse(self._as(self.jefe, api.devolver_a_compra, [g1])["errors"])
		self.assertFalse(self._requests(item=plain))
		self.assertIn(g1, [x["name"] for x in self._list("liquidos")["rows"]])
		# a Work Order cancelled in Producción never traps the shortage
		made = self._manufactured("CUÑETE LIMPIADOR")
		g2 = self._gestion(self._report(made, 4).name).name
		wo = self._send([g2])["results"][0]["work_order"]
		self._track_work_order(wo)
		frappe.get_doc("Work Order", wo).cancel()
		(group,) = self._requests(item=made)
		self.assertEqual((group["sin_orden"], group["work_orders"], group["estado"]), (1, [], "Pendiente de planificación"))
		self.assertFalse(self._as(self.jefe, api.devolver_a_compra, [g2])["errors"])
		self.assertEqual(frappe.db.get_value("Gestion Faltante", g2, "estado_compra"), "Pendiente de gestionar")

	def test_16_production_access_read_only(self):
		self.assertIsInstance(self._as(self.produccion, prod_api.get_warehouse_requests)["groups"], list)
		self.assertIsInstance(self._as(self.jefe_produccion, prod_api.get_warehouse_requests)["groups"], list)
		for user in (self.bodega, self.comprador, self.jefe, self.facturacion):
			with self.assertRaises(frappe.PermissionError):
				self._as(user, prod_api.get_warehouse_requests)
		self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func.get(prod_api.get_warehouse_requests), ["GET"])
		# Producción reads; it never sends or returns (Jefe de Bodega decides)
		g = self._gestion(self._report(self._item("BOTELLA DESENGRASANTE"), 1).name).name
		with self.assertRaises(frappe.PermissionError):
			self._send([g], user=self.produccion)

	def test_17_liquids_never_forced_to_production(self):
		"""An envase / liquid bought outside keeps the whole purchase flow."""
		r = self._report(self._item("ENVASE ATOMIZADOR 500 ML"), 10)
		self.assertFalse(self._plan(r.name, "Plásticos el Siglo", 1200)["errors"])
		g = self._gestion(r.name)
		hoja = self._generate([g.name], client_request_id=str(uuid.uuid4()))
		self.assertEqual(flt(hoja["presupuesto_total"]), 12000)
		self.assertFalse(self._requests(item=g.item_code))
		self.assertEqual(frappe.db.get_value("Gestion Faltante", g.name, "estado_compra"), "Por comprar")

	def test_18_producción_page_contract(self):
		path = frappe.get_app_path("fabergray_erp", "fabrigray_erp", "page", "produccion", "produccion.js")
		with open(path, encoding="utf-8") as f:
			js = f.read()
		self.assertIn('__("SOLICITUDES DE BODEGA")', js)
		self.assertIn('this.call("get_warehouse_requests")', js)
		self.assertIn("${render_requests_html(this.requests, this.requests_error)}", js)
		self.assertIn('<details class="fg-prod-req', js)  # one row per product, orders on demand


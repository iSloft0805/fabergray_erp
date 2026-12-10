# -*- coding: utf-8 -*-
"""Centro de Faltantes y Compras -- Fase 1 (gestión + hoja de compras).

Covers: the 1:1 Gestion Faltante created/synced by the Reporte de Faltante
hook (the report itself never changes), the typed plan (free-text supplier
+ estimated unit cost only -- quantities are never asked), server-side
list/search/filters/pagination and the per-product consolidation (never
mixing units), sheet generation (exact budget, frozen lines, never closes a
shortage, never moves stock), one active sheet per shortage (service check
+ unique index), idempotency, two concurrent generations, voiding,
reassigning, shortages solved by another route after the sheet, the print
HTML, role permissions and Desk/REST protection (System Manager and
Administrator included)."""

import threading
import uuid
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, flt, getdate, now_datetime, nowdate

from fabergray_erp import compras_faltantes_service as svc
from fabergray_erp.api import compras_faltantes as api
from fabergray_erp.tests import fixtures as fx

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []

SERIES = ("GF-{y}-", "HC-{y}-")


class ComprasTestBase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.world = fx.TestWorld()
		cls.addClassCleanup(cls.world.cleanup)
		cls._series_snapshot = cls._snapshot_series()
		cls.addClassCleanup(cls._restore_series)
		cls.addClassCleanup(cls._delete_own_documents)
		cls.sfx = frappe.generate_hash(length=5).upper()
		cls.wh = cls.world.warehouse(f"FGCF {cls.sfx} WH").name
		cls.customers = [cls.world.customer(f"FGCF {cls.sfx} Cliente {i}").name for i in range(1, 4)]
		cls.jefe = cls.world.user(f"fgcf-{cls.sfx.lower()}-jefe@example.com", ["Jefe de Bodega"], "Jefe Prueba")
		cls.sm = cls.world.user(f"fgcf-{cls.sfx.lower()}-sm@example.com", ["System Manager"], "SM Prueba")
		cls.bodega = cls.world.user(f"fgcf-{cls.sfx.lower()}-bodega@example.com", ["Bodega"])
		cls.facturacion = cls.world.user(f"fgcf-{cls.sfx.lower()}-fact@example.com", ["Facturación"])
		cls.vendedora = cls.world.user(f"fgcf-{cls.sfx.lower()}-vend@example.com", ["Vendedora"])
		cls.comprador = cls.world.user(f"fgcf-{cls.sfx.lower()}-comp@example.com", ["Comprador"], "Carlos Comprador")
		cls.comprador2 = cls.world.user(f"fgcf-{cls.sfx.lower()}-comp2@example.com", ["Comprador"], "Otro Comprador")
		cls._items = 0

	@classmethod
	def _snapshot_series(cls):
		year = getdate(nowdate()).year
		names = [s.format(y=year) for s in SERIES]
		rows = dict(frappe.db.sql("SELECT name, current FROM `tabSeries` WHERE name IN %s", [tuple(names)]))
		return {n: rows.get(n) for n in names}

	@classmethod
	def _restore_series(cls):
		for name, current in cls._series_snapshot.items():
			if current is None:
				frappe.db.delete("Series", {"name": name})
			else:
				frappe.db.sql("UPDATE `tabSeries` SET current = %s WHERE name = %s", (current, name))
		frappe.db.commit()

	@classmethod
	def _delete_own_documents(cls):
		frappe.set_user("Administrator")
		prefix = f"FG-TEST-{cls.world.namespace}-%"
		gestiones = frappe.db.sql_list("SELECT name FROM `tabGestion Faltante` WHERE reporte LIKE %s", prefix)
		sheets = frappe.db.sql_list(
			"SELECT DISTINCT parent FROM `tabHoja de Compras Linea` WHERE reporte LIKE %s", prefix
		)
		if sheets:
			frappe.db.delete("Hoja de Compras Linea", {"parent": ["in", sheets]})
			frappe.db.delete("Hoja de Compras", {"name": ["in", sheets]})
			frappe.db.delete("Version", {"ref_doctype": "Hoja de Compras", "docname": ["in", sheets]})
		if gestiones:
			frappe.db.delete("Gestion Faltante", {"name": ["in", gestiones]})
			frappe.db.delete("Version", {"ref_doctype": "Gestion Faltante", "docname": ["in", gestiones]})
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")

	# -- builders -------------------------------------------------------------

	def _item(self, label="PRODUCTO", uom=fx.UOM):
		type(self)._items += 1
		code = f"FGCF-{self.sfx}-{type(self)._items:03d}"
		item = self.world.item(code, stock_uom=uom)
		frappe.db.set_value("Item", code, "item_name", f"{label} {self.sfx} {type(self)._items:03d}")
		return code

	def _order(self, customer, lines):
		"""lines: [(item_code, qty)] -> (sales_order, {item_code: so_item_row})"""
		so = self.world.multi_item_sales_order(
			customer, [{"item_code": i, "warehouse": self.wh, "qty": q, "rate": 100} for i, q in lines]
		)
		return so, {row.item_code: row.name for row in so.items}

	def _report(self, item_code, qty, customer=None, so=None, so_rows=None):
		if so is None:
			so, so_rows = self._order(customer or self.customers[0], [(item_code, qty)])
		return self.world.shortage_report(
			item_code=item_code,
			warehouse=self.wh,
			sales_order=so.name,
			sales_order_item=so_rows[item_code],
			qty_solicitada=qty,
			qty_disponible=0,
			detected_by="Fulfillment Engine",
		)

	def _gestion(self, report_name):
		return frappe.get_doc("Gestion Faltante", {"reporte": report_name})

	def _plan(self, report_name, proveedor, valor, user=None):
		g = self._gestion(report_name)
		frappe.set_user(user or self.jefe)
		try:
			return api.guardar_plan([{"name": g.name, "proveedor_texto": proveedor, "valor_unitario_estimado": valor, "modified": str(g.modified)}])
		finally:
			frappe.set_user("Administrator")

	def _prepared(self, qty=2, proveedor="Distribuidora Andina", valor=7250, customer=None, item=None):
		item = item or self._item()
		report = self._report(item, qty, customer=customer)
		result = self._plan(report.name, proveedor, valor)
		self.assertFalse(result["errors"], result)
		return report, self._gestion(report.name)

	def _generate(self, gestiones, user=None, **kwargs):
		frappe.set_user(user or self.jefe)
		try:
			return api.generar_hoja(gestiones, **kwargs)
		finally:
			frappe.set_user("Administrator")


class TestComprasFaltantesFase1(ComprasTestBase):
	# -- 1. Gestion Faltante lifecycle ---------------------------------------

	def test_01_report_creates_gestion_snapshot_and_report_untouched(self):
		item = self._item("AZUCAR MORENA X 1000 G")
		so, rows = self._order(self.customers[1], [(item, 6)])
		report = self._report(item, 6, so=so, so_rows=rows)
		before = frappe.db.get_value("Reporte de Faltante", report.name, ["status", "qty_faltante", "modified"], as_dict=True)
		g = self._gestion(report.name)
		self.assertEqual(g.item_code, item)
		self.assertEqual(g.stock_uom, fx.UOM)
		self.assertEqual(flt(g.qty_faltante), 6)
		self.assertEqual(g.customer_name, frappe.db.get_value("Customer", self.customers[1], "customer_name"))
		self.assertEqual(g.sales_order, so.name)
		self.assertEqual(g.commercial_name, so.name)
		self.assertEqual(g.estado_compra, svc.ESTADO_PENDIENTE)
		self.assertEqual(g.estado_reporte, "Abierto")
		# planning never writes the report
		self._plan(report.name, "Distribuidora Andina", "7.250")
		after = frappe.db.get_value("Reporte de Faltante", report.name, ["status", "qty_faltante", "modified"], as_dict=True)
		self.assertEqual(before, after)

	def test_02_backfill_is_idempotent_and_skips_resolved(self):
		item = self._item()
		open_report = self._report(item, 3)
		resolved = self._report(self._item(), 2)
		frappe.db.delete("Gestion Faltante", {"reporte": ["in", [open_report.name, resolved.name]]})
		frappe.db.set_value("Reporte de Faltante", resolved.name, "status", "Resuelto", update_modified=False)
		created = svc.backfill_open_reports()
		self.assertGreaterEqual(created, 1)
		self.assertTrue(frappe.db.exists("Gestion Faltante", {"reporte": open_report.name}))
		self.assertFalse(frappe.db.exists("Gestion Faltante", {"reporte": resolved.name}))
		self.assertEqual(svc.backfill_open_reports(), 0)

	def test_03_report_deleted_without_sheet_drops_gestion(self):
		report = self._report(self._item(), 1)
		name = self._gestion(report.name).name
		frappe.delete_doc("Reporte de Faltante", report.name, ignore_permissions=True, force=True, ignore_on_trash=True)
		self.assertFalse(frappe.db.exists("Gestion Faltante", name))

	# -- 2. Typed plan ---------------------------------------------------------

	def test_04_save_plan_sets_prepared_total_and_audit(self):
		report = self._report(self._item(), 4)
		res = self._plan(report.name, "  Plásticos   el Siglo ", "3.500")
		self.assertFalse(res["errors"])
		row = res["saved"][0]
		self.assertEqual(row["proveedor_texto"], "Plásticos el Siglo")
		self.assertEqual(row["valor_unitario_estimado"], 3500)
		self.assertEqual(row["valor_total_estimado"], 14000)
		self.assertEqual(row["qty_pendiente"], 4)
		self.assertTrue(row["seleccionable"])
		g = self._gestion(report.name)
		self.assertEqual(g.estado_compra, svc.ESTADO_PREPARADO)
		self.assertEqual(g.proveedor_clave, "plasticos el siglo")
		self.assertEqual(g.actualizado_por, self.jefe)
		self.assertEqual(flt(g.qty_faltante), 4)

	def test_05_missing_supplier_or_value_keeps_pending(self):
		report = self._report(self._item(), 2)
		self._plan(report.name, "Proveedor X", "")
		self.assertEqual(self._gestion(report.name).estado_compra, svc.ESTADO_PENDIENTE)
		self._plan(report.name, "", "1000")
		self.assertEqual(self._gestion(report.name).estado_compra, svc.ESTADO_PENDIENTE)

	def test_06_invalid_values_rejected(self):
		report = self._report(self._item(), 2)
		g = self._gestion(report.name)
		frappe.set_user(self.jefe)
		for valor in ("-5", "abc", "99999999999"):
			with self.assertRaises(frappe.ValidationError, msg=valor):
				api.guardar_plan([{"name": g.name, "proveedor_texto": "X", "valor_unitario_estimado": valor}])
		with self.assertRaises(frappe.ValidationError):
			api.guardar_plan([{"name": g.name, "proveedor_texto": "X" * 141, "valor_unitario_estimado": 1}])
		with self.assertRaises(frappe.ValidationError):
			api.guardar_plan([])

	def test_07_stale_modified_is_a_conflict(self):
		report = self._report(self._item(), 2)
		g = self._gestion(report.name)
		self._plan(report.name, "Primero", 100)
		frappe.set_user(self.jefe)
		res = api.guardar_plan([{"name": g.name, "proveedor_texto": "Segundo", "valor_unitario_estimado": 200, "modified": str(g.modified)}])
		self.assertEqual(res["saved"], [])
		self.assertTrue(res["errors"][0].get("conflict"))
		frappe.set_user("Administrator")
		self.assertEqual(self._gestion(report.name).proveedor_texto, "Primero")

	def test_08_quantity_is_never_writable(self):
		report = self._report(self._item(), 5)
		g = self._gestion(report.name)
		frappe.set_user(self.jefe)
		api.guardar_plan([{"name": g.name, "proveedor_texto": "X", "valor_unitario_estimado": 10, "qty_faltante": 999, "cantidad": 999, "modified": str(g.modified)}])
		frappe.set_user("Administrator")
		self.assertEqual(flt(self._gestion(report.name).qty_faltante), 5)
		self.assertEqual(flt(frappe.db.get_value("Reporte de Faltante", report.name, "qty_faltante")), 5)

	# -- 3. List / search / filters / pagination / consolidation -------------

	def test_09_list_search_filters_and_pagination(self):
		item = self._item("JABON AGENTEX")
		reports = [self._report(item, i + 1, customer=self.customers[i % 3]) for i in range(5)]
		self._plan(reports[0].name, "Suministros del Oriente", 5800)
		frappe.set_user(self.jefe)
		page1 = api.get_gestiones({"txt": item}, 0, 2)
		page3 = api.get_gestiones({"txt": item}, 4, 2)
		self.assertEqual(page1["total"], 5)
		self.assertEqual(len(page1["rows"]), 2)
		self.assertEqual(len(page3["rows"]), 1)
		self.assertEqual(api.get_gestiones({"txt": "oriente"}, 0, 50)["total"] >= 1, True)
		by_prov = api.get_gestiones({"txt": item, "proveedor": "SUMINISTROS DEL ORIENTE"}, 0, 50)
		self.assertEqual([r["reporte"] for r in by_prov["rows"]], [reports[0].name])
		cust_name = frappe.db.get_value("Customer", self.customers[1], "customer_name")
		by_customer = api.get_gestiones({"txt": cust_name}, 0, 50)
		self.assertTrue(all(r["customer_name"] == cust_name for r in by_customer["rows"]))
		tomorrow = add_days(nowdate(), 1)
		self.assertEqual(api.get_gestiones({"txt": item, "desde": tomorrow}, 0, 50)["total"], 0)
		self.assertEqual(api.get_gestiones({"txt": item, "hasta": nowdate()}, 0, 50)["total"], 5)
		self.assertEqual(api.get_gestiones({"txt": item, "view": "solucionados"}, 0, 50)["total"], 0)
		# page_length is clamped server-side
		self.assertLessEqual(len(api.get_gestiones({}, 0, 100000)["rows"]), 100)

	def test_10_consolidates_same_product_across_customers_never_mixing_units(self):
		item = self._item("CAFE SELLO ROJO")
		reports = [self._report(item, q, customer=c) for q, c in zip((2, 3, 1), self.customers)]
		# Simulate an item whose stock unit changed between reports: a
		# different unit must never fall in the same group.
		frappe.db.set_value("Gestion Faltante", {"reporte": reports[2].name}, "stock_uom", "Kg", update_modified=False)
		frappe.set_user(self.jefe)
		data = api.get_gestiones({"txt": item}, 0, 20, 1)
		groups = {g["stock_uom"]: g for g in data["groups"]}
		self.assertEqual(data["total"], 2)
		self.assertEqual(groups[fx.UOM]["qty_pendiente"], 5)
		self.assertEqual(len(groups[fx.UOM]["rows"]), 2)
		self.assertEqual(groups[fx.UOM]["clientes"], 2)
		self.assertEqual(groups["Kg"]["qty_pendiente"], 1)
		# group edit: same supplier/value for every child, per-customer
		# quantities kept
		rows = [{"name": r["name"], "proveedor_texto": "Distribuidora Andina", "valor_unitario_estimado": 14500, "modified": r["modified"]} for r in groups[fx.UOM]["rows"]]
		res = api.guardar_plan(rows)
		self.assertEqual(len(res["saved"]), 2)
		self.assertEqual(sorted(r["valor_total_estimado"] for r in res["saved"]), [29000, 43500])

	def test_11_summary_and_select_all_prepared(self):
		reports = [self._prepared(qty=1, valor=1000)[0] for _ in range(3)]
		pending = self._report(self._item(), 1)
		frappe.set_user(self.jefe)
		summary = api.get_resumen()
		self.assertGreaterEqual(summary["preparados"], 3)
		self.assertGreaterEqual(summary["por_gestionar"], 1)
		sel = api.get_seleccionables({"txt": self.sfx})
		names = {i["name"] for i in sel["items"]}
		for r in reports:
			self.assertIn(self._gestion(r.name).name, names)
		self.assertNotIn(self._gestion(pending.name).name, names)

	def test_12_supplier_suggestions_are_distinct_keys(self):
		self._prepared(proveedor=f"Ferretería {self.sfx}")
		self._prepared(proveedor=f"ferreteria  {self.sfx}")
		frappe.set_user(self.jefe)
		suggestions = api.get_proveedores_sugeridos(f"ferreteria {self.sfx}")
		self.assertEqual(len(suggestions), 1)

	# -- 4. Generate sheet -----------------------------------------------------

	def test_13_generate_sheet_exact_budget_frozen_lines_no_stock(self):
		item = self._item("ENVASE DOSIFICADOR")
		r1, g1 = self._prepared(qty=4, proveedor="Plásticos el Siglo", valor=3500, item=item, customer=self.customers[0])
		r2, g2 = self._prepared(qty=2, proveedor="Plásticos el Siglo", valor=3500, item=item, customer=self.customers[1])
		r3, g3 = self._prepared(qty=6, proveedor="Distribuidora Andina", valor=7250)
		stock_entries = frappe.db.count("Stock Entry")
		sle = frappe.db.count("Stock Ledger Entry")
		pl_state = frappe.db.sql("select name, modified from `tabPick List` order by name")
		res = self._generate([g1.name, g2.name, g3.name], comprador=self.comprador, observaciones="Urgente")
		hoja = frappe.get_doc("Hoja de Compras", res["name"])
		self.assertTrue(hoja.name.startswith(f"HC-{getdate(nowdate()).year}-"))
		self.assertEqual(hoja.estado, "Por comprar")
		self.assertEqual(hoja.comprador, self.comprador)
		self.assertEqual(hoja.generada_por, self.jefe)
		self.assertEqual(flt(hoja.presupuesto_total), 4 * 3500 + 2 * 3500 + 6 * 7250)
		self.assertEqual(hoja.total_lineas, 3)
		self.assertEqual(hoja.total_referencias, 2)  # same product+supplier+value consolidated
		self.assertEqual(hoja.total_proveedores, 2)
		self.assertEqual(hoja.resumen_unidades, f"12 {fx.UOM}")
		for g, r in ((g1, r1), (g2, r2), (g3, r3)):
			fresh = frappe.get_doc("Gestion Faltante", g.name)
			self.assertEqual(fresh.estado_compra, svc.ESTADO_POR_COMPRAR)
			self.assertEqual(fresh.hoja_activa, hoja.name)
			self.assertEqual(frappe.db.get_value("Reporte de Faltante", r.name, "status"), "Abierto")
		self.assertEqual(frappe.db.count("Stock Entry"), stock_entries)
		self.assertEqual(frappe.db.count("Stock Ledger Entry"), sle)
		self.assertEqual(frappe.db.sql("select name, modified from `tabPick List` order by name"), pl_state)
		# frozen: later planning edits never change the sheet
		self.assertEqual({l.bloqueo_activo for l in hoja.lineas}, {g1.name, g2.name, g3.name})

	def test_14_rows_without_supplier_or_value_cannot_be_included(self):
		report = self._report(self._item(), 1)
		g = self._gestion(report.name)
		with self.assertRaises(svc.SheetSelectionError):
			self._generate([g.name])
		self.assertFalse(frappe.db.exists("Hoja de Compras Linea", {"gestion_faltante": g.name}))

	def test_15_same_shortage_never_in_two_active_sheets(self):
		_r, g = self._prepared()
		self._generate([g.name])
		with self.assertRaises(svc.SheetSelectionError):
			self._generate([g.name])
		# and the unique index holds even if the service check were bypassed
		self.assertEqual(frappe.db.count("Hoja de Compras Linea", {"bloqueo_activo": g.name}), 1)
		line = frappe.get_doc("Hoja de Compras Linea", {"bloqueo_activo": g.name})
		with self.assertRaises(Exception) as ctx:
			frappe.db.sql(
				"INSERT INTO `tabHoja de Compras Linea` (name, parent, parenttype, parentfield, bloqueo_activo) VALUES (%s, %s, 'Hoja de Compras', 'lineas', %s)",
				(frappe.generate_hash(length=10), line.parent, g.name),
			)
		self.assertTrue(
			isinstance(ctx.exception, frappe.UniqueValidationError) or frappe.db.is_unique_key_violation(ctx.exception),
			ctx.exception,
		)

	def test_16_idempotent_request_id(self):
		_r, g = self._prepared()
		request_id = str(uuid.uuid4())
		first = self._generate([g.name], client_request_id=request_id)
		second = self._generate([g.name], client_request_id=request_id)
		self.assertEqual(first["name"], second["name"])
		self.assertTrue(second["repeated"])
		self.assertEqual(frappe.db.count("Hoja de Compras", {"client_request_id": request_id}), 1)
		with self.assertRaises(frappe.PermissionError):
			self._generate([g.name], user=self.sm, client_request_id=request_id)

	def test_17_two_concurrent_generations_one_wins(self):
		_r1, g1 = self._prepared()
		_r2, g2 = self._prepared()
		frappe.db.commit()
		site = frappe.local.site
		outcomes = [None, None]
		barrier = threading.Barrier(2)

		def attempt(index, names):
			frappe.init(site=site)
			frappe.connect()
			frappe.set_user(self.jefe)
			try:
				barrier.wait(timeout=30)
				outcomes[index] = api.generar_hoja(names, client_request_id=str(uuid.uuid4()))["name"]
				frappe.db.commit()
			except Exception as e:
				outcomes[index] = type(e).__name__
				frappe.db.rollback()
			finally:
				frappe.destroy()

		threads = [
			threading.Thread(target=attempt, args=(0, [g1.name, g2.name])),
			threading.Thread(target=attempt, args=(1, [g2.name])),
		]
		for t in threads:
			t.start()
		for t in threads:
			t.join(timeout=120)
		frappe.db.rollback()
		sheets = [o for o in outcomes if str(o).startswith("HC-")]
		self.assertEqual(len(sheets), 1, outcomes)
		self.assertIn("SheetSelectionError", outcomes)
		self.assertEqual(frappe.db.count("Hoja de Compras Linea", {"bloqueo_activo": g2.name}), 1)

	def test_18_shortage_resolved_after_sheet_marks_line_and_blocks(self):
		report, g = self._prepared(qty=2)
		hoja = self._generate([g.name])["name"]
		doc = frappe.get_doc("Reporte de Faltante", report.name)
		doc.status = "Resuelto"
		doc.save(ignore_permissions=True)
		fresh = frappe.get_doc("Gestion Faltante", g.name)
		self.assertEqual(fresh.estado_compra, svc.ESTADO_SOLUCIONADO)
		self.assertEqual(fresh.solucion_via, svc.SOLUCION_OTRA_VIA)
		self.assertFalse(fresh.hoja_activa)
		line = frappe.get_doc("Hoja de Compras", hoja).lineas[0]
		self.assertEqual(line.estado_linea, svc.LINEA_SOLUCIONADA)
		self.assertFalse(line.bloqueo_activo)
		html = api.get_hoja_html(hoja)["html"]
		self.assertIn("FALTANTE SOLUCIONADO — NO COMPRAR", html)
		with self.assertRaises(svc.SheetSelectionError):
			self._generate([g.name])

	def test_19_shortage_routed_to_production_is_not_selectable(self):
		report, g = self._prepared()
		frappe.db.set_value("Reporte de Faltante", report.name, "work_order", "WO-FAKE-CF", update_modified=False)
		with patch("fabergray_erp.production_service.is_active_work_order", return_value=True):
			with self.assertRaises(svc.SheetSelectionError):
				self._generate([g.name])

	def test_20_void_sheet_returns_rows_to_prepared(self):
		_r, g = self._prepared()
		hoja = self._generate([g.name])["name"]
		frappe.set_user(self.jefe)
		with self.assertRaises(frappe.ValidationError):
			api.anular_hoja(hoja, "no")
		api.anular_hoja(hoja, "Proveedor cerrado hoy")
		frappe.set_user("Administrator")
		doc = frappe.get_doc("Hoja de Compras", hoja)
		self.assertEqual(doc.estado, "Anulada")
		self.assertEqual(doc.anulada_por, self.jefe)
		self.assertEqual(doc.lineas[0].estado_linea, svc.LINEA_RETIRADA)
		fresh = frappe.get_doc("Gestion Faltante", g.name)
		self.assertEqual(fresh.estado_compra, svc.ESTADO_PREPARADO)
		self.assertFalse(fresh.hoja_activa)
		# a voided sheet can't be voided again; the shortage can go to a new one
		frappe.set_user(self.jefe)
		with self.assertRaises(svc.SheetStateError):
			api.anular_hoja(hoja, "Otra vez anulada")
		frappe.set_user("Administrator")
		self.assertTrue(self._generate([g.name])["name"] != hoja)

	def test_21_assign_buyer_validates_role(self):
		_r, g = self._prepared()
		hoja = self._generate([g.name])["name"]
		frappe.set_user(self.jefe)
		with self.assertRaises(frappe.ValidationError):
			api.asignar_comprador(hoja, self.vendedora)
		res = api.asignar_comprador(hoja, self.comprador2)
		self.assertEqual(res["comprador"], self.comprador2)
		names = {b["user"] for b in api.get_compradores()}
		self.assertIn(self.comprador, names)
		self.assertIn(self.jefe, names)
		self.assertNotIn(self.vendedora, names)

	def test_22_print_html_groups_by_supplier_and_escapes(self):
		item = self._item("BOLSA NEGRA")
		_r1, g1 = self._prepared(qty=2, proveedor="<b>Castro</b>", valor=6500, item=item, customer=self.customers[0])
		_r2, g2 = self._prepared(qty=3, proveedor="<b>Castro</b>", valor=6500, item=item, customer=self.customers[1])
		hoja = self._generate([g1.name, g2.name], comprador=self.comprador)["name"]
		html = api.get_hoja_html(hoja)["html"]
		self.assertNotIn("<b>Castro</b>", html)
		self.assertIn("&lt;b&gt;Castro&lt;/b&gt;", html)
		self.assertIn(f"No. {hoja}", html)
		self.assertIn("$ 32.500", html)
		self.assertIn("Carlos Comprador", html)
		self.assertIn("display: table-header-group", html)
		self.assertEqual(html.count('class="chk"'), 1)  # one consolidated row
		# reprint is identical (besides the print timestamp) and creates nothing
		count = frappe.db.count("Hoja de Compras")
		again = api.get_hoja_html(hoja)["html"]
		strip = lambda h: h.split("Impresa el")[0]
		self.assertEqual(strip(html), strip(again))
		self.assertEqual(frappe.db.count("Hoja de Compras"), count)

	def test_22b_same_order_line_twice_is_printed_once_with_the_sum(self):
		item = self._item("TOALLA Z")
		so, rows = self._order(self.customers[2], [(item, 9)])
		r1 = self._report(item, 2, so=so, so_rows=rows)
		r2 = self._report(item, 3, so=so, so_rows=rows)
		for r in (r1, r2):
			self._plan(r.name, "Papelera Central", 4100)
		hoja = self._generate([self._gestion(r1.name).name, self._gestion(r2.name).name])["name"]
		ctx = svc.print_context(frappe.get_doc("Hoja de Compras", hoja), anexo=True)
		row = ctx["blocks"][0]["rows"][0]
		self.assertEqual(row["qty"], "5")
		# compact sheet: the customer detail lives in the optional annex
		self.assertNotIn("clientes", row)
		(annexed,) = ctx["annex"]
		self.assertEqual(len(annexed["clientes"]), 1)
		self.assertEqual(annexed["clientes"][0]["qty"], "5")

	def test_23_pdf_endpoint_uses_letter_and_frozen_html(self):
		_r, g = self._prepared()
		hoja = self._generate([g.name])["name"]
		calls = []

		def fake_pdf(html, options=None):
			calls.append((html, options))
			return b"%PDF-1.4 fake"

		with patch("frappe.utils.pdf.get_pdf", side_effect=fake_pdf):
			frappe.set_user(self.jefe)
			api.download_hoja_pdf(hoja)
		self.assertEqual(calls[0][1]["page-size"], "Letter")
		self.assertIn(hoja, calls[0][0])
		self.assertEqual(frappe.local.response.filename, f"Hoja-de-Compras-{hoja}.pdf")
		self.assertEqual(frappe.local.response.type, "download")

	def test_24_list_sheets_search_and_filters(self):
		_r, g = self._prepared(proveedor=f"Proveedor Hojas {self.sfx}")
		hoja = self._generate([g.name], comprador=self.comprador)["name"]
		frappe.set_user(self.jefe)
		res = api.get_hojas({"txt": f"Hojas {self.sfx}"})
		self.assertEqual([r["name"] for r in res["rows"]], [hoja])
		self.assertEqual(api.get_hojas({"txt": f"Hojas {self.sfx}", "estado": "Anulada"})["total"], 0)

	# -- 5. Permissions --------------------------------------------------------

	def test_25_only_jefe_and_system_manager_use_management_endpoints(self):
		_r, g = self._prepared()
		calls = [
			lambda: api.get_resumen(),
			lambda: api.get_gestiones({}),
			lambda: api.get_seleccionables({}),
			lambda: api.guardar_plan([{"name": g.name, "proveedor_texto": "X", "valor_unitario_estimado": 1}]),
			lambda: api.generar_hoja([g.name]),
			lambda: api.get_hojas({}),
			lambda: api.get_compradores(),
		]
		for user in (self.bodega, self.facturacion, self.vendedora, self.comprador):
			frappe.set_user(user)
			for call in calls:
				with self.assertRaises(frappe.PermissionError, msg=user):
					call()
		frappe.set_user(self.sm)
		self.assertIn("rows", api.get_gestiones({}))
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			api.get_resumen()

	def test_26_buyer_reads_only_own_sheet(self):
		_r, g = self._prepared()
		hoja = self._generate([g.name], comprador=self.comprador)["name"]
		frappe.set_user(self.comprador)
		self.assertIn(hoja, api.get_hoja_html(hoja)["html"])
		self.assertIn(hoja, frappe.get_list("Hoja de Compras", pluck="name"))
		frappe.set_user(self.comprador2)
		with self.assertRaises(frappe.PermissionError):
			api.get_hoja_html(hoja)
		self.assertNotIn(hoja, frappe.get_list("Hoja de Compras", pluck="name"))
		frappe.set_user(self.bodega)
		with self.assertRaises(frappe.PermissionError):
			api.get_hoja_html(hoja)

	def test_27_desk_and_rest_writes_rejected_even_for_admin(self):
		_r, g = self._prepared()
		hoja = self._generate([g.name])["name"]
		import frappe.client

		# Administrator bypasses DocPerm; the private token still blocks.
		doc = frappe.get_doc("Gestion Faltante", g.name)
		doc.valor_unitario_estimado = 1
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		sheet = frappe.get_doc("Hoja de Compras", hoja)
		sheet.presupuesto_total = 1
		with self.assertRaises(frappe.PermissionError):
			sheet.save()
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc({"doctype": "Hoja de Compras", "estado": "Por comprar"}).insert()
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Hoja de Compras", hoja)
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Gestion Faltante", g.name)
		for user in (self.sm, self.jefe):
			frappe.set_user(user)
			with self.assertRaises(frappe.PermissionError, msg=user):
				frappe.client.set_value("Gestion Faltante", g.name, "valor_unitario_estimado", 1)
			with self.assertRaises(frappe.PermissionError, msg=user):
				frappe.client.set_value("Hoja de Compras", hoja, "estado", "Anulada")
			with self.assertRaises(frappe.PermissionError, msg=user):
				frappe.client.insert({"doctype": "Gestion Faltante", "reporte": "X"})
			with self.assertRaises(frappe.PermissionError, msg=user):
				frappe.client.delete("Hoja de Compras", hoja)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Hoja de Compras", hoja, "estado"), "Por comprar")

	def test_28_timestamps_presented_in_bogota(self):
		label = svc.fmt_bogota("2026-12-07 13:12:00")
		system = frappe.utils.get_system_timezone()
		expected = svc.to_bogota("2026-12-07 13:12:00")
		self.assertEqual(expected.tzinfo.key, "America/Bogota")
		self.assertTrue(label.startswith(expected.strftime("%d/%m/%Y")))
		if system == "America/Bogota":
			self.assertEqual(label, "07/12/2026 01:12 p. m.")

	def test_29_money_and_supplier_helpers(self):
		self.assertEqual(svc.fmt_money(152100), "$ 152.100")
		self.assertEqual(svc.fmt_money(14500.5), "$ 14.500,50")
		self.assertEqual(svc.normalize_supplier("  Ferretería   EL  Ñandú "), "ferreteria el nandu")
		self.assertEqual(svc.fmt_qty(2.5), "2,5")
		for raw, expected in (("3.500", 3500), ("$ 14.500", 14500), ("14.500,50", 14500.5), ("14500,5", 14500.5), ("7250", 7250), (7250.4, 7250.4), ("", 0), ("1.5", 1.5)):
			self.assertEqual(svc._parse_valor(raw), expected, raw)

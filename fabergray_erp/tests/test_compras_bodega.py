# -*- coding: utf-8 -*-
"""GESTIÓN DE BODEGA -- additional purchases for Bodega's own inventory and
the ONE consolidated purchase sheet.

Covers: adding catalog products (no customer / order / shortage report,
never a fictitious item), no duplicate open row per product, inline plan
(quantity + supplier + unit cost) persisted at once with the stale-write
guard, inventory reference, deleting / discarding, a sheet with only
shortages, only Bodega and mixed (exact totals per origin), print
consolidation of the same product + supplier + unit + price (25 + 50 = 75)
and never across suppliers / prices, grouping by supplier, never on two
active sheets, adding to a sheet still "Por comprar" (authorized + audited)
and never to another state, voiding returns each line to its own origin,
older sheets still printable, permissions and Desk/REST protection, and no
stock / accounting movement at all."""

import uuid

import frappe
from frappe.utils import flt

from fabergray_erp import compras_bodega_service as bsvc
from fabergray_erp import compras_faltantes_service as svc
from fabergray_erp.api import compras_faltantes as api
from fabergray_erp.tests.test_compras_faltantes_fase1 import ComprasTestBase

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []


class TestComprasBodega(ComprasTestBase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.addClassCleanup(cls._delete_bodega_rows)

	@classmethod
	def _delete_bodega_rows(cls):
		frappe.set_user("Administrator")
		items = frappe.db.sql_list("SELECT name FROM `tabItem` WHERE name LIKE %s", f"FGCF-{cls.sfx}-%")
		if not items:
			return
		rows = frappe.db.sql_list("SELECT name FROM `tabCompra Bodega` WHERE item_code IN %s", [tuple(items)])
		sheets = frappe.db.sql_list(
			"SELECT DISTINCT parent FROM `tabHoja de Compras Linea` WHERE compra_bodega IN %s", [tuple(rows or [""])]
		)
		if sheets:
			frappe.db.delete("Hoja de Compras Linea", {"parent": ["in", sheets]})
			frappe.db.delete("Hoja de Compras", {"name": ["in", sheets]})
			frappe.db.delete("Version", {"ref_doctype": "Hoja de Compras", "docname": ["in", sheets]})
			frappe.db.delete("Comment", {"reference_doctype": "Hoja de Compras", "reference_name": ["in", sheets]})
		if rows:
			frappe.db.delete("Compra Bodega", {"name": ["in", rows]})
			frappe.db.delete("Version", {"ref_doctype": "Compra Bodega", "docname": ["in", rows]})
		frappe.db.commit()

	# -- helpers -----------------------------------------------------------------

	def _as(self, user, fn, *args, **kwargs):
		frappe.set_user(user)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	def _add(self, item, user=None):
		return self._as(user or self.jefe, api.agregar_producto_bodega, item)

	def _plan_b(self, row, cantidad, proveedor, valor, user=None):
		fresh = bsvc.row_result(row["name"])
		return self._as(
			user or self.jefe,
			api.guardar_compras_bodega,
			[{"name": row["name"], "cantidad": cantidad, "proveedor_texto": proveedor, "valor_unitario_estimado": valor, "modified": fresh["modified"]}],
		)

	def _ready(self, label, cantidad, proveedor, valor, item=None):
		item = item or self._item(label)
		row = self._add(item)
		out = self._plan_b(row, cantidad, proveedor, valor)
		self.assertFalse(out["errors"], out)
		return item, out["saved"][0]

	def _sheet_with(self, gestiones=(), bodega=(), user=None):
		return self._as(
			user or self.jefe,
			api.generar_hoja,
			list(gestiones),
			None,
			None,
			str(uuid.uuid4()),
			list(bodega),
		)

	def _ledger(self):
		return tuple(frappe.db.count(dt) for dt in ("Stock Entry", "Stock Ledger Entry", "GL Entry", "Reporte de Faltante"))

	# -- 1. planning ------------------------------------------------------------------

	def test_01_add_product_from_catalog_once_with_inventory_reference(self):
		item = self._item("BOLSA NEGRA 90X150 X 10")
		self.world.stock_up(item, self.wh, 37)
		found = self._as(self.jefe, api.buscar_productos, "bolsa negra 90x150")
		hit = next(x for x in found if x["item_code"] == item)
		self.assertEqual((hit["stock_uom"], flt(hit["disponible"])), (frappe.db.get_value("Item", item, "stock_uom"), 37))
		row = self._add(item)
		self.assertEqual((row["estado"], flt(row["cantidad"]), row["origen"], row["ya_existia"]), ("Pendiente de gestionar", 0, "Compra para inventario", False))
		self.assertEqual(flt(row["disponible"]), 37)
		doc = frappe.get_doc("Compra Bodega", row["name"])
		self.assertFalse(doc.get("reporte") or doc.get("sales_order") or doc.get("customer"))
		# never two open rows of the same product
		again = self._add(item)
		self.assertEqual((again["name"], again["ya_existia"]), (row["name"], True))
		self.assertEqual(frappe.db.count("Compra Bodega", {"item_code": item}), 1)
		# no fictitious product, no artificial shortage
		with self.assertRaises(frappe.ValidationError):
			self._add("NO-EXISTE-XYZ")
		self.assertFalse(frappe.db.exists("Reporte de Faltante", {"item_code": item}))

	def test_02_inline_plan_persists_and_guards_stale_writes(self):
		item = self._item("JABON REY X 300 G")
		row = self._add(item)
		out = self._plan_b(row, "50", "Distribuciones Castro", "2.600")
		saved = out["saved"][0]
		self.assertEqual((flt(saved["cantidad"]), saved["proveedor_texto"], flt(saved["valor_unitario_estimado"]), flt(saved["valor_total_estimado"])), (50, "Distribuciones Castro", 2600, 130000))
		self.assertEqual((saved["estado"], saved["seleccionable"]), ("Preparado para comprar", True))
		# persisted: a fresh read (another session) sees it
		listed = next(r for r in self._as(self.jefe, api.get_compras_bodega, {"txt": item})["rows"] if r["name"] == row["name"])
		self.assertEqual((flt(listed["cantidad"]), listed["proveedor_texto"]), (50, "Distribuciones Castro"))
		self.assertEqual(flt(self._plan_b(row, "2,5", "Distribuciones Castro", 2600)["saved"][0]["cantidad"]), 2.5)
		stale = self._as(
			self.jefe,
			api.guardar_compras_bodega,
			[{"name": row["name"], "cantidad": 9, "proveedor_texto": "X", "valor_unitario_estimado": 1, "modified": "2000-01-01 00:00:00"}],
		)
		self.assertTrue(stale["errors"][0].get("conflict"))
		for bad in ("-3", "abc"):
			with self.assertRaises(frappe.ValidationError):
				self._plan_b(row, bad, "X", 1)
		# incomplete plan: not selectable
		partial = self._plan_b(row, 10, "", 1000)["saved"][0]
		self.assertEqual((partial["estado"], partial["seleccionable"]), ("Pendiente de gestionar", False))

	def test_03_delete_or_discard(self):
		item, row = self._ready("TOALLA Z BLANCA", 4, "Suministros", 8900)
		self.assertTrue(self._as(self.jefe, api.eliminar_compra_bodega, row["name"])["eliminada"])
		self.assertFalse(frappe.db.exists("Compra Bodega", row["name"]))
		# once it was on a sheet (voided later) it is kept as Descartada
		_item, row2 = self._ready("TOALLA Z AZUL", 4, "Suministros", 8900)
		hoja = self._sheet_with(bodega=[row2["name"]])["name"]
		with self.assertRaises(frappe.ValidationError):
			self._as(self.jefe, api.eliminar_compra_bodega, row2["name"])  # on an active sheet
		self._as(self.jefe, api.anular_hoja, hoja, "Proveedor cerrado")
		self.assertTrue(self._as(self.jefe, api.eliminar_compra_bodega, row2["name"])["descartada"])
		self.assertEqual(frappe.db.get_value("Compra Bodega", row2["name"], "estado"), "Descartada")

	# -- 2. one consolidated sheet ------------------------------------------------------

	def test_04_sheet_only_bodega_and_never_on_two_active_sheets(self):
		before = self._ledger()
		_item, row = self._ready("CERA BLANCA X 1000", 12, "Químicos del Valle", 15000)
		res = self._sheet_with(bodega=[row["name"]])
		hoja = frappe.get_doc("Hoja de Compras", res["name"])
		self.assertEqual((flt(hoja.total_bodega), flt(hoja.total_faltantes), flt(hoja.presupuesto_total)), (180000, 0, 180000))
		(line,) = hoja.lineas
		self.assertEqual((line.origen, line.compra_bodega, line.gestion_faltante or None, line.bloqueo_activo), ("Compra para inventario", row["name"], None, row["name"]))
		self.assertEqual(frappe.db.get_value("Compra Bodega", row["name"], ["estado", "hoja_activa"]), ("Por comprar", hoja.name))
		with self.assertRaises(frappe.ValidationError):
			self._sheet_with(bodega=[row["name"]])
		self.assertEqual(self._ledger(), before)  # no stock, no GL, no shortage report

	def test_05_mixed_sheet_consolidates_same_product_supplier_price(self):
		"""25 packs for orders + 50 packs for stock, same supplier + price ->
		ONE printed line of 75; another price or supplier -> its own line."""
		bolsa = self._item("PAQUETE BOLSA 90X150 X 10")
		reports = [self._report(bolsa, q, customer=self.customers[i]) for i, q in enumerate((10, 15))]
		for r in reports:
			self.assertFalse(self._plan(r.name, "Plásticos el Siglo", 2600)["errors"])
		gestiones = [self._gestion(r.name).name for r in reports]
		_b, bolsa_b = self._ready("unused", 50, "plásticos  el siglo", "2.600", item=bolsa)
		_c, cafe_b = self._ready("CAFE SELLO ROJO 500G", 6, "Distribuidora Andina", 14500)
		_d, other_price = self._ready("BOLSA BLANCA", 5, "Plásticos el Siglo", 3000)
		before = self._ledger()
		res = self._sheet_with(gestiones, [bolsa_b["name"], cafe_b["name"], other_price["name"]])
		hoja = frappe.get_doc("Hoja de Compras", res["name"])
		self.assertEqual(flt(hoja.total_faltantes), 25 * 2600)
		self.assertEqual(flt(hoja.total_bodega), 50 * 2600 + 6 * 14500 + 5 * 3000)
		self.assertEqual(flt(hoja.presupuesto_total), flt(hoja.total_faltantes) + flt(hoja.total_bodega))
		self.assertEqual((res["total_faltantes"], res["total_bodega"]), (flt(hoja.total_faltantes), flt(hoja.total_bodega)))
		self.assertEqual(len(hoja.lineas), 5)  # the distribution is kept line by line
		self.assertEqual(hoja.total_proveedores, 2)
		ctx = svc.print_context(hoja)
		blocks = {svc.normalize_supplier(b["proveedor"]): b for b in ctx["blocks"]}
		plasticos = svc.normalize_supplier("Plásticos el Siglo")
		self.assertEqual(set(blocks), {plasticos, svc.normalize_supplier("Distribuidora Andina")})
		bolsa_rows = [r for r in blocks[plasticos]["rows"] if r["item_code"] == bolsa]
		self.assertEqual(len(bolsa_rows), 1)
		self.assertEqual((bolsa_rows[0]["qty_faltantes"], bolsa_rows[0]["qty_bodega"], bolsa_rows[0]["qty"]), ("25", "50", "75"))
		self.assertEqual(bolsa_rows[0]["total"], svc.fmt_money(75 * 2600))
		self.assertEqual(len(blocks[plasticos]["rows"]), 2)  # 3.000 is another line
		self.assertEqual(ctx["total_bodega"], svc.fmt_money(hoja.total_bodega))
		self.assertEqual(self._ledger(), before)
		# shortages untouched (only "Por comprar"), reports never solved
		self.assertEqual({frappe.db.get_value("Reporte de Faltante", r.name, "status") for r in reports}, {"Abierto"})

	def test_06_void_returns_each_line_to_its_origin(self):
		item = self._item("DESENGRASANTE ROJO")
		r = self._report(item, 3)
		self.assertFalse(self._plan(r.name, "Químicos", 9000)["errors"])
		g = self._gestion(r.name).name
		_i, row = self._ready("unused", 20, "Químicos", 9000, item=item)
		hoja = self._sheet_with([g], [row["name"]])["name"]
		self._as(self.jefe, api.anular_hoja, hoja, "Se cambió de proveedor")
		self.assertEqual(frappe.db.get_value("Gestion Faltante", g, ["estado_compra", "hoja_activa"]), ("Preparado para comprar", None))
		b = frappe.db.get_value("Compra Bodega", row["name"], ["estado", "hoja_activa", "cantidad", "valor_unitario_estimado"], as_dict=True)
		self.assertEqual((b.estado, b.hoja_activa, flt(b.cantidad), flt(b.valor_unitario_estimado)), ("Preparado para comprar", None, 20, 9000))
		# both can go on a new sheet again; the voided one stays printable
		self._sheet_with([g], [row["name"]])
		html = svc.render_sheet_html(frappe.get_doc("Hoja de Compras", hoja))
		self.assertIn("HOJA ANULADA", html)

	def test_07_add_to_a_sheet_still_por_comprar_audited(self):
		r = self._report(self._item("ALCOHOL ANTISEPTICO"), 2)
		self.assertFalse(self._plan(r.name, "Droguería", 5000)["errors"])
		hoja = self._sheet_with([self._gestion(r.name).name])["name"]
		_i, row = self._ready("GUANTE NITRILO X 100", 3, "Droguería", 22000)
		out = self._as(self.jefe, api.agregar_a_hoja, hoja, [row["name"]], "Faltaba para el inventario")
		doc = frappe.get_doc("Hoja de Compras", hoja)
		added = next(x for x in doc.lineas if x.compra_bodega == row["name"])
		self.assertEqual((added.agregada_por, added.origen), (self.jefe, "Compra para inventario"))
		self.assertTrue(added.agregada_en)
		self.assertEqual((flt(out["total_bodega"]), flt(out["presupuesto_total"])), (66000, 76000))
		self.assertTrue(frappe.db.exists("Comment", {"reference_doctype": "Hoja de Compras", "reference_name": hoja, "comment_type": "Info"}))
		# never to a voided sheet
		_j, row2 = self._ready("GUANTE LATEX", 1, "Droguería", 15000)
		self._as(self.jefe, api.anular_hoja, hoja, "Error de digitación")
		with self.assertRaises(frappe.ValidationError):
			self._as(self.jefe, api.agregar_a_hoja, hoja, [row2["name"]])
		self.assertFalse(frappe.db.get_value("Compra Bodega", row2["name"], "hoja_activa"))
		self.assertNotIn(hoja, [h["name"] for h in self._as(self.jefe, api.get_hojas_editables)])

	def test_08_older_sheets_still_print(self):
		"""A sheet generated before this change (lines without origin) prints
		as shortages; the annex lists customers only on request."""
		r = self._report(self._item("LIMPIAVIDRIOS"), 4)
		self.assertFalse(self._plan(r.name, "Andina", 3000)["errors"])
		hoja = self._sheet_with([self._gestion(r.name).name])["name"]
		frappe.db.sql("UPDATE `tabHoja de Compras Linea` SET origen = NULL WHERE parent = %s", hoja)
		doc = frappe.get_doc("Hoja de Compras", hoja)
		html = svc.render_sheet_html(doc)
		self.assertIn("Cant. total", html)
		self.assertNotIn("ANEXO", html)
		row = svc.print_context(doc)["blocks"][0]["rows"][0]
		self.assertEqual((row["qty_faltantes"], row["qty_bodega"]), ("4", ""))
		with_annex = self._as(self.jefe, api.get_hoja_html, hoja, 1)["html"]
		self.assertIn("ANEXO", with_annex)
		self.assertIn(frappe.db.get_value("Customer", self.customers[0], "customer_name"), with_annex)

	# -- 3. access ------------------------------------------------------------------

	def test_09_permissions_and_desk_protection(self):
		item, row = self._ready("ESCOBA SUAVE", 2, "Andina", 7000)
		for user in (self.bodega, self.comprador, self.facturacion, self.vendedora):
			for fn, args in (
				(api.get_compras_bodega, ()),
				(api.buscar_productos, ("escoba",)),
				(api.agregar_producto_bodega, (item,)),
				(api.eliminar_compra_bodega, (row["name"],)),
				(api.get_hojas_editables, ()),
			):
				with self.assertRaises(frappe.PermissionError):
					self._as(user, fn, *args)
		for fn in (api.agregar_producto_bodega, api.guardar_compras_bodega, api.eliminar_compra_bodega, api.agregar_a_hoja, api.generar_hoja):
			self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[fn], ["POST"], fn.__name__)
		doc = frappe.get_doc("Compra Bodega", row["name"])
		doc.cantidad = 999
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			frappe.delete_doc("Compra Bodega", row["name"])
		self.assertEqual(flt(frappe.db.get_value("Compra Bodega", row["name"], "cantidad")), 2)
		# System Manager works it too
		self.assertTrue(self._as(self.sm, api.get_compras_bodega)["rows"] is not None)

# -*- coding: utf-8 -*-
"""Producción -- REALIZAR FABRICACIÓN for the SOLICITUDES DE BODEGA.

Circuit: Bodega reports a liquid shortage -> Jefe de Bodega sends it to
Producción -> it appears consolidated per product -> the operator registers
what was really made (quantity + lot typed by hand; who/when from the server)
-> partial keeps the rest pending, oldest orders first -> fully made requests
leave the list and show in COMPLETADAS (by day and product). Nothing moves
stock, no Work Order / BOM / Stock Entry is created or edited, the shortage
report is never touched, nothing goes back to the Jefe de Bodega."""

import uuid

import frappe
from frappe.utils import flt

from fabergray_erp import produccion_fabricacion_service as fsvc
from fabergray_erp.api import compras_faltantes as api
from fabergray_erp.api import produccion as prod_api
from fabergray_erp.api import produccion_fabricacion as fab_api
from fabergray_erp.tests import fixtures as fx
from fabergray_erp.tests.test_compras_faltantes_fase1 import ComprasTestBase

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []


class TestProduccionFabricacion(ComprasTestBase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.addClassCleanup(cls._delete_fabrications)
		cls.produccion = cls.world.user(f"fgcf-{cls.sfx.lower()}-prod@example.com", ["Producción"], "Operario Producción")
		cls.jefe_produccion = cls.world.user(f"fgcf-{cls.sfx.lower()}-jprod@example.com", ["Jefe de Producción"], "Jefe Producción")
		cls.more_customers = [cls.world.customer(f"FGCF {cls.sfx} Cliente F{i}").name for i in range(5)]
		cls.wh_raw = cls.world.warehouse(f"FGCF {cls.sfx} MPF").name
		cls.raw = cls.world.item(f"FGCF-{cls.sfx}-RAWF", default_material_request_type="Purchase").name

	@classmethod
	def _delete_fabrications(cls):
		frappe.set_user("Administrator")
		prefix = f"FG-TEST-{cls.world.namespace}-%"
		names = frappe.db.sql_list(
			"SELECT DISTINCT parent FROM `tabRegistro de Fabricacion Linea` WHERE reporte LIKE %s", prefix
		)
		envelopes = frappe.db.sql_list(
			"SELECT name FROM `tabSobre Tecnico` WHERE registro_fabricacion IN %s", [tuple(names or [""])]
		)
		if envelopes:
			frappe.flags.fg_envelope_teardown = True
			try:
				for f in frappe.get_all("File", filters={"attached_to_doctype": "Sobre Tecnico", "attached_to_name": ["in", envelopes]}, pluck="name"):
					frappe.delete_doc("File", f, ignore_permissions=True, force=True)
			finally:
				frappe.flags.fg_envelope_teardown = False
			frappe.db.delete("Sobre Tecnico Documento", {"parent": ["in", envelopes]})
			frappe.db.delete("Sobre Tecnico", {"name": ["in", envelopes]})
			frappe.db.delete("Version", {"ref_doctype": "Sobre Tecnico", "docname": ["in", envelopes]})
			frappe.db.delete("Comment", {"reference_doctype": "Sobre Tecnico", "reference_name": ["in", envelopes]})
		if names:
			frappe.db.delete("Registro de Fabricacion Linea", {"parent": ["in", names]})
			frappe.db.delete("Registro de Fabricacion", {"name": ["in", names]})
			frappe.db.delete("Version", {"ref_doctype": "Registro de Fabricacion", "docname": ["in", names]})
		frappe.db.commit()

	# -- helpers -------------------------------------------------------------------

	def _as(self, user, fn, *args, **kwargs):
		frappe.set_user(user)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	def _sent(self, label, qtys, customers=None):
		item = self._item(label)
		customers = customers or self.customers + self.more_customers
		gestiones = [self._gestion(self._report(item, q, customer=customers[min(i, len(customers) - 1)]).name).name for i, q in enumerate(qtys)]
		res = self._as(self.jefe, api.enviar_a_produccion, gestiones)
		self.assertEqual(res["enviados"], len(qtys), res)
		return item, gestiones

	def _fabricate(self, item, cantidad, lote="L-001", user=None, rid=None, **kwargs):
		return self._as(
			user or self.produccion, fab_api.registrar_fabricacion, item, fx.UOM, cantidad, lote, kwargs.get("observaciones"), rid or str(uuid.uuid4())
		)

	def _group(self, item):
		groups = [g for g in self._as(self.produccion, prod_api.get_warehouse_requests)["groups"] if g["item_code"] == item]
		return groups[0] if groups else None

	def _ledger(self):
		return tuple(frappe.db.count(dt) for dt in ("Stock Entry", "Stock Ledger Entry", "GL Entry", "Work Order", "BOM"))

	# -- 1. full circuit ---------------------------------------------------------------

	def test_01_full_circuit_partial_then_complete(self):
		item, gestiones = self._sent("GALON ALCOHOL ETILICO 70%", [1, 2])
		reports = [frappe.db.get_value("Gestion Faltante", g, "reporte") for g in gestiones]
		report_before = [frappe.db.get_value("Reporte de Faltante", r, ["status", "qty_faltante", "modified"]) for r in reports]
		before = self._ledger()
		group = self._group(item)
		self.assertEqual((flt(group["qty"]), group["pedidos"]), (3, 2))
		# partial: 1 -> the oldest order
		res = self._fabricate(item, 1, lote="L-0001")
		self.assertEqual((flt(res["cantidad_asignada"]), flt(res["cantidad_sin_asignar"]), res["lote"]), (1, 0, "L-0001"))
		self.assertEqual(res["responsable_nombre"], "Operario Producción")
		self.assertEqual([flt(x["cantidad"]) for x in res["lineas"]], [1])
		self.assertEqual(flt(frappe.db.get_value("Gestion Faltante", gestiones[0], "qty_fabricada")), 1)
		group = self._group(item)
		self.assertEqual((flt(group["qty"]), flt(group["fabricado"]), group["pedidos"]), (2, 0, 1))  # first order done, it left
		# the rest
		self._fabricate(item, 2, lote="L-0002")
		self.assertIsNone(self._group(item))  # every request made: it left Pendientes
		for g in gestiones:
			d = frappe.db.get_value("Gestion Faltante", g, ["qty_fabricada", "fabricacion_completa_en", "estado_compra"], as_dict=True)
			self.assertTrue(d.fabricacion_completa_en)
			self.assertEqual(d.estado_compra, "Enviado a producción")
		self.assertEqual(sum(flt(frappe.db.get_value("Gestion Faltante", g, "qty_fabricada")) for g in gestiones), 3)
		# COMPLETADAS: one product row for the day with the total and both records
		hist = self._as(self.produccion, fab_api.get_historial_fabricacion)
		product = next(p for d in hist["dias"] for p in d["productos"] if p["item_code"] == item)
		self.assertEqual((flt(product["total"]), sorted(r["lote"] for r in product["registros"])), (3, ["L-0001", "L-0002"]))
		# nothing else moved: no stock, GL, Work Order or BOM; the reports untouched
		self.assertEqual(self._ledger(), before)
		self.assertEqual([frappe.db.get_value("Reporte de Faltante", r, ["status", "qty_faltante", "modified"]) for r in reports], report_before)
		# once fabricated it is no longer returned to purchase
		out = self._as(self.jefe, api.devolver_a_compra, [gestiones[0]])
		self.assertTrue(out["errors"])

	def test_02_consolidated_nine_orders_one_registration(self):
		item, gestiones = self._sent("GALON DESINFECTANTE", [2, 1, 1, 2, 1, 1, 1, 2, 1])
		self.assertEqual(flt(self._group(item)["qty"]), 12)
		res = self._fabricate(item, 12)
		self.assertEqual((len(res["lineas"]), flt(res["cantidad_asignada"])), (9, 12))
		self.assertIsNone(self._group(item))

	def test_03_more_than_requested_is_recorded_never_lost(self):
		item, _g = self._sent("LITRO JABON NEUTRO", [2])
		res = self._fabricate(item, 5)
		self.assertEqual((flt(res["cantidad"]), flt(res["cantidad_asignada"]), flt(res["cantidad_sin_asignar"])), (5, 2, 3))

	def test_04_idempotent_and_validated(self):
		item, gestiones = self._sent("CUÑETE CLORO", [4])
		rid = str(uuid.uuid4())
		first = self._fabricate(item, 1, rid=rid)
		again = self._fabricate(item, 1, rid=rid)
		self.assertEqual((again["repeated"], again["name"]), (True, first["name"]))
		self.assertEqual(flt(frappe.db.get_value("Gestion Faltante", gestiones[0], "qty_fabricada")), 1)
		for bad in ({"cantidad": 0}, {"cantidad": -1}, {"cantidad": "abc"}, {"lote": ""}, {"lote": "x" * 141}):
			kwargs = {"cantidad": 1, "lote": "L-9"} | bad
			with self.assertRaises(frappe.ValidationError):
				self._fabricate(item, kwargs["cantidad"], lote=kwargs["lote"])
		other = self._item("GALON SIN SOLICITUD")
		with self.assertRaises(frappe.ValidationError):
			self._fabricate(other, 1)
		self.assertEqual(flt(frappe.db.get_value("Gestion Faltante", gestiones[0], "qty_fabricada")), 1)

	def test_05_request_with_work_order_keeps_its_work_order_untouched(self):
		item = self._item("CUÑETE HIPOCLORITO 13")
		frappe.db.set_value("Item", item, "default_material_request_type", "Manufacture")
		doc = frappe.get_doc("Item", item)
		doc.append("item_defaults", {"company": fx.COMPANY, "default_warehouse": self.wh})
		doc.save()
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": item,
				"quantity": 1,
				"company": fx.COMPANY,
				"currency": frappe.db.get_value("Company", fx.COMPANY, "default_currency"),
				"conversion_rate": 1,
				"items": [{"item_code": self.raw, "qty": 1, "uom": fx.UOM, "rate": 10, "source_warehouse": self.wh_raw}],
			}
		)
		bom.insert()
		bom.submit()
		self.world._track(bom)
		g = self._gestion(self._report(item, 3).name).name
		wo = self._as(self.jefe, api.enviar_a_produccion, [g])["results"][0]["work_order"]
		self.world.track_existing("Work Order", wo)
		before = self._ledger()
		wo_before = frappe.db.get_value("Work Order", wo, ["qty", "produced_qty", "status", "docstatus", "modified"])
		self._fabricate(item, 3)
		self.assertEqual(frappe.db.get_value("Work Order", wo, ["qty", "produced_qty", "status", "docstatus", "modified"]), wo_before)
		self.assertEqual(self._ledger(), before)
		self.assertIsNone(self._group(item))

	# -- 2. access ---------------------------------------------------------------------

	def test_06_only_production_roles_and_methods(self):
		item, gestiones = self._sent("BOTELLA ALCOHOL GEL", [2])
		for user in (self.jefe, self.bodega, self.comprador, self.facturacion, self.vendedora):
			with self.assertRaises(frappe.PermissionError):
				self._fabricate(item, 1, user=user)
			with self.assertRaises(frappe.PermissionError):
				self._as(user, fab_api.get_historial_fabricacion)
		self.assertEqual(flt(frappe.db.get_value("Gestion Faltante", gestiones[0], "qty_fabricada")), 0)
		self.assertEqual(self._fabricate(item, 1, user=self.jefe_produccion)["responsable_nombre"], "Jefe Producción")
		self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[fab_api.registrar_fabricacion], ["POST"])
		self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[fab_api.get_historial_fabricacion], ["GET"])

	def test_07_records_closed_to_desk(self):
		item, _g = self._sent("ENVASE CREMERA", [1])
		name = self._fabricate(item, 1)["name"]
		doc = frappe.get_doc("Registro de Fabricacion", name)
		doc.lote = "cambiado"
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			frappe.delete_doc("Registro de Fabricacion", name)
		fresh = frappe.new_doc("Registro de Fabricacion")
		fresh.update({"item_code": item, "cantidad": 1, "lote": "X", "client_request_id": str(uuid.uuid4())})
		with self.assertRaises(frappe.PermissionError):
			fresh.insert(ignore_permissions=True)
		self.assertIs(fsvc.is_authorized(fresh), False)

	def test_08_ui_contract(self):
		path = frappe.get_app_path("fabergray_erp", "fabrigray_erp", "page", "produccion", "produccion.js")
		with open(path, encoding="utf-8") as f:
			js = f.read()
		self.assertIn('__("REALIZAR FABRICACIÓN")', js)
		self.assertIn('"registrar_fabricacion"', js)
		self.assertIn('{ fieldtype: "Data", fieldname: "lote", label: __("Lote"), reqd: 1 }', js)
		self.assertIn("client_request_id: request_id", js)
		self.assertIn('__("FABRICACIONES COMPLETADAS")', js)
		self.assertIn('fabergray_erp.api.produccion_fabricacion.', js)

	# -- 3. Bodega: completed administratively, physically pending -------------------

	def _order_with_pick_list(self, lines, picked=None):
		"""lines [(item, qty)] -> (sales order, pick list, {item: report});
		`picked` {item: qty really picked} -- the rest is a reported shortage."""
		picked = picked or {}
		for item, qty in lines:
			self.world.stock_up(item, self.wh, qty)  # the rows exist; Bin only
			frappe.db.set_value("Item", item, "valuation_rate", 100)  # the real Material Issue of what is picked
		so, so_rows = self._order(self.customers[0], lines)
		pl = self.world.pick_list_for(so, self.wh, full_lines=True)
		reports = {}
		for item, qty in lines:
			row = next(x for x in pl.locations if x.item_code == item)
			if picked.get(item):
				frappe.db.set_value("Pick List Item", row.name, "picked_qty", picked[item])
			if picked.get(item, 0) < qty:
				r = self._report(item, qty - picked.get(item, 0), so=so, so_rows=so_rows)
				frappe.db.set_value("Reporte de Faltante", r.name, {"pick_list": pl.name, "pick_list_item": row.name})
				reports[item] = r.name
				self.world.stock_up(item, self.wh, 0)  # nothing physically there
		for item, qty in picked.items():
			self.world.stock_up(item, self.wh, 0)
			self.world.stock_up_real(item, self.wh, qty)  # really there: its Material Issue is real
		frappe.db.set_value("Pick List", pl.name, {"fg_started_by": self.bodega, "fg_started_on": frappe.utils.now_datetime()})
		if not frappe.db.exists("User Permission", {"user": self.bodega, "allow": "Warehouse", "for_value": self.wh}):
			self.world.warehouse_user_permission(self.bodega, self.wh)
		return so, pl.name, reports

	def _policy(self, enabled):
		from fabergray_erp.fulfillment import bodega_settings

		bodega_settings.set_force_complete(bool(enabled))

	def _sle(self, item):
		return frappe.db.count("Stock Ledger Entry", {"item_code": item, "is_cancelled": 0})

	def test_09_completar_pedido_administratively_production_pending(self):
		from fabergray_erp.api import bodega as bodega_api
		from fabergray_erp.api import facturacion
		from fabergray_erp.fulfillment import bodega_settings

		initial = bodega_settings.force_complete_enabled()
		self.addCleanup(self._policy, initial)
		liquid = self._item("GALON JABON LIQUIDO")
		other = self._item("TRAPERO MICROFIBRA")
		_so, pl, reports = self._order_with_pick_list([(liquid, 4), (other, 2)], picked={other: 2})
		g = self._gestion(reports[liquid]).name
		self.assertEqual(self._as(self.jefe, api.enviar_a_produccion, [g])["enviados"], 1)
		# policy OFF: the 0-picked line still blocks, as always
		self._policy(False)
		with self.assertRaises(frappe.ValidationError):
			self._as(self.bodega, bodega_api.finish_picking, pl)
		self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 0)
		# policy ON: COMPLETAR PEDIDO closes it with what was really picked
		self._policy(True)
		res = self._as(self.bodega, bodega_api.finish_picking, pl)
		self.assertEqual([(x["item_code"], x["qty"]) for x in res["pending_production"]], [(liquid, 4)])
		doc = frappe.get_doc("Pick List", pl)
		picked = {r.item_code: flt(r.picked_qty) for r in doc.locations}
		self.assertEqual((doc.docstatus, picked[liquid], picked[other]), (1, 0, 2))  # never invented
		self.assertEqual(self._sle(liquid), 0)  # nothing left inventory for it
		self.assertTrue(frappe.db.exists("Comment", {"reference_doctype": "Pick List", "reference_name": pl, "content": ["like", "%pendiente de fabricación%"]}))
		# Facturación bills what was picked (the liquid is not billed now)
		rows = {r.item_code: r for r in doc.locations}
		self.assertEqual((facturacion.invoice_qty(doc, rows[liquid]), facturacion.invoice_qty(doc, rows[other])), (0, 2))
		# the request stays active in Producción: administrative vs physical
		def request_row():
			return next(r for gr in self._as(self.produccion, prod_api.get_warehouse_requests)["groups"] if gr["item_code"] == liquid for r in gr["rows"])
		self.assertIn("Completado administrativamente", request_row()["administrativo"])
		self.assertEqual(request_row()["fisico"], "Pendiente de fabricar")
		self.assertEqual(frappe.db.get_value("Reporte de Faltante", reports[liquid], "status"), "Abierto")
		# invoiced: still pending in Producción
		frappe.db.set_value("Pick List", pl, "fg_invoicing_status", "Facturado")
		self.assertIn("facturado", request_row()["administrativo"].lower())
		self._fabricate(liquid, 1)
		self.assertIn("no registrado en inventario", request_row()["fisico"])
		self._fabricate(liquid, 3)
		self.assertIsNone(self._group(liquid))
		self.assertEqual(self._sle(liquid), 0)  # made, not registered in inventory

	def test_10_other_shortages_keep_blocking(self):
		from fabergray_erp.api import bodega as bodega_api
		from fabergray_erp.fulfillment import bodega_settings

		initial = bodega_settings.force_complete_enabled()
		self.addCleanup(self._policy, initial)
		self._policy(True)
		liquid = self._item("CUÑETE SUAVIZANTE")
		varios = self._item("ESCOBA SUAVE")
		_so, pl, reports = self._order_with_pick_list([(liquid, 2), (varios, 1)])
		self._as(self.jefe, api.enviar_a_produccion, [self._gestion(reports[liquid]).name])
		# the VARIOS shortage (not sent to production, 0 picked) still blocks
		with self.assertRaises(frappe.ValidationError):
			self._as(self.bodega, bodega_api.finish_picking, pl)
		self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 0)
		self.assertEqual(sum(flt(x) for x in frappe.get_all("Pick List Item", filters={"parent": pl}, pluck="picked_qty")), 0)

	# -- 4. SOBRE TÉCNICO -----------------------------------------------------------

	def _envelope_of(self, item):
		rec = self._fabricate(item, 1, lote="LT-ST-1")
		self.assertTrue(rec["sobre"])
		return rec["sobre"]["name"]

	def test_11_envelope_approvals_by_jefe_de_produccion_audited(self):
		item, _g = self._sent("GALON DESENGRASANTE", [2])
		env = self._envelope_of(item)
		data = self._as(self.produccion, fab_api.get_sobre_tecnico, env)
		self.assertEqual((data["estado"], data["mp"]["estado"], data["pt"]["estado"], data["lote"], data["puede_aprobar"]), ("Pendiente", "Pendiente", "Pendiente", "LT-ST-1", False))
		with self.assertRaises(frappe.PermissionError):
			self._as(self.produccion, fab_api.aprobar_sobre_tecnico, env, "mp", "Aprobado")
		out = self._as(self.jefe_produccion, fab_api.aprobar_sobre_tecnico, env, "mp", "Aprobado", "Materia prima conforme")
		self.assertEqual((out["mp"]["estado"], out["mp"]["por"], out["estado"]), ("Aprobado", "Jefe Producción", "Pendiente"))
		with self.assertRaises(frappe.ValidationError):
			self._as(self.jefe_produccion, fab_api.aprobar_sobre_tecnico, env, "pt", "Rechazado", "")
		self.assertEqual(self._as(self.jefe_produccion, fab_api.aprobar_sobre_tecnico, env, "pt", "Rechazado", "pH fuera de rango")["estado"], "Rechazado")
		self.assertEqual(self._as(self.jefe_produccion, fab_api.aprobar_sobre_tecnico, env, "pt", "Aprobado", "Reproceso conforme")["estado"], "Aprobado")
		# an approved one is definitive: never "approved again", only rectified with a reason
		with self.assertRaises(frappe.ValidationError):
			self._as(self.jefe_produccion, fab_api.aprobar_sobre_tecnico, env, "mp", "Aprobado", "otra vez")
		with self.assertRaises(frappe.ValidationError):
			self._as(self.jefe_produccion, fab_api.aprobar_sobre_tecnico, env, "mp", "Rechazado", "lote contaminado", None)
		rect = self._as(self.jefe_produccion, fab_api.aprobar_sobre_tecnico, env, "mp", "Rechazado", "", "Certificado del proveedor vencido")
		self.assertEqual((rect["mp"]["estado"], rect["estado"]), ("Rechazado", "Rechazado"))
		hist = rect["revisiones"]
		mp, pt = "Aprobado de materia prima", "Aprobado de producto terminado"
		self.assertEqual(
			[(h["tipo"], h["de"], h["a"], h["rectificacion"]) for h in hist],
			[
				(mp, "Pendiente", "Aprobado", False),
				(pt, "Pendiente", "Rechazado", False),
				(pt, "Rechazado", "Aprobado", False),
				(mp, "Aprobado", "Rechazado", True),
			],
		)
		self.assertEqual(hist[0]["por"], "Jefe Producción")  # the original approval is kept
		self.assertEqual(hist[-1]["motivo"], "Certificado del proveedor vencido")
		self.assertEqual(frappe.db.count("Comment", {"reference_doctype": "Sobre Tecnico", "reference_name": env, "comment_type": "Info"}), 4)
		doc = frappe.get_doc("Sobre Tecnico", env)
		doc.mp_estado = "Rechazado"
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		for user in (self.jefe, self.bodega, self.comprador):
			with self.assertRaises(frappe.PermissionError):
				self._as(user, fab_api.get_sobre_tecnico, env)

	def test_12_private_documents_and_zip(self):
		import base64
		import io
		import zipfile
		from unittest.mock import patch

		item, _g = self._sent("BOTELLA ALCOHOL 70", [1])
		env = self._envelope_of(item)
		from pypdf import PdfWriter

		buf = io.BytesIO()
		writer = PdfWriter()
		writer.add_blank_page(width=200, height=200)
		writer.write(buf)
		content = buf.getvalue()
		out = self._as(self.produccion, fab_api.subir_documento_sobre, env, "Ficha técnica", "ficha.pdf", "data:application/pdf;base64," + base64.b64encode(content).decode())
		(doc,) = out["documentos"]
		self.assertEqual((doc["tipo"], doc["nombre"], doc["subido_por"]), ("Ficha técnica", "ficha.pdf", "Operario Producción"))
		file_name = frappe.db.get_value("Sobre Tecnico Documento", doc["row"], "file")
		self.assertEqual(frappe.db.get_value("File", file_name, ["is_private", "attached_to_doctype"]), (1, "Sobre Tecnico"))
		for bad in (("x.exe", content), ("vacio.pdf", b""), ("danado.pdf", b"%PDF-1.4 roto")):
			with self.assertRaises(frappe.ValidationError):
				self._as(self.produccion, fab_api.subir_documento_sobre, env, "Otro", bad[0], base64.b64encode(bad[1]).decode() or "")
		with self.assertRaises(frappe.ValidationError):
			self._as(self.produccion, fab_api.subir_documento_sobre, env, "Inventado", "a.pdf", base64.b64encode(content).decode())
		self._as(self.produccion, fab_api.descargar_documento_sobre, env, doc["row"])
		self.assertEqual(frappe.local.response.filecontent, content)
		with self.assertRaises(frappe.PermissionError):
			self._as(self.bodega, fab_api.descargar_documento_sobre, env, doc["row"])
		with patch("frappe.utils.pdf.get_pdf", return_value=b"%PDF-sobre"):
			self._as(self.produccion, fab_api.descargar_sobre_tecnico, env)
		z = zipfile.ZipFile(io.BytesIO(frappe.local.response.filecontent))
		names = z.namelist()
		self.assertIn("sobre_tecnico_LT-ST-1.pdf", names)
		self.assertTrue(any(n.startswith("documentos/01_") and n.endswith("ficha.pdf") for n in names))
		# technical documents are evidence: never deleted (Desk / REST included)
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc("File", file_name, ignore_permissions=True)
		self.assertTrue(frappe.db.exists("File", file_name))
		html = self._as(self.produccion, fab_api.ver_sobre_tecnico, env)["html"]
		self.assertIn("SOBRE TÉCNICO DE LOTE", html)
		self.assertIn("LT-ST-1", html)
		hist = self._as(self.produccion, fab_api.get_historial_fabricacion)
		rec = next(r for d in hist["dias"] for p in d["productos"] for r in p["registros"] if r["sobre"] and r["sobre"]["name"] == env)
		self.assertEqual(rec["sobre"]["documentos"], 1)


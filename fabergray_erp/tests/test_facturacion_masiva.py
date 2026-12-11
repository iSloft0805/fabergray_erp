# -*- coding: utf-8 -*-
"""FACTURACIÓN MASIVA -- real chain (Sales Order -> Pick List -> Bodega ->
api.facturacion_masiva -> worker -> FACTURAR) on isolated TestWorld data
(own warehouse, items, customers and invoice series). Covers access, server
pagination and filters, automatic validation and exclusions, the three
issuers and their own consecutive numbers, payment conditions, previously
registered issuer/terms, shortages, split quantities and units, idempotency,
two users, interruption/recovery, an individual error and its safe retry,
PDF generation independent of invoicing, and Recorridos eligibility --
without any accounting, stock or Cartera movement."""

import io
import json
import uuid
import zipfile
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, cint, flt, nowdate

from fabergray_erp import facturacion_masiva_service as service
from fabergray_erp.api import bodega, facturacion, recorridos
from fabergray_erp.api import facturacion_masiva as api
from fabergray_erp.fulfillment import shortage_invoice
from fabergray_erp.tests import fixtures as fx

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []

UNTOUCHED = ("Sales Invoice", "Payment Entry", "Journal Entry", "GL Entry", "Stock Ledger Entry", "Stock Entry", "Cartera Obligacion", "Cartera Pago", "Recorrido", "Recorrido Parada")


def fake_pdf(text):
	"""A real one-page PDF (wkhtmltopdf is not installed locally)."""
	from pypdf import PdfWriter

	writer = PdfWriter()
	writer.add_blank_page(width=200, height=200)
	writer.add_metadata({"/Title": text})
	buf = io.BytesIO()
	writer.write(buf)
	return buf.getvalue()


class FacturacionMasivaMixin:
	@classmethod
	def _setup_world(cls, label):
		cls.world = fx.TestWorld(real_stock=True)
		cls.addClassCleanup(cls.world.cleanup)
		cls.addClassCleanup(cls._delete_batches)
		ns = cls.world.namespace
		low = ns.lower()
		cls.label = label
		cls.wh = cls.world.warehouse(f"{label} WH {ns}")
		cls.item_a = cls.world.item(f"{label}-A-{ns}")
		cls.item_b = cls.world.item(f"{label}-B-{ns}")
		cls.box_item = cls.world.item(f"{label}-BOX-{ns}")
		doc = frappe.get_doc("Item", cls.box_item.name)
		doc.append("uoms", {"uom": "Box", "conversion_factor": 6})
		doc.save()
		for item in (cls.item_a, cls.item_b, cls.box_item):
			cls.world.stock_up(item.name, cls.wh.name, 100000, rate=50)
		cls.customers = [cls.world.customer(f"{label} Cliente {i} {ns}") for i in range(3)]
		cls.bodega_user = cls.world.user(f"{label.lower()}-bod-{low}@example.com", ["Bodega"])
		cls.world.warehouse_user_permission(cls.bodega_user, cls.wh.name)
		cls.fact_user = cls.world.user(f"{label.lower()}-fact-{low}@example.com", ["Facturación"])
		cls.bulk_user = cls.world.user(f"{label.lower()}-fm-{low}@example.com", ["Facturación", service.ROLE], "Facturadora Masiva")
		cls.bulk_user_2 = cls.world.user(f"{label.lower()}-fm2-{low}@example.com", ["Facturación", service.ROLE], "Segunda Facturadora")
		cls.sm_user = cls.world.user(f"{label.lower()}-sm-{low}@example.com", ["System Manager", "Facturación"])
		cls.recorrido_user = cls.world.user(f"{label.lower()}-rec-{low}@example.com", ["Recorrido"])

	@classmethod
	def _delete_batches(cls):
		frappe.set_user("Administrator")
		users = [cls.bulk_user, cls.bulk_user_2, cls.sm_user]
		for name in frappe.get_all(service.BATCH, filters={"requested_by": ["in", users]}, pluck="name"):
			for f in frappe.get_all("File", filters={"attached_to_doctype": service.BATCH, "attached_to_name": name}, pluck="name"):
				frappe.delete_doc("File", f, ignore_permissions=True, force=True)
			frappe.db.delete(service.ITEM, {"facturacion_masiva": name})
			frappe.db.delete(service.BATCH, {"name": name})
			frappe.db.delete("Comment", {"reference_doctype": service.BATCH, "reference_name": name})
		frappe.db.commit()

	# -- data -----------------------------------------------------------------
	def _completed(self, lines, customer=None, picked=None):
		"""lines: [(item, qty, rate[, uom])]. Real Bodega picking + COMPLETAR
		PEDIDO; `picked` maps item_code -> picked stock qty (default: all)."""
		customer = customer or self.customers[0]
		items = []
		for line in lines:
			row = {"item_code": line[0].name, "warehouse": self.wh.name, "qty": line[1], "rate": line[2]}
			if len(line) > 3:
				row["uom"] = line[3]
			items.append(row)
		so = self.world.multi_item_sales_order(customer.name, items)
		pl = self.world.pick_list_for(so, self.wh.name)
		with fx.as_user(self.bodega_user):
			bodega.start_picking(pl.name)
			for row in bodega.get_pick_list(pl.name)["rows"]:
				qty = (picked or {}).get(row["item_code"], row["qty_solicitada"])
				bodega.set_picked_qty(pl.name, row["row_name"], qty)
			bodega.finish_picking(pl.name)
		for se in frappe.get_all("Stock Entry", filters={"pick_list": pl.name}, pluck="name"):
			self.world.track_existing("Stock Entry", se)
		return so, frappe.get_doc("Pick List", pl.name)

	def _orders(self, n, customer=None):
		return [self._completed([(self.item_a, 2, 100)], customer=customer)[1].name for _i in range(n)]

	def _filters(self, **kw):
		return {"customer": self.label, **kw}

	# -- api ------------------------------------------------------------------
	def _as(self, user, fn, *args, **kwargs):
		with fx.as_user(user):
			return fn(*args, **kwargs)

	def _summary(self, pick_lists=None, options=None, user=None, select_all=0, filters=None, excluded=None):
		return self._as(
			user or self.bulk_user,
			api.get_summary,
			filters=json.dumps(filters or self._filters()),
			options=json.dumps(options or {}),
			select_all=select_all,
			pick_lists=json.dumps(pick_lists or []),
			excluded_pick_lists=json.dumps(excluded or []),
		)

	def _confirm(self, pick_lists=None, options=None, user=None, select_all=0, filters=None, request_id=None, summary=None, excluded=None):
		summary = summary or self._summary(pick_lists, options, user, select_all, filters, excluded)
		result = self._as(
			user or self.bulk_user,
			api.confirm,
			filters=json.dumps(filters or self._filters()),
			options=json.dumps(options or {}),
			select_all=select_all,
			pick_lists=json.dumps(pick_lists or []),
			excluded_pick_lists=json.dumps(excluded or []),
			values_confirmed=1,
			issuer_confirmed=1,
			fingerprint=summary["fingerprint"],
			client_request_id=request_id or str(uuid.uuid4()),
		)
		return result

	def _items(self, batch):
		return {
			r.pick_list: r
			for r in frappe.get_all(
				service.ITEM,
				filters={"facturacion_masiva": batch},
				fields=["pick_list", "result", "message", "issuer", "invoice_number", "invoice_number_display", "invoiced_total", "payment_method", "due_date", "attempts", "pdf_status", "pdf_error", "active_order_lock"],
			)
		}

	def _counts(self):
		return {dt: frappe.db.count(dt) for dt in UNTOUCHED}

	def _series(self):
		out = {}
		for issuer, cfg in self.world.invoice_numbering.items():
			row = frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = %s", cfg["series"])
			# a series not used yet starts at its configured number
			out[issuer] = cint(row[0][0]) if row else cint(cfg["start"]) - 1
		return out


GENERAL = {"issuer": "integrandoMAS", "payment_method": "Contado", "due_mode": "sugerido"}


class TestFacturacionMasiva(FacturacionMasivaMixin, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._setup_world("FGFM")

	def setUp(self):
		super().setUp()
		frappe.flags.facturacion_masiva_defer_pdf = True
		self.addCleanup(frappe.flags.pop, "facturacion_masiva_defer_pdf", None)

	# =====================================================================
	# Access
	# =====================================================================

	def test_01_access_restricted_to_system_manager_and_authorized_users(self):
		self.assertFalse(self._as(self.fact_user, api.get_config)["allowed"])
		for fn in (lambda: api.get_orders(json.dumps(self._filters())), lambda: api.get_history()):
			with self.assertRaises(frappe.PermissionError):
				self._as(self.fact_user, fn)
		self.assertTrue(self._as(self.bulk_user, api.get_config)["allowed"])
		self.assertTrue(self._as(self.sm_user, api.get_config)["allowed"])
		self._as(self.sm_user, api.get_orders, json.dumps(self._filters()))
		# the role was never granted to anyone automatically
		self.assertEqual(
			set(frappe.get_all("Has Role", filters={"role": service.ROLE, "parenttype": "User"}, pluck="parent"))
			- {self.bulk_user, self.bulk_user_2},
			set(),
		)

	# =====================================================================
	# Preview: server pagination, filters, read-only
	# =====================================================================

	def test_02_server_pagination_filters_and_read_only_preview(self):
		c1, c2 = self.customers[1], self.customers[2]
		mine = [self._completed([(self.item_a, 1, 100)], customer=c1)[1].name for _ in range(3)]
		other = self._completed([(self.item_b, 1, 100)], customer=c2)[1].name
		series, counts = self._series(), self._counts()
		modified = {n: frappe.db.get_value("Pick List", n, "modified") for n in mine + [other]}

		res = self._as(self.bulk_user, api.get_orders, json.dumps({"customer": c1.customer_name}), json.dumps(GENERAL), 1, 2)
		self.assertEqual((res["total"], len(res["rows"]), sorted(res["all_names"])), (3, 2, sorted(mine)))
		page2 = self._as(self.bulk_user, api.get_orders, json.dumps({"customer": c1.customer_name}), json.dumps(GENERAL), 2, 2)
		self.assertEqual(len(page2["rows"]), 1)
		self.assertEqual({r["pick_list"] for r in res["rows"] + page2["rows"]}, set(mine))
		row = res["rows"][0]
		self.assertTrue(row["eligible"], row)
		self.assertEqual((row["total"], row["references"], row["quantities"], row["issuer"], row["payment_method"], row["due_date"]), (100, 1, "1 Nos", "integrandoMAS", "Contado", nowdate()))
		self.assertEqual(row["state"], service.STATE_COMPLETE)

		by_pl = self._as(self.bulk_user, api.get_orders, json.dumps({"pick_list": other}))
		self.assertEqual(by_pl["all_names"], [other])
		so = frappe.db.get_value("Pick List Item", {"parent": other}, "sales_order")
		self.assertEqual(self._as(self.bulk_user, api.get_orders, json.dumps({"order": so}))["all_names"], [other])
		today = nowdate()
		self.assertIn(other, self._as(self.bulk_user, api.get_orders, json.dumps({"date_from": today, "date_to": today, "customer": c2.customer_name}))["all_names"])
		self.assertEqual(self._as(self.bulk_user, api.get_orders, json.dumps({"date_from": add_days(today, 1), "customer": c2.customer_name}))["total"], 0)
		self.assertEqual(self._as(self.bulk_user, api.get_orders, json.dumps({"issuer": "ecoluminar", "customer": c2.customer_name}))["total"], 0)
		self.assertEqual(self._as(self.bulk_user, api.get_orders, json.dumps({"issuer": service.ISSUER_NONE, "customer": c2.customer_name}))["total"], 1)
		self.assertEqual(self._as(self.bulk_user, api.get_orders, json.dumps({"state": "faltantes", "customer": c2.customer_name}))["total"], 0)

		summary = self._summary(mine, GENERAL, filters={"customer": c1.customer_name})
		self.assertEqual((summary["summary"]["eligible"], summary["summary"]["total"]), (3, 300))
		# preview + summary: nothing written, no number reserved
		self.assertEqual(self._series(), series)
		self.assertEqual(self._counts(), counts)
		self.assertEqual({n: frappe.db.get_value("Pick List", n, "modified") for n in modified}, modified)
		self.assertEqual(frappe.db.count(service.BATCH, {"requested_by": self.bulk_user}), 0)
		# leave them invoiced so they do not pollute later tests
		self._confirm(mine + [other], GENERAL, filters={"customer": self.label})

	# =====================================================================
	# The main flow: 10 orders, three issuers, different terms
	# =====================================================================

	def test_03_ten_orders_three_issuers_own_consecutives_and_terms(self):
		orders = self._orders(10, customer=self.customers[0])
		series, counts = self._series(), self._counts()
		overrides = {
			orders[3]: {"issuer": "ecoluminar"},
			orders[4]: {"issuer": "ecoluminar", "payment_method": "Crédito", "due_date": str(add_days(nowdate(), 30))},
			orders[5]: {"issuer": "3CORAZONESCAFES", "payment_method": "Transferencia"},
			orders[6]: {"issuer": "3CORAZONESCAFES", "payment_method": "Efectivo"},
		}
		options = {"issuer": "integrandoMAS", "payment_method": "Crédito", "due_mode": "dias", "due_days": 45, "overrides": overrides}
		summary = self._summary(orders, options)
		s = summary["summary"]
		self.assertEqual((s["selected"], s["eligible"], s["excluded"], s["total"]), (10, 10, 0, 2000))
		self.assertEqual({r["issuer"]: (r["count"], r["total"]) for r in s["by_issuer"]}, {"integrandoMAS": (6, 1200), "ecoluminar": (2, 400), "3CORAZONESCAFES": (2, 400)})
		self.assertEqual({r["payment_method"]: r["count"] for r in s["by_payment_method"]}, {"Crédito": 8, "Transferencia": 1, "Efectivo": 1})

		result = self._confirm(orders, options, summary=summary)
		self.assertEqual((result["status"], result["invoiced"], result["failed"], result["skipped"]), (service.STATUS_DONE, 10, 0, 0))
		self.assertEqual(result["invoiced_total"], 2000)
		items = self._items(result["name"])
		# one invoice per order, consecutive per issuer, never repeated
		numbers = {}
		for pl in orders:
			doc = frappe.get_doc("Pick List", pl)
			self.assertEqual((doc.fg_invoicing_status, doc.fg_invoicing_validation, doc.fg_invoicing_bulk_batch), ("Facturado", facturacion.INVOICING_VALIDATION_AUTOMATIC, result["name"]))
			self.assertEqual(doc.fg_invoice_issuer, items[pl].issuer)
			self.assertTrue(doc.fg_invoice_snapshot)
			# the physical checklist was NOT marked
			self.assertEqual({cint(r.fg_invoicing_checked) for r in doc.locations}, {0})
			self.assertTrue(frappe.db.exists("Comment", {"reference_doctype": "Pick List", "reference_name": pl, "content": ["like", "%validación automática%"]}))
			numbers.setdefault(doc.fg_invoice_issuer, []).append(cint(doc.fg_invoice_number))
		for issuer, nums in numbers.items():
			self.assertEqual(sorted(nums), list(range(series[issuer] + 1, series[issuer] + 1 + len(nums))), issuer)
		self.assertEqual(self._series(), {i: series[i] + len(numbers.get(i, [])) for i in series})
		self.assertEqual(frappe.db.get_value("Pick List", orders[4], ["fg_invoice_payment_method", "fg_invoice_due_date"]), ("Crédito", frappe.utils.getdate(add_days(nowdate(), 30))))
		self.assertEqual(frappe.db.get_value("Pick List", orders[0], "fg_invoice_due_date"), frappe.utils.getdate(add_days(nowdate(), 45)))
		self.assertEqual(frappe.db.get_value("Pick List", orders[5], "fg_invoice_payment_method"), "Transferencia")
		# an individual payment method keeps the general due rule (45 days)
		self.assertEqual(frappe.db.get_value("Pick List", orders[5], "fg_invoice_due_date"), frappe.utils.getdate(add_days(nowdate(), 45)))
		# no accounting, stock, Cartera or route movement
		self.assertEqual(self._counts(), counts)
		# locks released; history and status visible
		self.assertEqual({i.active_order_lock for i in items.values()}, {None})
		history = self._as(self.bulk_user, api.get_history)
		self.assertEqual(history["rows"][0]["name"], result["name"])
		self.assertEqual(history["rows"][0]["requested_by_name"], "Facturadora Masiva")
		# Recorridos: every one now eligible; nothing created automatically
		with fx.as_user(self.recorrido_user):
			available = {r["pick_list"] for r in recorridos.get_available_orders(txt=self.label, page_length=100)["pick_lists"]}
		self.assertTrue(set(orders) <= available)

	# =====================================================================
	# Automatic validation and exclusions
	# =====================================================================

	def test_04_exclusions_with_exact_reasons(self):
		ok = self._orders(1, self.customers[1])[0]
		already = self._orders(1, self.customers[1])[0]
		self._confirm([already], GENERAL, filters={"customer": self.label})
		no_terms = self._orders(1, self.customers[1])[0]
		bad_date = self._orders(1, self.customers[1])[0]
		options = {**GENERAL, "overrides": {no_terms: {"payment_method": "Cheque"}, bad_date: {"due_date": str(add_days(nowdate(), -1))}}}
		summary = self._summary([ok, already, no_terms, bad_date], options)
		s = summary["summary"]
		self.assertEqual((s["selected"], s["eligible"], s["excluded"]), (4, 1, 3))
		reasons = {r["pick_list"]: r["reason"] for r in summary["excluded_rows"]}
		self.assertIn("Ya no está pendiente", reasons[already])
		self.assertIn("Forma de pago no permitida", reasons[no_terms])
		self.assertIn("no puede ser anterior", reasons[bad_date])
		# no issuer chosen and none assigned: excluded, never guessed
		summary = self._summary([ok], {"payment_method": "Contado"})
		self.assertEqual(summary["excluded_rows"][0]["reason"], service.reason_text("sin_empresa"))
		self._confirm([ok, no_terms, bad_date], GENERAL)

	def test_05_previously_assigned_issuer_and_terms_are_kept_or_replaced_explicitly(self):
		kept, changed = self._orders(2, self.customers[2])
		with fx.as_user(self.fact_user):
			facturacion.set_invoice_issuer(kept, "ecoluminar")
			facturacion.set_invoice_issuer(changed, "ecoluminar")
			facturacion.set_invoice_payment_terms(kept, "Crédito", str(add_days(nowdate(), 60)))
		options = {**GENERAL, "overrides": {changed: {"issuer": "3CORAZONESCAFES"}}}
		summary = self._summary([kept, changed], options)
		rows = {r["pick_list"]: r for r in summary["eligible_rows"]}
		self.assertEqual((rows[kept]["issuer"], rows[kept]["payment_method"], rows[kept]["due_date"]), ("ecoluminar", "Crédito", str(add_days(nowdate(), 60))))
		self.assertTrue(any("se conserva" in w for w in rows[kept]["warnings"]))
		self.assertTrue(any("se conservan" in w for w in rows[kept]["warnings"]))
		self.assertTrue(rows[changed]["issuer_changed"])
		self.assertTrue(any("Reemplaza la empresa ya asignada ecoluminar" in w for w in rows[changed]["warnings"]))
		self.assertEqual(summary["summary"]["issuer_changes"], 1)
		result = self._confirm([kept, changed], options, summary=summary)
		self.assertEqual(result["invoiced"], 2)
		self.assertEqual(frappe.db.get_value("Pick List", kept, "fg_invoice_issuer"), "ecoluminar")
		self.assertEqual(frappe.db.get_value("Pick List", changed, "fg_invoice_issuer"), "3CORAZONESCAFES")
		self.assertTrue(frappe.db.exists("Comment", {"reference_name": changed, "content": ["like", "%Empresa reemplazada explícitamente%"]}))

	def test_06_shortage_authorized_split_quantities_and_units(self):
		# a draft authorized with shortages: bills the ordered quantity, not dispatched
		so = self.world.multi_item_sales_order(self.customers[0].name, [{"item_code": self.item_a.name, "warehouse": self.wh.name, "qty": 4, "rate": 100}])
		pl = self.world.pick_list_for(so, self.wh.name)
		with fx.as_user(self.bodega_user):
			bodega.start_picking(pl.name)
		shortage_invoice.set_authorization(frappe.get_doc("Pick List", pl.name))
		# boxes of 6 billed in boxes (2 x 600 = 1200), plus a second product
		_so2, boxes = self._completed([(self.box_item, 2, 600, "Box"), (self.item_b, 3, 10)])
		summary = self._summary([pl.name, boxes.name], GENERAL)
		rows = {r["pick_list"]: r for r in summary["eligible_rows"]}
		self.assertEqual(rows[pl.name]["total"], 400)
		self.assertTrue(any("faltantes" in w for w in rows[pl.name]["warnings"]))
		self.assertEqual(rows[boxes.name]["total"], 1230)
		orders = self._as(self.bulk_user, api.get_orders, json.dumps(self._filters(pick_list=boxes.name)), json.dumps(GENERAL))
		self.assertEqual(orders["rows"][0]["quantities"], "2 Box · 3 Nos")
		result = self._confirm([pl.name, boxes.name], GENERAL, summary=summary)
		self.assertEqual(result["invoiced"], 2)
		snap = json.loads(frappe.db.get_value("Pick List", boxes.name, "fg_invoice_snapshot"))
		self.assertEqual([(l["qty"], l["uom"], l["amount"]) for l in snap["lines"]], [(2, "Box", 1200), (3, "Nos", 30)])
		with fx.as_user(self.recorrido_user):
			available = {r["pick_list"] for r in recorridos.get_available_orders(txt=self.label, page_length=100)["pick_lists"]}
		self.assertIn(boxes.name, available)
		self.assertNotIn(pl.name, available)  # invoiced with shortages: not dispatched until complete

	# =====================================================================
	# Confirmation guards, idempotency, two users
	# =====================================================================

	def test_08_confirmation_requires_exact_reviewed_values(self):
		a, b = self._orders(2, self.customers[1])
		summary = self._summary([a, b], GENERAL)
		# values changed after the review (a different issuer for one order)
		options = {**GENERAL, "overrides": {a: {"issuer": "ecoluminar"}}}
		with self.assertRaisesRegex(frappe.ValidationError, "cambiaron desde que revisaste"):
			self._confirm([a, b], options, summary=summary)
		for missing in ("values_confirmed", "issuer_confirmed"):
			kwargs = dict(
				filters=json.dumps(self._filters()), options=json.dumps(GENERAL), select_all=0, pick_lists=json.dumps([a, b]),
				values_confirmed=1, issuer_confirmed=1, fingerprint=summary["fingerprint"], client_request_id=str(uuid.uuid4()),
			)
			kwargs[missing] = 0
			with self.assertRaises(service.FacturacionMasivaError):
				self._as(self.bulk_user, api.confirm, **kwargs)
		self.assertEqual(frappe.db.get_value("Pick List", a, "fg_invoicing_status"), "Pendiente")
		# double click: same request id -> same batch, invoiced once
		rid = str(uuid.uuid4())
		first = self._confirm([a, b], GENERAL, summary=summary, request_id=rid)
		second = self._confirm([a, b], GENERAL, summary=summary, request_id=rid)
		self.assertEqual((first["name"], second["already_submitted"]), (second["name"], True))
		self.assertEqual(frappe.db.count(service.ITEM, {"pick_list": ["in", [a, b]]}), 2)

	def test_09_two_users_never_invoice_the_same_order(self):
		a, b, c = self._orders(3, self.customers[2])
		frappe.flags.facturacion_masiva_defer_job = True
		self.addCleanup(frappe.flags.pop, "facturacion_masiva_defer_job", None)
		first = self._confirm([a, b], GENERAL)  # queued, not processed yet
		# the second user sees them as taken, and only c is invoiceable
		summary = self._summary([a, b, c], GENERAL, user=self.bulk_user_2)
		self.assertEqual(summary["summary"]["eligible"], 1)
		self.assertTrue(all("otra facturación masiva" in r["reason"] for r in summary["excluded_rows"]))
		# even forcing a stale selection, the unique active lock refuses a and b
		with patch.object(service, "active_locks", lambda names: {}):
			stale = self._summary([a, b, c], GENERAL, user=self.bulk_user_2)
			second = self._confirm([a, b, c], GENERAL, user=self.bulk_user_2, summary=stale)
		self.assertEqual(sorted(n["pick_list"] for n in second["not_inserted"]), sorted([a, b]))
		self.assertEqual(second["total_selected"], 1)
		frappe.flags.facturacion_masiva_defer_job = False
		for batch in (first, second):
			doc = frappe.get_doc(service.BATCH, batch["name"])
			service.run_batch(doc.name, doc.worker_token)
		for pl in (a, b, c):
			self.assertEqual(frappe.db.count(service.ITEM, {"pick_list": pl, "result": "Facturado"}), 1)
			self.assertEqual(frappe.db.get_value("Pick List", pl, "fg_invoicing_status"), "Facturado")
		# an order invoiced individually while queued is skipped, never duplicated
		d = self._orders(1, self.customers[2])[0]
		frappe.flags.facturacion_masiva_defer_job = True
		third = self._confirm([d], GENERAL)
		with fx.as_user(self.fact_user):
			for row in facturacion.get_invoicing_detail(d)["items"]:
				facturacion.set_invoicing_item_checked(d, row["row_name"], 1)
			facturacion.mark_as_invoiced(d, "integrandoMAS", payment_method="Contado", due_date=nowdate())
		number = frappe.db.get_value("Pick List", d, "fg_invoice_number")
		doc = frappe.get_doc(service.BATCH, third["name"])
		with fx.as_user(self.bulk_user):
			service.run_batch(doc.name, doc.worker_token)
		item = self._items(third["name"])[d]
		self.assertEqual((item.result, item.message), ("Omitido", service.reason_text("ya_facturado")))
		self.assertEqual(frappe.db.get_value("Pick List", d, "fg_invoice_number"), number)

	# =====================================================================
	# Worker: interruption/recovery, individual error and safe retry
	# =====================================================================

	def test_10_interrupted_worker_is_resumed_without_duplicates(self):
		orders = self._orders(4, self.customers[0])
		frappe.flags.facturacion_masiva_defer_job = True
		self.addCleanup(frappe.flags.pop, "facturacion_masiva_defer_job", None)
		result = self._confirm(orders, GENERAL)
		batch = frappe.get_doc(service.BATCH, result["name"])
		old_token = batch.worker_token
		# the worker dies after the first order (commit per order)
		with fx.as_user(self.bulk_user):
			frappe.db.set_value(service.BATCH, batch.name, "status", service.STATUS_RUNNING)
			frappe.db.commit()
			first = frappe.get_all(service.ITEM, filters={"facturacion_masiva": batch.name}, pluck="name", order_by="name asc")[0]
			service.process_item_isolated(batch.name, first)
		frappe.db.set_value(service.BATCH, batch.name, "heartbeat_on", add_days(frappe.utils.now_datetime(), -1))
		frappe.db.commit()
		status = self._as(self.bulk_user, api.get_status, batch.name)
		self.assertTrue(status["can_resume"])
		self.assertEqual((status["invoiced"], status["pending"]), (1, 3))
		frappe.flags.facturacion_masiva_defer_job = False
		resumed = self._as(self.bulk_user, api.resume, batch.name)
		self.assertEqual((resumed["status"], resumed["invoiced"]), (service.STATUS_DONE, 4))
		# the old worker, if it wakes up, does nothing
		with fx.as_user(self.bulk_user):
			service.run_batch(batch.name, old_token)
		for pl in orders:
			self.assertEqual(frappe.db.count(service.ITEM, {"pick_list": pl, "result": "Facturado"}), 1)
		self.assertEqual(len({frappe.db.get_value("Pick List", pl, "fg_invoice_number") for pl in orders}), 4)

	def test_11_individual_error_others_continue_and_safe_retry(self):
		orders = self._orders(3, self.customers[1])
		failing = orders[1]
		real = facturacion._mark_as_invoiced

		def flaky(pick_list_name, *args, **kwargs):
			if pick_list_name == failing:
				raise RuntimeError("Fallo simulado del servidor")
			return real(pick_list_name, *args, **kwargs)

		series = self._series()
		with patch.object(facturacion, "_mark_as_invoiced", flaky):
			result = self._confirm(orders, GENERAL)
		self.assertEqual((result["status"], result["invoiced"], result["failed"]), (service.STATUS_DONE_WITH_ERRORS, 2, 1))
		items = self._items(result["name"])
		self.assertIn("Fallo simulado", items[failing].message)
		self.assertEqual(frappe.db.get_value("Pick List", failing, "fg_invoicing_status"), "Pendiente")
		self.assertEqual(self._series()["integrandoMAS"], series["integrandoMAS"] + 2)  # nothing consumed by the failure
		self.assertTrue(result["can_retry"])
		retried = self._as(self.bulk_user, api.retry_failed, result["name"])
		self.assertEqual((retried["status"], retried["invoiced"], retried["failed"]), (service.STATUS_DONE, 3, 0))
		self.assertEqual(self._items(result["name"])[failing].attempts, 2)
		self.assertEqual(self._series()["integrandoMAS"], series["integrandoMAS"] + 3)
		with self.assertRaises(service.FacturacionMasivaError):
			self._as(self.bulk_user, api.retry_failed, result["name"])  # nothing left to retry

	def test_12_conditions_changed_after_confirmation_are_not_invoiced(self):
		a = self._orders(1, self.customers[2])[0]
		frappe.flags.facturacion_masiva_defer_job = True
		self.addCleanup(frappe.flags.pop, "facturacion_masiva_defer_job", None)
		result = self._confirm([a], GENERAL)
		with fx.as_user(self.fact_user):
			facturacion.set_invoice_issuer(a, "ecoluminar")
		doc = frappe.get_doc(service.BATCH, result["name"])
		with fx.as_user(self.bulk_user):
			service.run_batch(doc.name, doc.worker_token)
		item = self._items(result["name"])[a]
		self.assertEqual(item.result, "Omitido")
		self.assertIn("cambiaron después de la confirmación", item.message)
		self.assertEqual(frappe.db.get_value("Pick List", a, "fg_invoicing_status"), "Pendiente")

	# =====================================================================
	# PDF: independent of invoicing, regenerable
	# =====================================================================

	def test_13_pdf_consolidated_zip_and_regeneration_without_reinvoicing(self):
		orders = self._orders(3, self.customers[0])
		options = {**GENERAL, "overrides": {orders[1]: {"issuer": "ecoluminar"}, orders[2]: {"issuer": "3CORAZONESCAFES"}}}
		result = self._confirm(orders, options)
		self.assertEqual(result["invoiced"], 3)
		numbers = {pl: frappe.db.get_value("Pick List", pl, "fg_invoice_number") for pl in orders}
		formats = []

		def broken(pick_list, issuer):
			formats.append(service.invoice_print_format(issuer))
			if pick_list == orders[1]:
				raise frappe.ValidationError("wkhtmltopdf no disponible")
			return fake_pdf(pick_list)

		frappe.flags.facturacion_masiva_defer_pdf = False
		with fx.as_user(self.bulk_user), patch.object(service, "render_invoice_pdf", broken):
			status = api.regenerate_pdf(result["name"])
		self.assertEqual(status["pdf_status"], service.PDF_DONE_WITH_ERRORS)
		self.assertIn("Fabrigray Factura Comercial", formats)
		self.assertIn("3CORAZONESCAFES Factura Comercial", formats)
		items = self._items(result["name"])
		self.assertEqual(items[orders[1]].pdf_status, service.PDF_ERROR)
		self.assertIn("wkhtmltopdf", items[orders[1]].pdf_error)
		# invoices are untouched by the failure
		self.assertEqual({pl: frappe.db.get_value("Pick List", pl, "fg_invoice_number") for pl in orders}, numbers)
		with fx.as_user(self.bulk_user), patch.object(service, "render_invoice_pdf", lambda pl, issuer: fake_pdf(pl)):
			status = api.regenerate_pdf(result["name"])
			self.assertEqual(status["pdf_status"], service.PDF_DONE)
			api.download_pdf(result["name"])
			pdf = frappe.local.response.filecontent
			api.download_zip(result["name"])
			archive = zipfile.ZipFile(io.BytesIO(frappe.local.response.filecontent))
		from pypdf import PdfReader

		self.assertEqual(len(PdfReader(io.BytesIO(pdf)).pages), 3)  # one page per invoice
		self.assertEqual(len(archive.namelist()), 3)
		self.assertTrue(all(n.startswith("Factura-") and n.endswith(".pdf") for n in archive.namelist()))
		self.assertEqual({pl: frappe.db.get_value("Pick List", pl, "fg_invoice_number") for pl in orders}, numbers)
		self.assertEqual(frappe.db.count(service.ITEM, {"pick_list": ["in", orders]}), 3)
		# another user without the role cannot download
		with self.assertRaises(frappe.PermissionError):
			self._as(self.fact_user, api.download_pdf, result["name"])

	def test_14_real_print_pipeline_validates_each_invoice(self):
		"""Without mocks: the issuer's format renders the invoice HTML through
		the same before_print guard (PDF engine aside)."""
		a = self._orders(1, self.customers[0])[0]
		self._confirm([a], {**GENERAL, "issuer": "3CORAZONESCAFES"})
		with fx.as_user(self.bulk_user):
			html = frappe.get_print("Pick List", a, print_format=service.invoice_print_format("3CORAZONESCAFES"), no_letterhead=1)
		number = facturacion.format_invoice_number("3CORAZONESCAFES", frappe.db.get_value("Pick List", a, "fg_invoice_number"))
		self.assertIn(number, html)

	def test_15_guardrails(self):
		import ast
		import inspect

		source = inspect.getsource(service) + inspect.getsource(api)
		tree = ast.parse(source)
		for node in ast.walk(tree):
			if isinstance(node, ast.keyword) and node.arg == "ignore_permissions":
				self.fail("ignore_permissions in bulk invoicing code")
			if isinstance(node, ast.Constant) and node.value in ("Sales Invoice", "Payment Entry", "GL Entry", "Journal Entry"):
				self.fail(f"bulk invoicing references {node.value}")
		self.assertNotIn("frappe.db.sql(\"UPDATE", source.replace("'", '"'))
		# the automatic gate cannot be opened from outside the service
		a = self._orders(1, self.customers[0])[0]
		with self.assertRaises(frappe.PermissionError):
			self._as(self.bulk_user, facturacion._mark_as_invoiced, a, "integrandoMAS", "Contado", nowdate(), automatic={"token": object(), "batch": "X", "validate": lambda pl: None})
		self.assertEqual(frappe.db.get_value("Pick List", a, "fg_invoicing_status"), "Pendiente")
		# batch records can't be written or deleted by hand
		self._confirm([a], GENERAL)
		name = frappe.get_all(service.BATCH, filters={"requested_by": self.bulk_user}, pluck="name", limit=1)[0]
		with fx.as_user("Administrator"):
			doc = frappe.get_doc(service.BATCH, name)
			doc.invoiced_count = 999
			with self.assertRaises(frappe.PermissionError):
				doc.save()
			with self.assertRaises(frappe.ValidationError):
				frappe.delete_doc(service.BATCH, name)


# ---------------------------------------------------------------------------
# Pedidos enviados a Producción (real flow of test_produccion_fabricacion)
# ---------------------------------------------------------------------------

from fabergray_erp.tests.test_compras_faltantes_fase1 import ComprasTestBase  # noqa: E402
from fabergray_erp.tests import test_produccion_fabricacion as _produccion_tests  # noqa: E402


class TestFacturacionMasivaProduccion(ComprasTestBase):
	_order_with_pick_list = _produccion_tests.TestProduccionFabricacion._order_with_pick_list
	_policy = _produccion_tests.TestProduccionFabricacion._policy

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.bulk = cls.world.user(f"fgcf-{cls.sfx.lower()}-fm@example.com", ["Facturación", service.ROLE])
		cls.produccion = cls.world.user(f"fgcf-{cls.sfx.lower()}-prod@example.com", ["Producción"])

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for name in frappe.get_all(service.BATCH, filters={"requested_by": cls.bulk}, pluck="name"):
			frappe.db.delete(service.ITEM, {"facturacion_masiva": name})
			frappe.db.delete(service.BATCH, {"name": name})
		frappe.db.commit()
		super().tearDownClass()

	def _as(self, user, fn, *args, **kwargs):
		frappe.set_user(user)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	def test_production_pending_line_bills_zero_and_request_stays_active(self):
		from fabergray_erp.api import compras_faltantes as compras_api
		from fabergray_erp.api import produccion as prod_api
		from fabergray_erp.fulfillment import bodega_settings

		initial = bodega_settings.force_complete_enabled()
		self.addCleanup(self._policy, initial)
		liquid = self._item("GALON JABON LIQUIDO")
		other = self._item("TRAPERO MICROFIBRA")
		_so, pl, reports = self._order_with_pick_list([(liquid, 4), (other, 2)], picked={other: 2})
		self._as(self.jefe, compras_api.enviar_a_produccion, [self._gestion(reports[liquid]).name])
		self._policy(True)
		self._as(self.bodega, bodega.finish_picking, pl)
		sle = frappe.db.count("Stock Ledger Entry", {"item_code": liquid, "is_cancelled": 0})

		filters = json.dumps({"pick_list": pl})
		options = json.dumps(GENERAL)
		page = self._as(self.bulk, api.get_orders, filters, options)
		row = page["rows"][0]
		self.assertTrue(row["eligible"], row)
		self.assertTrue(row["production_pending"])
		self.assertEqual(row["state"], service.STATE_PARTIAL)
		self.assertEqual(row["total"], 200)  # only the 2 picked; the liquid is never raised
		self.assertTrue(any("Producción" in w for w in row["warnings"]))
		summary = self._as(self.bulk, api.get_summary, filters=filters, options=options, select_all=1)
		result = self._as(
			self.bulk, api.confirm, filters=filters, options=options, select_all=1, values_confirmed=1, issuer_confirmed=1,
			fingerprint=summary["fingerprint"], client_request_id=str(uuid.uuid4()),
		)
		self.assertEqual(result["invoiced"], 1)
		snap = json.loads(frappe.db.get_value("Pick List", pl, "fg_invoice_snapshot"))
		self.assertEqual([(l["item_code"], l["qty"]) for l in snap["lines"]], [(other, 2)])
		doc = frappe.get_doc("Pick List", pl)
		self.assertEqual({r.item_code: flt(r.picked_qty) for r in doc.locations}[liquid], 0)
		self.assertEqual(frappe.db.count("Stock Ledger Entry", {"item_code": liquid, "is_cancelled": 0}), sle)
		# still pending in Producción, report still open
		self.assertEqual(frappe.db.get_value("Reporte de Faltante", reports[liquid], "status"), "Abierto")
		request = next(r for g in self._as(self.produccion, prod_api.get_warehouse_requests)["groups"] if g["item_code"] == liquid for r in g["rows"])
		self.assertIn("facturado", request["administrativo"].lower())
		self.assertEqual(request["fisico"], "Pendiente de fabricar")

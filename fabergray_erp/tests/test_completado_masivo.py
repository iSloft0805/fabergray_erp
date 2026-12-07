# -*- coding: utf-8 -*-
"""Bodega -- "COMPLETAR PEDIDOS EN ALISTAMIENTO" (api.completado_masivo,
fabergray_erp.completado_masivo_service).

Real chain everywhere: Sales Order -> full-demand Pick List -> Bodega
start/picking/shortage reports -> bulk completion through the real
COMPLETAR PEDIDO body (api.bodega._complete_pick_list()), real stock
(Stock Reconciliation) in this suite's own throwaway warehouses.

Isolation from the dev site's real orders, twice over: every preview and
confirmation is filtered by this class's unique customer, AND
candidate_names() is narrowed to the Pick Lists this run created -- no
real order can ever enter a batch."""

import threading
import uuid
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from fabergray_erp import completado_masivo_service as service
from fabergray_erp.api import bodega, completado_masivo as api, jefe_bodega
from fabergray_erp.fulfillment import bodega_settings, pick_list_guard, stock_issue_service
from fabergray_erp.tests import fixtures as fx
from fabergray_erp.tests.test_inventario_out_stock_issue import RATE, _StockIssueMixin, _actual, _stock_issues

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []

NO_BILLING = ("Sales Invoice", "Payment Entry", "Cartera Obligacion", "Cartera Pago", "Delivery Note")


class CompletadoMasivoMixin(_StockIssueMixin):
	@classmethod
	def _setup_cm_world(cls, prefix):
		cls._setup_world(prefix)
		cls.jefe = cls.world.user(f"{prefix.lower()}-jefe-{cls.tag.lower()}@example.com", ["Jefe de Bodega"])
		cls.sysman = cls.world.user(f"{prefix.lower()}-sm-{cls.tag.lower()}@example.com", ["System Manager"])
		cls.customer_label = frappe.db.get_value("Customer", cls.customer_name, "customer_name")
		cls.mine = set()
		cls._initial_policy = bodega_settings.force_complete_enabled()
		cls.addClassCleanup(cls._cleanup_cm)
		frappe.db.commit()

	@classmethod
	def _cleanup_cm(cls):
		with fx.as_user(cls.jefe):
			bodega_settings.set_force_complete(cls._initial_policy)
		users = [cls.jefe, cls.sysman]
		frappe.db.delete("Version", {"ref_doctype": bodega_settings.DOCTYPE, "owner": ["in", users]})
		frappe.db.delete("Comment", {"reference_doctype": bodega_settings.DOCTYPE, "owner": ["in", users]})
		batches = frappe.get_all(service.BATCH, filters={"requested_by": ["in", users]}, pluck="name")
		if batches:
			frappe.db.delete(service.ITEM, {"completado_masivo": ["in", batches]})
			frappe.db.delete(service.BATCH, {"name": ["in", batches]})
		frappe.db.commit()

	def setUp(self):
		super().setUp()
		original = service.candidate_names
		mine = type(self).mine

		def scoped(*args, **kwargs):
			return [n for n in original(*args, **kwargs) if n in mine]

		self._scope = patch.object(service, "candidate_names", scoped)
		self._scope.start()
		self.addCleanup(self._scope.stop)
		self._set_policy(False)
		self.addCleanup(self._release_test_batches)

	def _release_test_batches(self):
		"""A failed test must never leave this run's batch holding the company
		lock (test-only: only batches of this class's own users)."""
		frappe.db.rollback()
		frappe.db.sql(
			"""UPDATE `tabCompletado Masivo Bodega` SET active_company_lock = NULL, status = 'Cerrado'
			WHERE active_company_lock IS NOT NULL AND requested_by IN %s""",
			((self.jefe, self.sysman),),
		)
		frappe.db.commit()

	def _set_policy(self, enabled):
		with fx.as_user(self.jefe):
			bodega_settings.set_force_complete(enabled)
		frappe.db.commit()

	# -- data --------------------------------------------------------------------
	def _mine(self, pl):
		type(self).mine.add(pl)
		return pl

	def _started(self, *lines, picked=None):
		"""Order + Pick List started by Bodega; `picked` {item: qty} records
		picked quantities (a short one with its shortage report)."""
		_so, pl = self._order(*lines)
		self._mine(pl)
		if picked is None:
			with fx.as_user(self.bodega_user):
				bodega.start_picking(pl)
		else:
			self._pick(pl, picked)
		frappe.db.commit()
		return pl

	def _resolve_reports(self, pl):
		for name in frappe.get_all(
			"Reporte de Faltante", filters={"pick_list": pl, "status": ["in", ["Abierto", "En Proceso"]]}, pluck="name"
		):
			doc = frappe.get_doc("Reporte de Faltante", name)
			doc.status = "Resuelto"
			doc.save()
		frappe.db.commit()

	# -- api ---------------------------------------------------------------------
	def _preview(self, user=None, **kw):
		kw.setdefault("search", self.customer_label)
		kw.setdefault("refresh", 1)
		kw.setdefault("view", "all")
		kw.setdefault("page_length", 200)
		with fx.as_user(user or self.jefe):
			return api.get_preview(**kw)

	def _row(self, preview, pl):
		rows = [r for r in preview["rows"] if r["pick_list"] == pl]
		self.assertEqual(len(rows), 1, preview["rows"])
		return rows[0]

	def _confirm(self, user=None, **kw):
		kw.setdefault("search", self.customer_label)
		kw.setdefault("physical_confirmed", 1)
		kw.setdefault("client_request_id", str(uuid.uuid4()))
		if "pick_lists" not in kw:
			kw.setdefault("select_all", 1)
		frappe.db.commit()
		with fx.as_user(user or self.jefe):
			return api.confirm(**kw)

	def _status(self, name, user=None, **kw):
		with fx.as_user(user or self.jefe):
			return api.get_status(name, **kw)

	def _result_item(self, batch, pl):
		return frappe.get_doc(service.ITEM, {"completado_masivo": batch, "pick_list": pl})

	def _comments(self, pl):
		return frappe.get_all(
			"Comment",
			filters={"reference_doctype": "Pick List", "reference_name": pl, "comment_type": "Comment"},
			pluck="content",
			order_by="creation asc",
		)

	def _picked(self, pl):
		return [flt(r.picked_qty) for r in frappe.get_doc("Pick List", pl).locations]

	def _billing_counts(self):
		return {dt: frappe.db.count(dt) for dt in NO_BILLING if frappe.db.table_exists(dt)}


class TestCompletadoMasivo(CompletadoMasivoMixin, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._setup_cm_world("FGCM")

	# =====================================================================
	# Preview
	# =====================================================================

	def test_01_preview_is_read_only_and_explains_every_order(self):
		ok_item = self._item(self.wh_liq, stock=50)
		eligible = self._started((ok_item, self.wh_liq, 4))
		partial = self._started((ok_item, self.wh_liq, 5), picked={ok_item: 5})  # all recorded already
		short_item = self._item(self.wh_liq)
		with_shortage = self._started((short_item, self.wh_liq, 3), picked={short_item: 1})
		no_stock = self._started((short_item, self.wh_liq, 2))
		_so, not_started = self._order((ok_item, self.wh_liq, 1))
		self._mine(not_started)
		frappe.db.commit()
		before = (frappe.db.count("Stock Entry"), frappe.db.count(service.BATCH))

		preview = self._preview()

		self.assertEqual((frappe.db.count("Stock Entry"), frappe.db.count(service.BATCH)), before)
		names = {r["pick_list"] for r in preview["rows"]}
		self.assertNotIn(not_started, names)  # pendiente de iniciar: not part of the universe
		row = self._row(preview, eligible)
		self.assertTrue(row["eligible"])
		self.assertEqual(
			[(l["item_code"], l["requested_qty"], l["picked_qty"], l["fill_qty"]) for l in row["fill"]],
			[(ok_item, 4, 0, 4)],
		)
		self.assertFalse(row["without_stock"])
		full = self._row(preview, partial)
		self.assertTrue(full["eligible"])
		self.assertEqual(full["fill"], [])  # nothing to record administratively
		blocked = self._row(preview, with_shortage)
		self.assertEqual((blocked["eligible"], blocked["reason_code"]), (False, "faltante_pendiente"))
		self.assertIn("Tiene faltantes pendientes", blocked["reason"])
		stockless = self._row(preview, no_stock)
		self.assertEqual((stockless["eligible"], stockless["reason_code"]), (False, "inventario_insuficiente"))
		summary = preview["summary"]
		self.assertEqual(summary["with_pending_shortages"], 1)
		self.assertGreaterEqual(summary["eligible"], 2)
		self.assertEqual(preview["confirmation_text"], service.CONFIRMATION_TEXT)

	def test_02_policy_on_makes_stockless_orders_eligible_and_flags_them(self):
		item = self._item(self.wh_liq)
		frappe.db.set_value("Item", item, "valuation_rate", RATE)
		pl = self._started((item, self.wh_liq, 2))
		self.assertFalse(self._row(self._preview(), pl)["eligible"])
		self._set_policy(True)
		row = self._row(self._preview(), pl)
		self.assertTrue(row["eligible"])
		self.assertTrue(row["without_stock"])
		self.assertEqual(row["stock_shortages"][0]["shortage_qty"], 2)

	# =====================================================================
	# Completion
	# =====================================================================

	def test_03_end_to_end_fills_issues_once_and_writes_the_note(self):
		item = self._item(self.wh_liq, stock=10)
		pl = self._started((item, self.wh_liq, 4))
		billing = self._billing_counts()

		result = self._confirm(pick_lists=[pl])

		self.assertEqual((result["status"], result["completed"], result["skipped"], result["failed"]), (service.STATUS_DONE, 1, 0, 0))
		doc = frappe.get_doc("Pick List", pl)
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(self._picked(pl), [4])
		self.assertEqual([r.stock_qty for r in doc.locations], [4])  # requested untouched
		issues = _stock_issues(pl)
		self.assertEqual(len(issues), 1)
		self.assertEqual(_actual(item, self.wh_liq), 6)
		item_row = self._result_item(result["name"], pl)
		self.assertEqual((item_row.result, item_row.stock_entry, item_row.completed_without_stock), (service.RESULT_COMPLETED, issues[0].name, 0))
		note = self._comments(pl)[-1]
		self.assertIn(result["name"], note)
		self.assertIn(self.jefe, note)
		self.assertIn(service.CONFIRMATION_TEXT, note)
		self.assertIn("Cantidades alistadas registradas administrativamente", note)
		self.assertIn("alistado 0 → 4", note)
		for wrong in ("recoger", "recogerá", "debe alistar", "pendiente de recoger"):
			self.assertNotIn(wrong, note.lower())
		self.assertEqual(self._billing_counts(), billing)  # no invoice, no payment, no Cartera
		batch = frappe.get_doc(service.BATCH, result["name"])
		self.assertEqual((batch.requested_by, batch.physical_confirmed, batch.confirmation_text), (self.jefe, 1, service.CONFIRMATION_TEXT))
		self.assertIsNone(batch.active_company_lock)

	def test_04_resolved_shortage_is_completed_pending_one_is_not(self):
		item = self._item(self.wh_liq)
		resolved = self._started((item, self.wh_liq, 5), picked={item: 2})
		pending = self._started((item, self.wh_liq, 3), picked={item: 1})
		self.world.stock_up_real(item, self.wh_liq, 20, rate=RATE)
		self._resolve_reports(resolved)
		preview = self._preview()
		self.assertTrue(self._row(preview, resolved)["eligible"])
		self.assertEqual(self._row(preview, resolved)["fill"][0]["fill_qty"], 3)
		self.assertEqual(self._row(preview, pending)["reason_code"], "faltante_pendiente")

		result = self._confirm(pick_lists=[resolved, pending])

		self.assertEqual(result["completed"], 1)
		self.assertEqual([n["pick_list"] for n in result["not_eligible"]], [pending])
		self.assertEqual(self._picked(resolved), [5])
		self.assertEqual(frappe.db.get_value("Pick List", pending, "docstatus"), 0)
		self.assertEqual(self._picked(pending), [1])  # untouched
		# The resolved report itself is never modified.
		self.assertEqual(
			set(frappe.get_all("Reporte de Faltante", filters={"pick_list": resolved}, pluck="status")), {"Resuelto"}
		)

	def test_05_shortage_reported_after_the_preview_is_skipped_untouched(self):
		item = self._item(self.wh_liq, stock=10)
		pl = self._started((item, self.wh_liq, 3))
		frappe.flags.completado_masivo_defer_job = True
		try:
			result = self._confirm(pick_lists=[pl])
		finally:
			frappe.flags.completado_masivo_defer_job = False
		# Bodega reports a shortage before the worker reaches the order.
		with fx.as_user(self.bodega_user):
			row = bodega.get_pick_list(pl)["rows"][0]
			report = bodega.report_shortage(pl, row["row_name"], 0, "Stock insuficiente")
		self.world.track_existing("Reporte de Faltante", report["name"])
		frappe.db.commit()
		batch = frappe.get_doc(service.BATCH, result["name"])
		with fx.as_user(self.jefe):
			service.run_batch(batch.name, batch.worker_token)
		item_row = self._result_item(batch.name, pl)
		self.assertEqual(item_row.result, service.RESULT_SKIPPED)
		self.assertIn("faltantes pendientes", item_row.message)
		self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 0)
		self.assertEqual(self._picked(pl), [0])
		self.assertEqual(_stock_issues(pl), [])

	def test_05b_policy_on_never_completes_a_pending_shortage(self):
		"""«Completar sin inventario» ACTIVADA: a pending shortage still blocks
		the order -- in the preview, at confirmation, and at the worker when
		the shortage is reported after the preview. Stock is ample: having
		inventory never counts as the shortage being resolved."""
		self._set_policy(True)
		item = self._item(self.wh_liq, stock=50)
		frappe.db.set_value("Item", item, "valuation_rate", RATE)
		pending = self._started((item, self.wh_liq, 3), picked={item: 1})
		self.assertEqual(self._row(self._preview(), pending)["reason_code"], "faltante_pendiente")
		with self.assertRaises(service.CompletadoMasivoError):  # nothing eligible: no batch at all
			self._confirm(pick_lists=[pending])
		frappe.db.rollback()
		late = self._started((item, self.wh_liq, 1))
		result = self._confirm(pick_lists=[pending, late])  # mixed: the pending one is reported, never run
		self.assertEqual(result["completed"], 1)
		self.assertEqual([n["pick_list"] for n in result["not_eligible"]], [pending])
		self.assertEqual(frappe.db.count(service.ITEM, {"completado_masivo": result["name"], "pick_list": pending}), 0)
		self.assertEqual(_actual(item, self.wh_liq), 49)

		late =self._started((item, self.wh_liq, 2))
		frappe.flags.completado_masivo_defer_job = True
		try:
			batch_name = self._confirm(pick_lists=[late])["name"]
		finally:
			frappe.flags.completado_masivo_defer_job = False
		with fx.as_user(self.bodega_user):
			row = bodega.get_pick_list(late)["rows"][0]
			report = bodega.report_shortage(late, row["row_name"], 0, "Stock insuficiente")
		self.world.track_existing("Reporte de Faltante", report["name"])
		frappe.db.commit()
		batch = frappe.get_doc(service.BATCH, batch_name)
		self.assertTrue(batch.force_policy_enabled)
		with fx.as_user(self.jefe):
			service.run_batch(batch.name, batch.worker_token)
		self.assertEqual(self._result_item(batch_name, late).result, service.RESULT_SKIPPED)
		for pl, picked in ((pending, [1]), (late, [0])):
			self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 0)
			self.assertEqual(self._picked(pl), picked)
			self.assertEqual(_stock_issues(pl), [])
		self.assertEqual(_actual(item, self.wh_liq), 49)  # only the eligible order's unit left

	def test_06_split_quantities_are_one_line_and_conserved(self):
		"""HOTFIX cantidades divididas: one Sales Order line of 4 on two rows
		(3 + 1 top-up). Shown as one commercial line, both rows filled, the
		requested quantities and the rows never change, ONE Material Issue."""
		item = self._item(self.wh_liq, stock=10)
		pl = self._started((item, self.wh_liq, 4))
		doc = frappe.get_doc("Pick List", pl)
		row = doc.locations[0]
		with _authorize(doc):
			row.stock_qty, row.qty = 3, 3
			doc.append("locations", {**{k: row.get(k) for k in ("item_code", "item_name", "warehouse", "uom", "stock_uom", "conversion_factor", "sales_order", "sales_order_item")}, "qty": 1, "stock_qty": 1, "picked_qty": 0})
			doc.save()
		frappe.db.commit()
		self.assertEqual([r.stock_qty for r in frappe.get_doc("Pick List", pl).locations], [3, 1])
		preview_row = self._row(self._preview(), pl)
		self.assertTrue(preview_row["eligible"], preview_row)
		self.assertEqual(preview_row["item_count"], 1)
		self.assertEqual([(l["requested_qty"], l["fill_qty"]) for l in preview_row["fill"]], [(4, 4)])

		result = self._confirm(pick_lists=[pl])

		self.assertEqual(result["completed"], 1, result)
		after = frappe.get_doc("Pick List", pl)
		self.assertEqual([(r.stock_qty, r.picked_qty) for r in after.locations], [(3, 3), (1, 1)])
		issues = _stock_issues(pl)
		self.assertEqual(len(issues), 1)
		self.assertEqual(sum(flt(d.qty) for d in frappe.get_doc("Stock Entry", issues[0].name).items), 4)
		self.assertEqual(_actual(item, self.wh_liq), 6)

	def test_07_pre_hotfix_inconsistent_order_is_excluded_and_refused(self):
		item = self._item(self.wh_liq, stock=10)
		pl = self._started((item, self.wh_liq, 4))
		# Pre-hotfix damage, reproduced directly in the database: the line's
		# requested quantity silently dropped from 4 to 3 on the Pick List.
		row = frappe.get_doc("Pick List", pl).locations[0]
		frappe.db.set_value("Pick List Item", row.name, {"stock_qty": 3, "qty": 3}, update_modified=False)
		frappe.db.commit()
		row_preview = self._row(self._preview(), pl)
		self.assertEqual(row_preview["reason_code"], "inconsistencia")
		with self.assertRaises(service.CompletadoMasivoError):
			self._confirm(pick_lists=[pl])
		# Even if it reached the worker, the locked re-read refuses it.
		with fx.as_user(self.jefe):
			batch, _created = service.create_batch(fx.COMPANY, (None, None, None), [row_preview], str(uuid.uuid4()))
		item_row = self._result_item(batch.name, pl)
		self.assertEqual(item_row.result, service.RESULT_SKIPPED)
		self.assertIn("Inconsistencia", item_row.message)
		self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 0)
		self.assertEqual(_stock_issues(pl), [])

	def test_08_closed_order_and_invoiced_with_shortage_are_excluded(self):
		item = self._item(self.wh_liq, stock=10)
		closed = self._started((item, self.wh_liq, 1))
		so = frappe.db.get_value("Pick List Item", {"parent": closed}, "sales_order")
		so_status = frappe.db.get_value("Sales Order", so, "status")
		frappe.db.set_value("Sales Order", so, "status", "Closed", update_modified=False)
		authorized = self._started((item, self.wh_liq, 1))
		frappe.db.set_value("Pick List", authorized, "fg_shortage_invoice_authorized", 1, update_modified=False)
		frappe.db.commit()
		try:
			preview = self._preview()
			self.assertEqual(self._row(preview, closed)["reason_code"], "pedido_no_abierto")
			self.assertEqual(self._row(preview, authorized)["reason_code"], "facturado")
		finally:
			frappe.db.set_value("Sales Order", so, "status", so_status, update_modified=False)
			frappe.db.set_value("Pick List", authorized, "fg_shortage_invoice_authorized", 0, update_modified=False)
			frappe.db.commit()

	def test_09_policy_on_completes_without_stock_and_flags_it_everywhere(self):
		item = self._item(self.wh_liq)
		frappe.db.set_value("Item", item, "valuation_rate", RATE)
		pl = self._started((item, self.wh_liq, 2))
		self._set_policy(True)

		result = self._confirm(pick_lists=[pl])

		self.assertEqual((result["completed"], result["completed_without_stock"]), (1, 1))
		item_row = self._result_item(result["name"], pl)
		self.assertEqual(item_row.completed_without_stock, 1)
		self.assertTrue(frappe.db.get_value(service.BATCH, result["name"], "force_policy_enabled"))
		self.assertEqual(frappe.db.get_value(service.BATCH, result["name"], "completed_without_stock_count"), 1)
		comments = self._comments(pl)
		self.assertIn(bodega.FORCED_COMPLETION_NOTE, comments)
		self.assertTrue(any("sin inventario suficiente" in c for c in comments))
		self.assertEqual(len(_stock_issues(pl)), 1)
		with fx.as_user(self.jefe):
			history = api.get_history()
		row = next(r for r in history["rows"] if r.name == result["name"])
		self.assertEqual(row.completed_without_stock_count, 1)

	def test_10_policy_off_blocks_the_stockless_order_at_the_worker_too(self):
		item = self._item(self.wh_liq, stock=2)
		pl = self._started((item, self.wh_liq, 2))
		frappe.flags.completado_masivo_defer_job = True
		try:
			result = self._confirm(pick_lists=[pl])
		finally:
			frappe.flags.completado_masivo_defer_job = False
		# The stock leaves before the worker runs (another order took it).
		self.world.stock_up_real(item, self.wh_liq, 0, rate=RATE)
		frappe.db.commit()
		batch = frappe.get_doc(service.BATCH, result["name"])
		with fx.as_user(self.jefe):
			service.run_batch(batch.name, batch.worker_token)
		item_row = self._result_item(batch.name, pl)
		self.assertEqual(item_row.result, service.RESULT_SKIPPED)
		self.assertIn("Inventario insuficiente", item_row.message)
		self.assertEqual(self._picked(pl), [0])  # the fill was rolled back
		self.assertEqual(self._comments(pl), [])

	# =====================================================================
	# Integrity: failures, idempotency, concurrency
	# =====================================================================

	def test_11_a_failing_order_reverts_entirely_and_never_blocks_the_rest(self):
		item = self._item(self.wh_liq, stock=20)
		first = self._started((item, self.wh_liq, 1))
		failing = self._started((item, self.wh_liq, 2))
		third = self._started((item, self.wh_liq, 3))
		original = stock_issue_service.create_stock_issue

		def boom(pl_doc, *args, **kwargs):
			if pl_doc.name == failing:
				raise RuntimeError("falla simulada de inventario")
			return original(pl_doc, *args, **kwargs)

		with patch("fabergray_erp.api.bodega.create_stock_issue", side_effect=boom):
			result = self._confirm(pick_lists=[first, failing, third])

		self.assertEqual((result["status"], result["completed"], result["failed"]), (service.STATUS_DONE_WITH_ERRORS, 2, 1))
		self.assertEqual(frappe.db.get_value("Pick List", failing, "docstatus"), 0)
		self.assertEqual(self._picked(failing), [0])  # fill reverted
		self.assertEqual(self._comments(failing), [])  # no note
		self.assertEqual(_stock_issues(failing), [])
		self.assertIn("falla simulada", self._result_item(result["name"], failing).message)
		self.assertEqual(_actual(item, self.wh_liq), 16)  # 20 - 1 - 3

		# Retry: a new batch completes it, once.
		retry = self._confirm(pick_lists=[failing])
		self.assertEqual(retry["completed"], 1)
		self.assertEqual(len(_stock_issues(failing)), 1)
		self.assertEqual(_actual(item, self.wh_liq), 14)

	def test_12_same_request_twice_is_one_batch(self):
		item = self._item(self.wh_liq, stock=10)
		pl = self._started((item, self.wh_liq, 1))
		request_id = str(uuid.uuid4())
		first = self._confirm(pick_lists=[pl], client_request_id=request_id)
		second = self._confirm(pick_lists=[pl], client_request_id=request_id)
		self.assertEqual(first["name"], second["name"])
		self.assertTrue(second["already_submitted"])
		self.assertEqual(frappe.db.count(service.BATCH, {"client_request_id": request_id}), 1)
		self.assertEqual(len(_stock_issues(pl)), 1)

	def test_13_only_one_active_batch_per_company(self):
		item = self._item(self.wh_liq, stock=10)
		a = self._started((item, self.wh_liq, 1))
		b = self._started((item, self.wh_liq, 1))
		frappe.flags.completado_masivo_defer_job = True
		try:
			first = self._confirm(pick_lists=[a])
			with self.assertRaises(service.ActiveBatchError):
				self._confirm(pick_lists=[b])
		finally:
			frappe.flags.completado_masivo_defer_job = False
		batch = frappe.get_doc(service.BATCH, first["name"])
		with fx.as_user(self.jefe):
			service.run_batch(batch.name, batch.worker_token)
		self.assertIsNone(frappe.db.get_value(service.BATCH, first["name"], "active_company_lock"))
		self.assertEqual(self._confirm(pick_lists=[b])["completed"], 1)

	def test_14_order_completed_individually_meanwhile_is_skipped_never_issued_twice(self):
		item = self._item(self.wh_liq, stock=10)
		pl = self._started((item, self.wh_liq, 2), picked={item: 2})
		frappe.flags.completado_masivo_defer_job = True
		try:
			result = self._confirm(pick_lists=[pl])
		finally:
			frappe.flags.completado_masivo_defer_job = False
		self._complete(pl)  # Bodega's individual COMPLETAR PEDIDO first
		frappe.db.commit()
		batch = frappe.get_doc(service.BATCH, result["name"])
		with fx.as_user(self.jefe):
			service.run_batch(batch.name, batch.worker_token)
		item_row = self._result_item(batch.name, pl)
		self.assertEqual(item_row.result, service.RESULT_SKIPPED)
		self.assertIn("ya fue completado", item_row.message)
		self.assertEqual(len(_stock_issues(pl)), 1)
		self.assertEqual(_actual(item, self.wh_liq), 8)

	def test_15_concurrent_individual_and_bulk_issue_once(self):
		item = self._item(self.wh_liq, stock=10)
		pl = self._started((item, self.wh_liq, 3), picked={item: 3})
		frappe.flags.completado_masivo_defer_job = True
		try:
			result = self._confirm(pick_lists=[pl])
		finally:
			frappe.flags.completado_masivo_defer_job = False
		batch = frappe.get_doc(service.BATCH, result["name"])
		frappe.db.commit()
		site = frappe.local.site
		outcomes = [None, None]
		barrier = threading.Barrier(2)

		def individual():
			frappe.init(site=site)
			frappe.connect()
			frappe.set_user(self.bodega_user)
			try:
				barrier.wait(timeout=30)
				outcomes[0] = bodega.finish_picking(pl)
				frappe.db.commit()
			except Exception as e:
				outcomes[0] = type(e).__name__
				frappe.db.rollback()
			finally:
				frappe.destroy()

		def bulk():
			frappe.init(site=site)
			frappe.connect()
			frappe.set_user(self.jefe)
			try:
				barrier.wait(timeout=30)
				service.run_batch(batch.name, batch.worker_token)
				outcomes[1] = "ok"
			except Exception as e:
				outcomes[1] = type(e).__name__
			finally:
				frappe.destroy()

		threads = [threading.Thread(target=individual), threading.Thread(target=bulk)]
		for t in threads:
			t.start()
		for t in threads:
			t.join(timeout=180)
		frappe.db.rollback()
		self.assertEqual(outcomes[1], "ok", outcomes)
		self.assertEqual(len(_stock_issues(pl)), 1, outcomes)
		self.assertEqual(_actual(item, self.wh_liq), 7)
		self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 1)
		item_row = self._result_item(batch.name, pl)
		self.assertIn(item_row.result, (service.RESULT_COMPLETED, service.RESULT_SKIPPED))

	def test_16_two_concurrent_confirmations_create_one_batch(self):
		item = self._item(self.wh_liq, stock=10)
		pl = self._started((item, self.wh_liq, 1))
		frappe.db.commit()
		site = frappe.local.site
		outcomes = [None, None]
		barrier = threading.Barrier(2)
		mine = set(type(self).mine)

		def attempt(index):
			frappe.init(site=site)
			frappe.connect()
			frappe.set_user(self.jefe)
			frappe.flags.completado_masivo_defer_job = True
			original = service.candidate_names
			try:
				with patch.object(service, "candidate_names", lambda *a, **k: [n for n in original(*a, **k) if n in mine]):
					barrier.wait(timeout=30)
					outcomes[index] = api.confirm(
						search=self.customer_label,
						physical_confirmed=1,
						pick_lists=[pl],
						client_request_id=str(uuid.uuid4()),
					)["name"]
					frappe.db.commit()
			except Exception as e:
				outcomes[index] = type(e).__name__
				frappe.db.rollback()
			finally:
				frappe.destroy()

		threads = [threading.Thread(target=attempt, args=(i,)) for i in range(2)]
		for t in threads:
			t.start()
		for t in threads:
			t.join(timeout=120)
		frappe.db.rollback()
		created = [o for o in outcomes if o and o.startswith("CMB-")]
		self.assertEqual(len(created), 1, outcomes)
		self.assertIn("ActiveBatchError", outcomes)
		batch = frappe.get_doc(service.BATCH, created[0])
		with fx.as_user(self.jefe):
			service.run_batch(batch.name, batch.worker_token)
		self.assertEqual(len(_stock_issues(pl)), 1)

	def test_17_worker_death_and_safe_resume(self):
		item = self._item(self.wh_liq, stock=20)
		orders = [self._started((item, self.wh_liq, 1)) for _i in range(3)]
		frappe.flags.completado_masivo_defer_job = True
		try:
			result = self._confirm(pick_lists=orders)
			batch = frappe.get_doc(service.BATCH, result["name"])
			original = service.process_item_isolated
			calls = []

			def dies_on_second(batch_name, item_name):
				calls.append(item_name)
				if len(calls) == 2:
					raise SystemError("worker muerto")
				return original(batch_name, item_name)

			with patch.object(service, "process_item_isolated", dies_on_second), fx.as_user(self.jefe):
				service.run_batch(batch.name, batch.worker_token)
			status = self._status(batch.name)
			self.assertEqual((status["status"], status["completed"], status["pending"]), (service.STATUS_INTERRUPTED, 1, 2))
			self.assertTrue(status["can_resume"])
			with fx.as_user(self.jefe):
				api.resume(batch.name)
			batch.reload()
			with fx.as_user(self.jefe):
				service.run_batch(batch.name, batch.worker_token)
		finally:
			frappe.flags.completado_masivo_defer_job = False
		status = self._status(batch.name)
		self.assertEqual((status["status"], status["completed"], status["pending"]), (service.STATUS_DONE, 3, 0))
		for pl in orders:
			self.assertEqual(len(_stock_issues(pl)), 1)
		self.assertEqual(_actual(item, self.wh_liq), 17)

	def test_17b_worker_killed_mid_order_resumes_without_duplicate_issue(self):
		"""The worker process dies INSIDE an order: after the fill, note, submit
		and Material Issue ran but before its commit. The database drops that
		open transaction; the batch goes stale; resume redoes it exactly once."""
		item = self._item(self.wh_liq, stock=20)
		orders = [self._started((item, self.wh_liq, 1)) for _i in range(3)]
		frappe.flags.completado_masivo_defer_job = True
		try:
			batch = frappe.get_doc(service.BATCH, self._confirm(pick_lists=orders)["name"])
			original = service.process_item_isolated
			calls = []

			def killed_mid_second(batch_name, item_name):
				calls.append(item_name)
				if len(calls) == 2:
					service.process_item(batch_name, item_name)  # everything done, not committed
					raise SystemExit("worker killed")
				return original(batch_name, item_name)

			with patch.object(service, "process_item_isolated", killed_mid_second), fx.as_user(self.jefe):
				with self.assertRaises(SystemExit):
					service.run_batch(batch.name, batch.worker_token)
			frappe.db.rollback()  # the dead process' open transaction never commits
			self.assertEqual(sum(len(_stock_issues(pl)) for pl in orders), 1)
			self.assertEqual(_actual(item, self.wh_liq), 19)
			frappe.db.set_value(service.BATCH, batch.name, "heartbeat_on", "2020-01-01 00:00:00", update_modified=False)
			frappe.db.commit()
			with fx.as_user(self.jefe):
				api.resume(batch.name)
			frappe.db.commit()
			batch.reload()
			with fx.as_user(self.jefe):
				service.run_batch(batch.name, batch.worker_token)
		finally:
			frappe.flags.completado_masivo_defer_job = False
		status = self._status(batch.name)
		self.assertEqual((status["status"], status["completed"], status["pending"]), (service.STATUS_DONE, 3, 0))
		for pl in orders:
			self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 1)
			self.assertEqual(len(_stock_issues(pl)), 1)
			self.assertEqual(sum(1 for c in self._comments(pl) if batch.name in c), 1)
		self.assertEqual(_actual(item, self.wh_liq), 17)
		# Resuming a finished batch is refused.
		with self.assertRaises(service.CompletadoMasivoError), fx.as_user(self.jefe):
			api.resume(batch.name)
		frappe.db.rollback()

	def test_18_old_worker_stops_after_takeover_and_close_releases_the_lock(self):
		item = self._item(self.wh_liq, stock=20)
		orders = [self._started((item, self.wh_liq, 1)) for _i in range(2)]
		frappe.flags.completado_masivo_defer_job = True
		try:
			result = self._confirm(pick_lists=orders)
			batch = frappe.get_doc(service.BATCH, result["name"])
			old_token = batch.worker_token
			frappe.db.set_value(service.BATCH, batch.name, "heartbeat_on", "2020-01-01 00:00:00", update_modified=False)
			frappe.db.commit()
			with fx.as_user(self.jefe):
				api.close(batch.name)
				frappe.db.commit()  # the request's own commit
				service.run_batch(batch.name, old_token)  # the old worker wakes up: does nothing
		finally:
			frappe.flags.completado_masivo_defer_job = False
		status = self._status(batch.name)
		self.assertEqual((status["status"], status["completed"], status["skipped"]), (service.STATUS_CLOSED, 0, 2))
		self.assertIsNone(frappe.db.get_value(service.BATCH, batch.name, "active_company_lock"))
		for pl in orders:
			self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 0)

	# =====================================================================
	# Security
	# =====================================================================

	def test_19_only_jefe_de_bodega_and_system_manager(self):
		item = self._item(self.wh_liq, stock=5)
		pl = self._started((item, self.wh_liq, 1))
		for user in (self.bodega_user, self.facturacion_user):
			with self.assertRaises(frappe.PermissionError):
				self._preview(user=user)
			with self.assertRaises(frappe.PermissionError):
				self._confirm(user=user, pick_lists=[pl])
			with self.assertRaises(frappe.PermissionError):
				with fx.as_user(user):
					api.get_history()
		self.assertTrue(self._row(self._preview(user=self.sysman), pl)["eligible"])
		self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 0)

	def test_20_physical_confirmation_is_mandatory(self):
		item = self._item(self.wh_liq, stock=5)
		pl = self._started((item, self.wh_liq, 1))
		for value in (0, None, "no"):
			with self.assertRaises(service.CompletadoMasivoError):
				self._confirm(pick_lists=[pl], physical_confirmed=value)
		self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 0)

	def test_21_audit_records_cannot_be_written_or_deleted_by_hand(self):
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{"doctype": service.BATCH, "company": fx.COMPANY, "status": service.STATUS_DONE, "requested_by": "Administrator"}
			).insert()
		item = self._item(self.wh_liq, stock=5)
		pl = self._started((item, self.wh_liq, 1))
		result = self._confirm(pick_lists=[pl])
		batch = frappe.get_doc(service.BATCH, result["name"])
		batch.completed_count = 99
		with self.assertRaises(frappe.PermissionError):
			batch.save()
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc(service.BATCH, result["name"])
		frappe.db.rollback()

	def test_21b_desk_and_rest_paths_cannot_create_edit_rename_or_delete_audit(self):
		"""The frappe.client endpoints Desk and REST (/api/resource,
		/api/method/frappe.client.*) end up in, called as Jefe de Bodega and as
		System Manager, on both audit DocTypes: everything refused, nothing
		changed."""
		from frappe import client
		from frappe.model.rename_doc import rename_doc

		item = self._item(self.wh_liq, stock=5)
		pl = self._started((item, self.wh_liq, 1))
		batch_name = self._confirm(pick_lists=[pl])["name"]
		item_name = self._result_item(batch_name, pl).name
		frappe.db.commit()
		watched = {
			service.BATCH: (batch_name, ["completed_count", "status", "requested_by"], "completed_count", 99),
			service.ITEM: (item_name, ["result", "message", "stock_entry"], "result", service.RESULT_ERROR),
		}
		before = {dt: (frappe.db.get_value(dt, n, f), frappe.db.count(dt)) for dt, (n, f, _x, _y) in watched.items()}
		for user in (self.jefe, self.sysman):
			for doctype, (name, _fields, field, value) in watched.items():
				with fx.as_user(user):
					new = {"doctype": doctype, "company": fx.COMPANY, "completado_masivo": batch_name, "pick_list": pl}
					with self.assertRaises(frappe.PermissionError, msg=f"insert {doctype} {user}"):
						client.insert(new)
					frappe.db.rollback()
					with self.assertRaises(frappe.PermissionError, msg=f"set_value {doctype} {user}"):
						client.set_value(doctype, name, field, value)
					frappe.db.rollback()
					doc = frappe.get_doc(doctype, name).as_dict()
					doc[field] = value
					with self.assertRaises(frappe.PermissionError, msg=f"save {doctype} {user}"):
						client.save(doc)
					frappe.db.rollback()
					with self.assertRaises((frappe.PermissionError, frappe.ValidationError), msg=f"delete {doctype} {user}"):
						client.delete(doctype, name)
					frappe.db.rollback()
					with self.assertRaises((frappe.PermissionError, frappe.ValidationError), msg=f"rename {doctype} {user}"):
						rename_doc(doctype, name, name + "-X")
					frappe.db.rollback()
		for doctype, (name, fields, _x, _y) in watched.items():
			self.assertEqual((frappe.db.get_value(doctype, name, fields), frappe.db.count(doctype)), before[doctype])

	def test_22_other_company_user_is_refused(self):
		user = self.world.user(f"fgcm-otra-{frappe.generate_hash(length=4)}@example.com", ["Jefe de Bodega"])
		self.world.company_user_permission(user, "_Test Company")
		frappe.db.commit()
		with self.assertRaises(frappe.PermissionError):
			self._preview(user=user)

	def test_23_select_all_honours_exclusions_and_reports_status_pages(self):
		item = self._item(self.wh_liq, stock=20)
		orders = [self._started((item, self.wh_liq, 1)) for _i in range(3)]
		keep_out = orders[1]
		result = self._confirm(excluded_pick_lists=[keep_out])
		done = {r["pick_list"] for r in self._status(result["name"], page_length=200)["items"]}
		self.assertIn(orders[0], done)
		self.assertIn(orders[2], done)
		self.assertNotIn(keep_out, done)
		self.assertEqual(frappe.db.get_value("Pick List", keep_out, "docstatus"), 0)
		completed = self._status(result["name"], result=service.RESULT_COMPLETED)
		self.assertTrue(all(i["result"] == service.RESULT_COMPLETED for i in completed["items"]))


class _authorize:
	"""Context manager: authorized structure change of an order's Pick List
	(test setup of the 3 + 1 split the real builders produce)."""

	def __init__(self, doc):
		self.doc = doc

	def __enter__(self):
		pick_list_guard.authorize(self.doc)
		return self.doc

	def __exit__(self, *exc):
		return False

# -*- coding: utf-8 -*-
"""Bodega -- productos sin tasa de valoración válida
(fulfillment.valuation_service, api.valoracion, the forced COMPLETAR
PEDIDO and the bulk completion, the «Articulos sin Valoracion» report).

Real chain: Sales Order -> full-demand Pick List -> Bodega picking ->
COMPLETAR PEDIDO with «Completar sin inventario» ON, real Material Issues in
this suite's own throwaway warehouses. ERPNext's own valuation is never
patched except where a test says so explicitly (rate mismatch)."""

import json
import os
import threading
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from erpnext.stock.stock_ledger import get_valuation_rate

from fabergray_erp import completado_masivo_service as service
from fabergray_erp.api import completado_masivo as cm_api, valoracion as val_api
from fabergray_erp.fabrigray_erp.report.articulos_sin_valoracion import articulos_sin_valoracion as report
from fabergray_erp.fulfillment import stock_issue_service, valuation_service as vs
from fabergray_erp.tests import fixtures as fx
from fabergray_erp.tests.test_completado_masivo import CompletadoMasivoMixin
from fabergray_erp.tests.test_inventario_out_stock_issue import RATE, _actual, _stock_issues

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []

_APP = frappe.get_app_path("fabergray_erp")
_BODEGA_JS = os.path.join(_APP, "fabrigray_erp", "page", "bodega", "bodega.js")
_WINDOW_JS = os.path.join(_APP, "public", "js", "valoracion_bodega.js")


class TestBodegaValoracion(CompletadoMasivoMixin, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._setup_cm_world("FGVAL")
		# LIFO: runs BEFORE world.cleanup, so the throwaway Items have no
		# audit rows linking to them when they are deleted.
		cls.addClassCleanup(cls._purge_audit)

	@classmethod
	def _purge_audit(cls):
		"""Test-only: this suite's own audit rows (on its own throwaway
		Items). The service never deletes them."""
		frappe.db.rollback()
		if cls.item_codes:
			frappe.db.delete(vs.AUDIT_DOCTYPE, {"item_code": ["in", cls.item_codes]})
			frappe.db.delete("Comment", {"reference_doctype": "Item", "reference_name": ["in", cls.item_codes]})
			frappe.db.delete("Version", {"ref_doctype": "Item", "docname": ["in", cls.item_codes]})
		frappe.db.commit()

	def tearDown(self):
		frappe.db.rollback()
		frappe.local.response.pop("fg_valuation_problems", None)

	# -- helpers ----------------------------------------------------------------
	def _picked_order(self, *lines, picked=None):
		_so, pl = self._order(*lines)
		self._pick(pl, picked)
		frappe.db.commit()  # a refused completion rolls back: never the fixtures with it
		return pl

	def _price(self, item_code, price_list, rate):
		doc = frappe.get_doc(
			{"doctype": "Item Price", "item_code": item_code, "price_list": price_list, "price_list_rate": rate}
		).insert()
		frappe.db.commit()
		return doc

	def _register(self, entries, user=None, **kw):
		with fx.as_user(user or self.jefe):
			return val_api.register_costs(json.dumps(entries), **kw)

	def _entry(self, item_code, rate, warehouses=None, **kw):
		entry = {
			"item_code": item_code,
			"rate": rate,
			"reason": "Factura del proveedor",
			"reference": "FC-123",
			"warehouses": warehouses or [self.wh_liq],
			"seen_rate": 0,
		}
		entry.update(kw)
		return entry

	def _posted_rate(self, pl, item_code, warehouse):
		entry = _stock_issues(pl)[0].name
		row = frappe.db.sql(
			"""SELECT SUM(stock_value_difference) v, SUM(actual_qty) q FROM `tabStock Ledger Entry`
			WHERE voucher_no = %s AND item_code = %s AND warehouse = %s AND is_cancelled = 0""",
			(entry, item_code, warehouse),
			as_dict=True,
		)[0]
		return abs(flt(row.v) / flt(row.q))

	def _assert_untouched(self, pl, picked):
		self.assertEqual(frappe.db.get_value("Pick List", pl, "docstatus"), 0)
		self.assertEqual(_stock_issues(pl), [])
		self.assertEqual(self._picked(pl), picked)  # the picking is kept

	# =====================================================================
	# Cause: the currency of ERPNext's fallback
	# =====================================================================

	def test_01_buying_price_in_company_currency_is_valid_like_erpnext_posts_it(self):
		item = self._item(self.wh_liq)
		self._price(item, "Standard Buying", 2750)
		# The old pre-check (no currency) found nothing; ERPNext posts with
		# the company currency and does find the buying price.
		self.assertEqual(flt(get_valuation_rate(item, self.wh_liq, "Stock Entry", "", raise_error_if_no_rate=False)), 0)
		resolved = vs.resolve(item, self.wh_liq, fx.COMPANY)
		self.assertEqual((resolved.status, resolved.source, resolved.rate), (vs.STATUS_OK, "lista_compra", 2750))

		pl = self._picked_order((item, self.wh_liq, 2))
		self._set_policy(True)
		self._complete(pl)

		self.assertEqual(len(_stock_issues(pl)), 1)
		self.assertEqual(self._posted_rate(pl, item, self.wh_liq), 2750)
		self.assertEqual(_actual(item, self.wh_liq), -2)

	# =====================================================================
	# Individual COMPLETAR PEDIDO
	# =====================================================================

	def test_02_selling_price_only_blocks_and_lists_every_product(self):
		valued = self._item(self.wh_liq)
		frappe.db.set_value("Item", valued, "valuation_rate", RATE)
		first = self._item(self.wh_liq)
		second = self._item(self.wh_var)
		for item in (first, second):
			self._price(item, "Standard Selling", 4485)  # a selling price is never a cost
		pl = self._picked_order((valued, self.wh_liq, 2), (first, self.wh_liq, 1), (second, self.wh_var, 3))
		self._set_policy(True)

		with self.assertRaises(vs.MissingValuationRateForForcedIssueError) as ctx:
			self._complete(pl)
		problems = ctx.exception.problems
		side_channel = frappe.local.response.get("fg_valuation_problems")
		frappe.db.rollback()

		self.assertEqual(sorted(p["item_code"] for p in problems), sorted([first, second]))
		self.assertEqual([p["item_code"] for p in side_channel], [p["item_code"] for p in problems])
		self.assertTrue(all(p["status"] == vs.STATUS_NO_COST and p["orders"] == [pl] for p in problems))
		self.assertEqual({p["item_code"]: p["qty"] for p in problems}, {first: 1, second: 3})
		for p in problems:
			self.assertNotIn(4485, [s["rate"] for s in p["suggestions"]])
		self._assert_untouched(pl, [2, 1, 3])
		self.assertEqual(flt(frappe.db.get_value("Item", first, "valuation_rate")), 0)  # nothing invented

		with fx.as_user(self.bodega_user):
			view = val_api.get_pick_list_valuation(pl)
		self.assertEqual(sorted(g["item_code"] for g in view["groups"]), sorted([first, second]))
		self.assertFalse(view["can_register"])

	def test_03_register_as_jefe_then_retry_completes_once_with_the_registered_rate(self):
		first = self._item(self.wh_liq)
		second = self._item(self.wh_var)
		pl = self._picked_order((first, self.wh_liq, 2), (second, self.wh_var, 1))
		self._set_policy(True)
		with self.assertRaises(vs.MissingValuationRateForForcedIssueError):
			self._complete(pl)
		frappe.db.rollback()

		result = self._register(
			[self._entry(first, 1234.5), self._entry(second, 800, warehouses=[self.wh_var], reference="")], pick_list=pl
		)
		frappe.db.commit()
		self.assertEqual(result["count"], 2)

		self._complete(pl)  # REINTENTAR: same picking, nothing re-picked
		self.assertEqual(len(_stock_issues(pl)), 1)
		self.assertEqual(self._posted_rate(pl, first, self.wh_liq), 1234.5)
		self.assertEqual(self._posted_rate(pl, second, self.wh_var), 800)
		self.assertEqual((_actual(first, self.wh_liq), _actual(second, self.wh_var)), (-2, -1))
		self._complete(pl)  # idempotent: never a second issue
		self.assertEqual(len(_stock_issues(pl)), 1)

		audit = frappe.get_all(
			vs.AUDIT_DOCTYPE,
			filters={"item_code": ["in", [first, second]]},
			fields=["item_code", "previous_rate", "registered_rate", "registered_by", "pick_list", "purchase_reference", "reason", "currency"],
			order_by="item_code asc",
		)
		self.assertEqual(len(audit), 2)
		self.assertEqual({a.item_code: a.registered_rate for a in audit}, {first: 1234.5, second: 800})
		self.assertTrue(all(a.registered_by == self.jefe and a.pick_list == pl and a.previous_rate == 0 for a in audit))
		self.assertEqual({a.currency for a in audit}, {"COP"})
		comments = frappe.get_all(
			"Comment", filters={"reference_doctype": "Item", "reference_name": first}, pluck="content"
		)
		self.assertTrue(any("Factura del proveedor" in c and "FC-123" in c for c in comments))

	def test_04_negative_stock_with_partial_stock_keeps_erpnext_valuation(self):
		item = self._item(self.wh_liq, stock=1)  # one unit valued at RATE (FIFO)
		pl = self._picked_order((item, self.wh_liq, 3))
		self.assertEqual(vs.resolve(item, self.wh_liq, fx.COMPANY).status, vs.STATUS_OK)
		self._set_policy(True)

		self._complete(pl)

		self.assertEqual(_actual(item, self.wh_liq), -2)
		self.assertEqual(len(_stock_issues(pl)), 1)
		self.assertGreater(self._posted_rate(pl, item, self.wh_liq), 0)

	def test_05_zero_valued_last_movement_requires_an_inventory_adjustment(self):
		item = self._item(self.wh_liq)
		self.world.stock_up_real(item, self.wh_liq, 1, rate=0)
		frappe.db.commit()
		pl = self._picked_order((item, self.wh_liq, 3))
		self._set_policy(True)

		with self.assertRaises(vs.MissingValuationRateForForcedIssueError) as ctx:
			self._complete(pl)
		frappe.db.rollback()
		(problem,) = ctx.exception.problems
		self.assertEqual((problem["status"], problem["requires_adjustment"]), (vs.STATUS_ADJUSTMENT, True))
		self.assertIn("REQUIERE AJUSTE DE INVENTARIO", str(ctx.exception))

		with self.assertRaises(vs.CostRegistrationError) as reg:
			self._register([self._entry(item, 900)])
		frappe.db.rollback()
		self.assertIn("REQUIERE AJUSTE DE INVENTARIO", str(reg.exception))
		self.assertEqual(flt(frappe.db.get_value("Item", item, "valuation_rate")), 0)
		self.assertEqual(frappe.db.count(vs.AUDIT_DOCTYPE, {"item_code": item}), 0)
		self._assert_untouched(pl, [1, 2])  # the Pick List split the line by stock

	def test_06_a_cost_registered_by_another_user_is_never_overwritten_silently(self):
		item = self._item(self.wh_liq)
		self._register([self._entry(item, 1000)], user=self.jefe)
		frappe.db.commit()

		# The System Manager still saw 0 (stale screen).
		with self.assertRaises(vs.ConcurrentCostRegistrationError):
			self._register([self._entry(item, 1500)], user=self.sysman)
		frappe.db.rollback()
		self.assertEqual(flt(frappe.db.get_value("Item", item, "valuation_rate")), 1000)
		# Saw the current value but nothing is pending any more: still refused.
		with self.assertRaises(vs.ConcurrentCostRegistrationError):
			self._register([self._entry(item, 1500, seen_rate=1000)], user=self.sysman)
		frappe.db.rollback()

		# Express authorization.
		self._register([self._entry(item, 1500, overwrite_confirmed=1)], user=self.sysman)
		frappe.db.commit()
		self.assertEqual(flt(frappe.db.get_value("Item", item, "valuation_rate")), 1500)
		last = frappe.get_all(
			vs.AUDIT_DOCTYPE, filters={"item_code": item}, fields=["previous_rate", "registered_rate", "overwrite_confirmed"], order_by="creation desc", limit=1
		)[0]
		self.assertEqual((last.previous_rate, last.registered_rate, last.overwrite_confirmed), (1000, 1500, 1))

	def test_07_two_simultaneous_registrations_keep_exactly_one(self):
		item = self._item(self.wh_liq)
		frappe.db.commit()
		site = frappe.local.site
		users = (self.jefe, self.sysman)
		outcomes = [None, None]
		barrier = threading.Barrier(2)

		def attempt(index):
			frappe.init(site=site)
			frappe.connect()
			frappe.set_user(users[index])
			try:
				barrier.wait(timeout=30)
				val_api.register_costs(json.dumps([self._entry(item, 1000 + index)]))
				frappe.db.commit()
				outcomes[index] = "ok"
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
		self.assertEqual(sorted(outcomes), ["ConcurrentCostRegistrationError", "ok"], outcomes)
		self.assertEqual(frappe.db.count(vs.AUDIT_DOCTYPE, {"item_code": item}), 1)
		winner = outcomes.index("ok")
		self.assertEqual(flt(frappe.db.get_value("Item", item, "valuation_rate")), 1000 + winner)

	def test_08_only_jefe_and_system_manager_and_only_real_costs(self):
		item = self._item(self.wh_liq)
		frappe.db.commit()
		with self.assertRaises(frappe.PermissionError):
			self._register([self._entry(item, 1000)], user=self.bodega_user)
		frappe.db.rollback()
		for bad in (0, -5, "abc", None, float("nan")):
			with self.assertRaises(vs.CostRegistrationError, msg=bad):
				self._register([self._entry(item, bad)])
			frappe.db.rollback()
		with self.assertRaises(vs.CostRegistrationError):
			self._register([self._entry(item, 1000, reason="ok")])  # reason too short
		frappe.db.rollback()
		self.assertEqual(flt(frappe.db.get_value("Item", item, "valuation_rate")), 0)

		# The audit can't be written or deleted by hand, System Manager included.
		with fx.as_user(self.sysman):
			with self.assertRaises(frappe.PermissionError):
				frappe.get_doc(
					{"doctype": vs.AUDIT_DOCTYPE, "item_code": item, "company": fx.COMPANY, "registered_rate": 5, "reason": "a mano"}
				).insert()
		frappe.db.rollback()
		self._register([self._entry(item, 700)], user=self.sysman)
		frappe.db.commit()
		name = frappe.db.get_value(vs.AUDIT_DOCTYPE, {"item_code": item})
		with fx.as_user(self.sysman):
			with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
				frappe.delete_doc(vs.AUDIT_DOCTYPE, name)
		frappe.db.rollback()
		with self.assertRaises(frappe.ValidationError):  # Administrator too: the controller refuses
			frappe.delete_doc(vs.AUDIT_DOCTYPE, name)
		frappe.db.rollback()
		self.assertTrue(frappe.db.exists(vs.AUDIT_DOCTYPE, name))
		with fx.as_user(self.sysman):
			doc = frappe.get_doc(vs.AUDIT_DOCTYPE, name)
			doc.registered_rate = 1
			with self.assertRaises(frappe.PermissionError):
				doc.save()
		frappe.db.rollback()

	def test_09_posted_rate_must_match_the_validated_rate(self):
		item = self._item(self.wh_liq)
		frappe.db.set_value("Item", item, "valuation_rate", RATE)
		pl = self._picked_order((item, self.wh_liq, 2))
		self._set_policy(True)
		real = vs.erpnext_rate

		with patch.object(vs, "erpnext_rate", side_effect=lambda *a: real(*a) + 1):
			with self.assertRaises(vs.ValuationRateMismatchError):
				self._complete(pl)
		frappe.db.rollback()

		self._assert_untouched(pl, [2])
		self.assertEqual(_actual(item, self.wh_liq), 0)

	def test_10_rows_sent_to_produccion_with_zero_picked_are_not_valued(self):
		valued = self._item(self.wh_liq)
		frappe.db.set_value("Item", valued, "valuation_rate", RATE)
		production = self._item(self.wh_liq)  # no cost at all, 0 picked, shortage reported
		pl = self._picked_order((valued, self.wh_liq, 2), (production, self.wh_liq, 4), picked={production: 0})
		self._set_policy(True)

		# Never asked for a cost: it issues nothing.
		self.assertEqual(vs.pick_list_problems(frappe.get_doc("Pick List", pl)), [])
		self.assertNotIn(production, [p["item_code"] for p in vs.open_order_problems(fx.COMPANY)])
		# Producción's existing rule is unchanged (not a valuation refusal).
		with self.assertRaises(frappe.ValidationError) as ctx:
			self._complete(pl)
		frappe.db.rollback()
		self.assertNotIsInstance(ctx.exception, vs.MissingValuationRateForForcedIssueError)
		self.assertIn("faltante reportado sin unidades alistadas", str(ctx.exception))
		self._assert_untouched(pl, [2, 0])

	def test_11_policy_off_is_unchanged(self):
		item = self._item(self.wh_liq)  # no cost, no stock
		pl = self._picked_order((item, self.wh_liq, 1))
		with self.assertRaises(stock_issue_service.InsufficientStockForIssueError):
			self._complete(pl)
		frappe.db.rollback()
		self._assert_untouched(pl, [1])

	# =====================================================================
	# Bulk completion
	# =====================================================================

	def test_12_bulk_preview_groups_by_product_and_a_registered_cost_unblocks_every_order(self):
		shared = self._item(self.wh_liq)
		other = self._item(self.wh_var)
		valued = self._item(self.wh_liq)
		frappe.db.set_value("Item", valued, "valuation_rate", RATE)
		first = self._started((shared, self.wh_liq, 2))
		second = self._started((shared, self.wh_liq, 3), (other, self.wh_var, 1))
		fine = self._started((valued, self.wh_liq, 1))
		self._set_policy(True)

		preview = self._preview()
		self.assertEqual(self._row(preview, first)["reason_code"], "sin_valoracion")
		self.assertEqual(self._row(preview, second)["reason_code"], "sin_valoracion")
		self.assertTrue(self._row(preview, fine)["eligible"])
		self.assertEqual(preview["summary"]["without_valuation"], 2)
		groups = {g["item_code"]: g for g in preview["valuation_required"]}
		self.assertEqual(sorted(groups), sorted([shared, other]))
		self.assertEqual(groups[shared]["qty"], 5)  # one entry for both orders
		self.assertEqual(len(groups[shared]["orders"]), 2)
		self.assertTrue(preview["can_register_costs"])

		self._register([self._entry(shared, 1100), self._entry(other, 300, warehouses=[self.wh_var])])
		frappe.db.commit()
		preview = self._preview()
		self.assertEqual(preview["valuation_required"], [])
		self.assertTrue(all(self._row(preview, pl)["eligible"] for pl in (first, second, fine)))

		result = self._confirm(pick_lists=[first, second, fine])
		self.assertEqual((result["completed"], result["completed_without_stock"], result["failed"]), (3, 3, 0))
		self.assertEqual(_actual(shared, self.wh_liq), -5)
		self.assertEqual(self._posted_rate(first, shared, self.wh_liq), 1100)

	def test_13_bulk_failure_for_valuation_is_retried_in_the_same_batch(self):
		item = self._item(self.wh_liq)
		frappe.db.set_value("Item", item, "valuation_rate", RATE)
		pl = self._started((item, self.wh_liq, 2))
		self._set_policy(True)
		frappe.flags.completado_masivo_defer_job = True
		try:
			batch_name = self._confirm(pick_lists=[pl])["name"]
		finally:
			frappe.flags.completado_masivo_defer_job = False
		# The cost disappears before the worker runs.
		frappe.db.set_value("Item", item, "valuation_rate", 0)
		frappe.db.commit()
		batch = frappe.get_doc(service.BATCH, batch_name)
		with fx.as_user(self.jefe):
			service.run_batch(batch.name, batch.worker_token)

		row = self._result_item(batch_name, pl)
		self.assertEqual(row.result, service.RESULT_ERROR)
		self.assertIn("Sin tasa de valoración", row.message)
		self.assertEqual([p["item_code"] for p in json.loads(row.valuation_problems)], [item])
		self._assert_untouched(pl, [0])  # the bulk fill was rolled back with it
		status = self._status(batch_name)
		self.assertEqual([g["item_code"] for g in status["valuation_required"]], [item])
		self.assertEqual((status["valuation_failed_orders"], status["can_retry_valuation"]), (1, True))

		self._register([self._entry(item, 950)], batch=batch_name)
		frappe.db.commit()
		self.assertEqual(self._status(batch_name)["valuation_required"], [])
		with fx.as_user(self.jefe):
			status = cm_api.retry_valuation_failed(batch_name)

		self.assertEqual((status["status"], status["completed"], status["failed"]), (service.STATUS_DONE, 1, 0))
		self.assertEqual(len(_stock_issues(pl)), 1)
		self.assertEqual(self._posted_rate(pl, item, self.wh_liq), 950)
		self.assertIsNone(frappe.db.get_value(service.BATCH, batch_name, "active_company_lock"))
		self.assertEqual(
			frappe.db.get_value(vs.AUDIT_DOCTYPE, {"item_code": item}, "completado_masivo"), batch_name
		)
		with self.assertRaises(service.CompletadoMasivoError):
			with fx.as_user(self.jefe):
				cm_api.retry_valuation_failed(batch_name)  # nothing left to retry
		frappe.db.rollback()

	# =====================================================================
	# Administrative report
	# =====================================================================

	def test_14_report_puts_blocking_products_first_without_limits(self):
		item = self._item(self.wh_liq)
		pl = self._picked_order((item, self.wh_liq, 2))
		with fx.as_user(self.jefe):
			columns, data = report.execute({})
		self.assertTrue(columns)
		blocking = [r for r in data if r["priority"] == 1 and r["item_code"] == item]
		self.assertEqual(len(blocking), 1)
		self.assertIn(pl, blocking[0]["orders"])
		self.assertEqual(blocking[0]["qty"], 2)
		priorities = [r["priority"] for r in data]
		self.assertEqual(priorities, sorted(priorities))  # blocking first
		catalog = [r for r in data if r["priority"] == 2]
		self.assertIn(item, {r["item_code"] for r in catalog})
		without = frappe.db.sql(
			"""SELECT COUNT(*) FROM `tabItem` i WHERE i.disabled = 0 AND i.is_stock_item = 1 AND IFNULL(i.has_variants, 0) = 0
			AND IFNULL(i.valuation_rate, 0) <= 0 AND IFNULL(i.standard_rate, 0) <= 0
			AND NOT EXISTS (SELECT 1 FROM `tabItem Price` p WHERE p.item_code = i.name AND p.buying = 1
				AND p.currency = %s AND p.price_list_rate > 0)""",
			vs.company_currency(fx.COMPANY),
		)[0][0]
		self.assertEqual(len(catalog), without)  # every one, never the first 500
		with fx.as_user(self.jefe):
			_c, only = report.execute({"only_blocking": 1})
		self.assertTrue(all(r["priority"] == 1 for r in only))
		with fx.as_user(self.bodega_user):
			with self.assertRaises(frappe.PermissionError):
				report.execute({})

	def test_15_ui_wires_the_valuation_window(self):
		with open(_BODEGA_JS) as f:
			js = f.read()
		with open(_WINDOW_JS) as f:
			window = f.read()
		self.assertIn("MissingValuationRateForForcedIssueError", js)
		self.assertIn("GUARDAR COSTOS Y REINTENTAR PEDIDO", js)
		self.assertIn("retry_valuation_failed", js)
		self.assertIn("/assets/fabergray_erp/js/valoracion_bodega.js", js)
		self.assertIn("REQUIERE AJUSTE DE INVENTARIO", window)
		self.assertIn("ConcurrentCostRegistrationError", window)
		self.assertIn("fabergray_erp.api.valoracion.", window)

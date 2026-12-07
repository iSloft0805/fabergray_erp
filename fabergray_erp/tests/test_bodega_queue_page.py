# -*- coding: utf-8 -*-
"""BODEGA-OPT -- "Pedidos por gestionar": api.bodega.get_queue_page().

Real chain (Sales Order -> full-demand Pick List -> Bodega picking) in this
suite's own TestWorld. Every assertion is scoped to this run's own orders
(the unique customer of the class, or an explicit name list): the dev site's
real orders are never counted, modified or relied upon."""

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime

from fabergray_erp.api import bodega
from fabergray_erp.tests import fixtures as fx
from fabergray_erp.tests.test_inventario_out_stock_issue import _StockIssueMixin

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []


class TestBodegaQueuePage(_StockIssueMixin, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._setup_world("FGQP")
		cls.other_wh = cls.world.warehouse(f"FGQP Otra {cls.tag}").name
		cls.jefe = cls.world.user(f"fgqp-jefe-{cls.tag.lower()}@example.com", ["Jefe de Bodega"])
		cls.no_role = cls.world.user(f"fgqp-none-{cls.tag.lower()}@example.com", ["Vendedora"])
		cls.customer_label = frappe.db.get_value("Customer", cls.customer_name, "customer_name")
		frappe.db.commit()

		self = cls()
		item = self._item(cls.wh_liq, stock=500)
		cls.item = item
		# Oldest first: the creation timestamps are pinned below.
		cls.pendiente = self._order((item, cls.wh_liq, 1))[1]
		cls.alistando = self._order((item, cls.wh_liq, 2))[1]
		self._start(cls.alistando)
		cls.faltante = self._order((item, cls.wh_liq, 3))[1]
		self._pick(cls.faltante, {item: 1})  # reports the 2 missing units
		cls.listo = self._order((item, cls.wh_liq, 1))[1]
		self._pick(cls.listo)
		self._complete(cls.listo)
		cls.cancelado = self._order((item, cls.wh_liq, 1))[1]
		self._pick(cls.cancelado)
		self._complete(cls.cancelado)
		fx.TestWorld._cancel_stock_issues_of(cls.cancelado)
		frappe.get_doc("Pick List", cls.cancelado).cancel()
		# Another warehouse the scoped Bodega user may not read.
		other_item = self._item(cls.other_wh, stock=10)
		cls.ajeno = self._order((other_item, cls.other_wh, 1))[1]

		base = add_days(now_datetime(), -30)
		for days, name in enumerate([cls.pendiente, cls.alistando, cls.faltante, cls.listo, cls.cancelado, cls.ajeno]):
			frappe.db.set_value("Pick List", name, "creation", add_days(base, days), update_modified=False)
		cls.so_of = {
			name: frappe.db.get_value("Pick List Item", {"parent": name}, "sales_order")
			for name in (cls.pendiente, cls.alistando, cls.faltante, cls.listo)
		}
		frappe.db.commit()

	def _start(self, pl):
		with fx.as_user(self.bodega_user):
			bodega.start_picking(pl)

	def _page(self, user=None, **kw):
		kw.setdefault("search", self.customer_label)
		with fx.as_user(user or "Administrator"):
			return bodega.get_queue_page(**kw)

	def _names(self, result):
		return [r["name"] for r in result["rows"]]

	# -- default listing --------------------------------------------------------

	def test_default_lists_only_operational_orders_shortages_first_then_oldest(self):
		result = self._page()
		self.assertEqual(result["scope"], "activos")
		self.assertEqual(self._names(result), [self.faltante, self.pendiente, self.alistando, self.ajeno])
		buckets = {r["name"]: r["bucket"] for r in result["rows"]}
		self.assertEqual(buckets[self.faltante], "con_faltantes")
		self.assertEqual(buckets[self.alistando], "en_alistamiento")
		self.assertEqual(buckets[self.pendiente], "pendientes")
		self.assertNotIn(self.listo, self._names(result))  # completed: never by default
		self.assertNotIn(self.cancelado, self._names(result))  # cancelled: never
		self.assertEqual(result["total"], 4)
		self.assertEqual(
			(result["counts"]["con_faltantes"], result["counts"]["en_alistamiento"], result["counts"]["pendientes"], result["counts"]["activos"]),
			(1, 1, 2, 4),
		)
		self.assertEqual(result["counts"]["listos"], 1)

	def test_rows_carry_the_card_fields_of_get_queue(self):
		row = next(r for r in self._page()["rows"] if r["name"] == self.alistando)
		self.assertEqual(row["sales_order"], self.so_of[self.alistando])
		self.assertEqual(row["commercial_name"], self.so_of[self.alistando])
		self.assertEqual(row["customer_name"], self.customer_label)
		self.assertEqual(row["item_count"], 1)
		self.assertEqual(row["fg_started_by"], self.bodega_user)

	def test_each_state_and_history_only_on_request(self):
		self.assertEqual(self._names(self._page(scope="con_faltantes")), [self.faltante])
		self.assertEqual(self._names(self._page(scope="en_alistamiento")), [self.alistando])
		self.assertEqual(self._names(self._page(scope="pendientes")), [self.pendiente, self.ajeno])
		self.assertEqual(self._names(self._page(scope="listos")), [self.listo])
		todos = self._names(self._page(scope="todos"))
		self.assertEqual(todos, [self.faltante, self.pendiente, self.alistando, self.ajeno, self.listo])
		self.assertNotIn(self.cancelado, todos)

	def test_buckets_match_get_queue(self):
		with fx.as_user("Administrator"):
			queue = bodega.get_queue()
		mine = {self.pendiente, self.alistando, self.faltante, self.listo, self.ajeno}
		expected = {pl["name"]: bucket for bucket in bodega.QUEUE_BUCKETS for pl in queue[bucket] if pl["name"] in mine}
		got = {r["name"]: r["bucket"] for r in self._page(scope="todos")["rows"]}
		self.assertEqual(got, expected)

	# -- search ------------------------------------------------------------------

	def test_search_by_partial_customer_name_order_number_and_pick_list(self):
		partial = self.customer_label[2:-2].lower()
		self.assertIn(self.alistando, self._names(self._page(search=partial)))
		by_order = self._page(search=self.so_of[self.alistando], scope="todos")
		self.assertEqual(self._names(by_order), [self.alistando])
		by_pick_list = self._page(search=self.faltante, scope="todos")
		self.assertEqual(self._names(by_pick_list), [self.faltante])
		self.assertEqual(self._page(search="zz-no-existe-" + self.tag)["rows"], [])

	def test_search_never_matches_history_unless_requested(self):
		self.assertEqual(self._page(search=self.listo)["rows"], [])
		self.assertEqual(self._names(self._page(search=self.listo, scope="listos")), [self.listo])

	def test_wildcards_in_the_search_are_literal(self):
		self.assertEqual(self._page(search="%")["rows"], [])
		self.assertEqual(self._page(search="_")["rows"], [])

	def test_date_range(self):
		creation = frappe.db.get_value("Pick List", self.alistando, "creation")
		day = str(creation.date())
		self.assertEqual(self._names(self._page(date_from=day, date_to=day, scope="todos")), [self.alistando])
		self.assertEqual(self._page(date_from="2001-01-01", date_to="2001-01-02")["rows"], [])
		with self.assertRaises(bodega.QueueFilterError):
			self._page(date_from="2026-02-01", date_to="2026-01-01")
		with self.assertRaises(bodega.QueueFilterError):
			self._page(date_from="no-es-fecha")

	# -- pagination ------------------------------------------------------------

	def test_pagination_spans_segments_without_gaps_or_repeats(self):
		with fx.as_user("Administrator"):
			full = bodega.get_queue_page(scope="todos", search=self.customer_label, page_length=20)
		seen = []
		page = 1
		# Pages of 20 over 5 orders: one page; the walk below is generic.
		while True:
			result = self._page(scope="todos", page=page)
			if not result["rows"]:
				break
			seen += self._names(result)
			page += 1
		self.assertEqual(seen, self._names(full))
		self.assertEqual(len(seen), len(set(seen)))
		self.assertEqual(self._page(page=99)["rows"], [])

	def test_invalid_arguments_are_refused(self):
		for kw in ({"scope": "cancelados"}, {"page_length": 7}, {"search": "x" * 101}):
			with self.assertRaises(bodega.QueueFilterError):
				self._page(**kw)

	# -- permissions -------------------------------------------------------------

	def test_warehouse_scoped_user_never_sees_other_warehouses(self):
		result = self._page(user=self.bodega_user, scope="todos")
		self.assertNotIn(self.ajeno, self._names(result))
		self.assertIn(self.alistando, self._names(result))
		self.assertFalse(result["can_bulk_complete"])

	def test_bulk_flag_only_for_jefe_and_system_manager(self):
		self.assertTrue(self._page(user=self.jefe)["can_bulk_complete"])
		self.assertTrue(self._page()["can_bulk_complete"])  # Administrator

	def test_user_without_pick_list_read_is_refused(self):
		with self.assertRaises(frappe.PermissionError):
			self._page(user=self.no_role)

	def test_user_of_another_company_sees_nothing(self):
		user = self.world.user(f"fgqp-otra-{frappe.generate_hash(length=4)}@example.com", ["Bodega"])
		self.world.company_user_permission(user, "_Test Company")
		frappe.db.commit()
		result = self._page(user=user, scope="todos", search=None)
		self.assertEqual(result["rows"], [])
		self.assertEqual(result["total"], 0)
		self.assertEqual(sum(result["stats"].values()), 0)

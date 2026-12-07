# -*- coding: utf-8 -*-
"""BODEGA-OPT -- volume: "Pedidos por gestionar" pagination and bulk
completion over 100 and 1,000 isolated real-chain orders.

Each order is the real chain (Sales Order -> full-demand Pick List -> Bodega
start + picked quantities) in this suite's own TestWorld, with real stock in
its own throwaway warehouse. Every page and every batch is scoped to this
run's own orders (unique customer + candidate_names() narrowed to `mine`):
no real order is ever listed into a batch, modified or counted.

The 1,000-order class is long (minutes): run it on its own, sequentially,
never in parallel with another suite."""

import time
import uuid

import frappe
from frappe.tests import IntegrationTestCase

from fabergray_erp import completado_masivo_service as service
from fabergray_erp.api import bodega
from fabergray_erp.tests import fixtures as fx
from fabergray_erp.tests.test_completado_masivo import NO_BILLING, CompletadoMasivoMixin
from fabergray_erp.tests.test_inventario_out_stock_issue import _stock_issues

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []


class _VolumeMixin(CompletadoMasivoMixin):
	N = 0
	PREFIX = ""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._setup_cm_world(cls.PREFIX)
		self = cls()
		# One item per 100 orders keeps the Bin lock fan-out realistic.
		cls.items = [self._item(cls.wh_liq, stock=10 * min(cls.N, 100) + 50) for _ in range(max(1, cls.N // 100))]
		frappe.db.commit()
		started = time.monotonic()
		cls.orders = []
		for i in range(cls.N):
			item = cls.items[i % len(cls.items)]
			_so, pl = self._order((item, cls.wh_liq, 1 + i % 3))
			cls.mine.add(pl)
			with fx.as_user(cls.bodega_user):
				bodega.start_picking(pl)
			cls.orders.append(pl)
			if i % 50 == 49:
				frappe.db.commit()
		frappe.db.commit()
		cls.seed_seconds = time.monotonic() - started
		cls.timings = {}

	@classmethod
	def tearDownClass(cls):
		line = f"[VOLUMEN {cls.N}] siembra={cls.seed_seconds:.1f}s " + " ".join(f"{k}={v:.2f}s" for k, v in cls.timings.items())
		print("\n" + line)
		with open(frappe.get_site_path("logs", "completado_masivo_volume.log"), "a") as fh:
			fh.write(line + "\n")
		super().tearDownClass()

	def _page(self, **kw):
		kw.setdefault("search", self.customer_label)
		with fx.as_user(self.jefe):
			return bodega.get_queue_page(**kw)

	def _walk_pages(self, page_length):
		seen = []
		started = time.monotonic()
		first = self._page(page_length=page_length)
		page_count = first["page_count"]
		seen += [r["name"] for r in first["rows"]]
		for page in range(2, page_count + 1):
			seen += [r["name"] for r in self._page(page=page, page_length=page_length)["rows"]]
		return first, seen, time.monotonic() - started, page_count

	def test_1_queue_pagination_over_all_orders(self):
		first, seen, seconds, page_count = self._walk_pages(20)
		self.timings["paginas_20"] = seconds
		self.assertEqual(first["total"], self.N)
		self.assertEqual(page_count, -(-self.N // 20))
		self.assertEqual(len(first["rows"]), min(20, self.N))
		self.assertEqual(len(seen), self.N)
		self.assertEqual(len(set(seen)), self.N)  # no repeats, no gaps
		self.assertEqual(set(seen), set(self.orders))
		# Oldest first inside the same state.
		self.assertEqual(seen, sorted(seen, key=lambda n: (frappe.db.get_value("Pick List", n, "creation"), n)))
		started = time.monotonic()
		self._page(page=page_count)
		self.timings["ultima_pagina"] = time.monotonic() - started
		self.assertLess(self.timings["ultima_pagina"], 5)

	def test_2_bulk_completes_every_order_once(self):
		started = time.monotonic()
		preview = self._preview(view="eligible")
		self.timings["vista_previa"] = time.monotonic() - started
		self.assertEqual(preview["summary"]["eligible"], self.N)
		self.assertEqual(preview["summary"]["excluded"], 0)
		billing_before = self._billing_counts()
		frappe.flags.completado_masivo_defer_job = True
		try:
			result = self._confirm(client_request_id=str(uuid.uuid4()))
		finally:
			frappe.flags.completado_masivo_defer_job = False
		batch = result["name"]
		started = time.monotonic()
		token = frappe.db.get_value(service.BATCH, batch, "worker_token")
		with fx.as_user(self.jefe):
			service.run_batch(batch, token)
		self.timings["completado"] = time.monotonic() - started
		doc = frappe.get_doc(service.BATCH, batch)
		self.assertEqual(doc.status, service.STATUS_DONE)
		self.assertEqual((doc.total_selected, doc.completed_count, doc.failed_count, doc.skipped_count), (self.N, self.N, 0, 0))
		docstatus = frappe.get_all("Pick List", filters={"name": ["in", self.orders]}, pluck="docstatus")
		self.assertEqual(set(docstatus), {1})
		for pl in self.orders[:: max(1, self.N // 25)]:
			self.assertEqual(len(_stock_issues(pl)), 1)  # exactly one inventory issue each
		self.assertEqual(self._billing_counts(), billing_before)  # no invoices, no payments
		self.assertIsNone(frappe.db.get_value(service.BATCH, batch, "active_company_lock"))
		# Retrying the same request never runs it twice.
		frappe.flags.completado_masivo_defer_job = True
		try:
			again = self._confirm(client_request_id=doc.client_request_id)
		finally:
			frappe.flags.completado_masivo_defer_job = False
		self.assertTrue(again.get("already_submitted"))
		self.assertEqual(frappe.db.count(service.ITEM, {"completado_masivo": batch}), self.N)


class TestCompletadoMasivoVolume100(_VolumeMixin, IntegrationTestCase):
	N = 100
	PREFIX = "FGV1"


class TestCompletadoMasivoVolume1000(_VolumeMixin, IntegrationTestCase):
	N = 1000
	PREFIX = "FGVM"

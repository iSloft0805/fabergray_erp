# -*- coding: utf-8 -*-
"""Facturación masiva -- volume: 100 and 500 real orders (Bodega -> bulk
invoicing), split across the three issuers and several payment terms, with
timings printed for the report. Slow on purpose; kept apart from the
functional suite."""

import json
import time

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import cint

from fabergray_erp import facturacion_masiva_service as service
from fabergray_erp.api import facturacion_masiva as api
from fabergray_erp.tests import fixtures as fx
from fabergray_erp.tests.test_facturacion_masiva import FacturacionMasivaMixin

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []

ISSUERS = ("integrandoMAS", "ecoluminar", "3CORAZONESCAFES")
TERMS = (("Contado", None), ("Crédito", "2027-01-10"), ("Transferencia", None), ("Efectivo", None))


class TestFacturacionMasivaVolume(FacturacionMasivaMixin, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._setup_world("FGFMV")

	def setUp(self):
		super().setUp()
		frappe.flags.facturacion_masiva_defer_pdf = True
		self.addCleanup(frappe.flags.pop, "facturacion_masiva_defer_pdf", None)

	def _volume(self, n):
		customer = self.world.customer(f"FGFMV Lote {n} {self.world.namespace}")
		t0 = time.monotonic()
		orders = self._orders(n, customer=customer)
		frappe.db.commit()
		t_seed = time.monotonic() - t0
		filters = {"customer": customer.customer_name}
		overrides = {}
		for i, pl in enumerate(orders):
			method, due = TERMS[i % len(TERMS)]
			entry = {"issuer": ISSUERS[i % 3], "payment_method": method}
			if due:
				entry["due_date"] = due
			overrides[pl] = entry
		options = {"issuer": "integrandoMAS", "payment_method": "Contado", "due_mode": "sugerido", "overrides": overrides}
		counts, series = self._counts(), self._series()

		t1 = time.monotonic()
		page = self._as(self.bulk_user, api.get_orders, json.dumps(filters), json.dumps(options), 1, 25)
		t_page = time.monotonic() - t1
		self.assertEqual((page["total"], len(page["rows"]), len(page["all_names"])), (n, 25, n))

		t2 = time.monotonic()
		summary = self._summary(options=options, select_all=1, filters=filters)
		t_summary = time.monotonic() - t2
		self.assertEqual((summary["summary"]["eligible"], summary["summary"]["total"]), (n, 200 * n))

		t3 = time.monotonic()
		result = self._confirm(options=options, select_all=1, filters=filters, summary=summary)
		t_run = time.monotonic() - t3
		self.assertEqual((result["status"], result["invoiced"], result["failed"], result["skipped"]), (service.STATUS_DONE, n, 0, 0))

		# one invoice per order, consecutive and unique per issuer, never mixed
		rows = frappe.get_all(
			"Pick List",
			filters={"name": ["in", orders]},
			fields=["name", "fg_invoicing_status", "fg_invoice_issuer", "fg_invoice_number", "fg_invoice_number_key", "fg_invoice_payment_method"],
		)
		self.assertEqual({r.fg_invoicing_status for r in rows}, {"Facturado"})
		self.assertEqual(len({r.fg_invoice_number_key for r in rows}), n)
		for issuer in ISSUERS:
			numbers = sorted(cint(r.fg_invoice_number) for r in rows if r.fg_invoice_issuer == issuer)
			self.assertEqual(numbers, list(range(series[issuer] + 1, series[issuer] + 1 + len(numbers))), issuer)
		self.assertEqual({r.name: r.fg_invoice_issuer for r in rows}, {pl: overrides[pl]["issuer"] for pl in orders})
		self.assertEqual(frappe.db.count(service.ITEM, {"pick_list": ["in", orders], "result": "Facturado"}), n)
		self.assertEqual(self._counts(), counts)  # no accounting/stock/Cartera/route movement
		print(
			f"\n[facturación masiva {n} pedidos] datos de prueba: {t_seed:.1f}s | "
			f"página de 25 (validación automática): {t_page:.2f}s | "
			f"resumen de confirmación ({n} validados): {t_summary:.2f}s | "
			f"facturación (confirmación + proceso): {t_run:.2f}s ({t_run / n * 1000:.1f} ms/pedido)"
		)

	def test_volume_100(self):
		self._volume(100)

	def test_volume_500(self):
		self._volume(500)

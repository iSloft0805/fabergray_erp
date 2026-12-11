# -*- coding: utf-8 -*-
"""Centro de Control Operativo -- volume (100 real-chain orders; 500 / 1.000
/ 5.000 active orders).

- 100: real chain (Ventas -> Bodega -> Facturación), exact counts.
- 500 / 1.000 / 5.000: the site's own delivered orders are turned back into
  ACTIVE orders (stop Pendiente, some Pendiente de facturación, some with a
  synthetic commitment) INSIDE ONE TRANSACTION THAT IS ALWAYS ROLLED BACK
  -- nothing is committed; no real record is changed. Measures time and the
  number of SQL queries (no N+1), checks there is no silent 500 cap and that
  every order is counted once.

Results are printed (and appended to $FG_CCO_VOLUME_REPORT if set)."""

import os
import time
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from fabergray_erp.operaciones import control_service as cs
from fabergray_erp.tests import fixtures as fx
from fabergray_erp.tests.test_centro_control_operativo import CentroTestMixin

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []

COMPANY = fx.COMPANY
MAX_SECONDS = {500: 4, 1000: 6, 5000: 20}
MAX_QUERIES = 80


def _report(line):
	print(line)
	path = os.environ.get("FG_CCO_VOLUME_REPORT")
	if path:
		with open(path, "a") as fh:
			fh.write(line + "\n")


class _Counter:
	def __init__(self):
		self.n = 0

	def __enter__(self):
		original = frappe.db.sql
		counter = self

		def counted(*a, **kw):
			counter.n += 1
			return original(*a, **kw)

		self._patch = patch.object(frappe.db, "sql", counted)
		self._patch.start()
		return self

	def __exit__(self, *exc):
		self._patch.stop()


class TestCentroControlOperativoVolume(CentroTestMixin, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._setup_centro("FGCCV")

	def test_01_one_hundred_real_orders(self):
		started = time.monotonic()
		no_pl, draft, invoiced = [], [], []
		for i in range(100):
			if i % 4 == 0:
				no_pl.append(self._so(qty=1).name)
			elif i % 4 == 1:
				so = self._so(qty=1)
				self.world.pick_list_for(so, self.wh.name)
				draft.append(so.name)
			else:
				so, _pl = self._facturado_pick_list(qty=1, customer=self.customer)
				invoiced.append(so.name)
		build = time.monotonic() - started
		with _Counter() as q:
			t = time.monotonic()
			data = cs.dashboard(COMPANY, {"customer": self.customer.name}, view="kanban")
			elapsed = time.monotonic() - t
		self.assertEqual(data["total"], 100)
		stages = data["indicators"]["stages"]
		self.assertEqual(stages[cs.STAGE_PENDING_PICKING]["count"], len(no_pl) + len(draft))
		self.assertEqual(stages[cs.STAGE_DISPATCH]["count"], len(invoiced))
		self.assertEqual(data["indicators"]["conditions"]["sin_programar"], 100)
		self.assertEqual(sum(c["count"] for c in data["columns"]), 100)
		table = cs.dashboard(COMPANY, {"customer": self.customer.name}, view="tabla", page=2, page_length=50)
		self.assertEqual(len(table["rows"]), 50)
		self.assertFalse(table["has_more"])
		self.assertLess(q.n, MAX_QUERIES)
		_report(f"VOLUMEN 100 (cadena real): construcción {build:.1f}s · tablero {elapsed:.2f}s · {q.n} consultas SQL · total {data['total']}")

	def _activate(self, n):
		"""Inside the test transaction: n delivered orders become active."""
		pls = frappe.db.sql(
			"""SELECT p.pick_list FROM `tabRecorrido Parada` p
			JOIN `tabPick List` pl ON pl.name = p.pick_list AND pl.company = %s AND pl.docstatus = 1
			WHERE p.status = 'Entregado' GROUP BY p.pick_list HAVING COUNT(*) = 1 ORDER BY p.pick_list LIMIT %s""",
			(COMPANY, n),
			pluck=True,
		)
		if len(pls) < n:
			self.skipTest(f"El sitio solo tiene {len(pls)} pedidos entregados para simular {n}")
		frappe.db.sql("UPDATE `tabRecorrido Parada` SET status = 'Pendiente' WHERE pick_list IN %s", (tuple(pls),))
		invoicing = pls[: n // 5]
		frappe.db.sql("UPDATE `tabPick List` SET fg_invoicing_status = 'Pendiente' WHERE name IN %s", (tuple(invoicing),))
		# Synthetic commitments for a third of the orders (rolled back).
		orders = frappe.db.sql(
			"SELECT DISTINCT sales_order FROM `tabPick List Item` WHERE parent IN %s", (tuple(pls[: n // 3]),), pluck=True
		)
		today = cs.planning_now(cs.settings().zona_horaria).date()
		now = frappe.utils.now_datetime()
		for i, so in enumerate(orders):
			day = today + timedelta(days=(i % 5) - 2)
			frappe.db.sql(
				"""INSERT INTO `tabSeguimiento de Pedido` (name, commercial_name, sales_order, company, prioridad,
				fecha_comprometida_original, fecha_comprometida_vigente, reprogramaciones, incumplido, creation, modified,
				owner, modified_by, docstatus) VALUES (%s, %s, %s, %s, %s, %s, %s, 0, 0, %s, %s, 'Administrator', 'Administrator', 0)""",
				(so, so, so, COMPANY, "Urgente" if i % 10 == 0 else "Normal", day, day, now, now),
			)
		return pls

	def _scenario(self, n):
		frappe.db.commit()  # the class's own setup only; the scenario below is never committed
		try:
			baseline = cs.dashboard(COMPANY, {}, view="tabla", page_length=1)["indicators"]["conditions"]["activos"]
			pls = self._activate(n)
			with _Counter() as q:
				t = time.monotonic()
				kanban = cs.dashboard(COMPANY, {}, view="kanban")
				t_kanban = time.monotonic() - t
			t = time.monotonic()
			last = cs.dashboard(COMPANY, {}, view="tabla", page=(kanban["indicators"]["conditions"]["activos"] // 100) + 1, page_length=100)
			t_table = time.monotonic() - t
			t = time.monotonic()
			late = cs.dashboard(COMPANY, {"condition": "atrasados"}, view="tabla", page_length=100)
			t_filter = time.monotonic() - t
			active = kanban["indicators"]["conditions"]["activos"]
			self.assertGreaterEqual(active, baseline + n - 5)  # amendments/multi-PL may merge a few
			self.assertGreater(active, 500 if n >= 1000 else 0)  # never a silent cap
			stages = kanban["indicators"]["stages"]
			self.assertEqual(sum(v["count"] for k, v in stages.items() if k != cs.STAGE_DELIVERED), active)
			self.assertGreaterEqual(stages[cs.STAGE_INVOICING]["count"], n // 5 - 5)
			self.assertGreater(late["total"], 0)
			self.assertLessEqual(len(last["rows"]), 100)
			self.assertLess(q.n, MAX_QUERIES)
			self.assertLess(t_kanban, MAX_SECONDS[n])
			# The universe really processed (no cache: the service has none;
			# every call re-reads the database).
			processed = cs.load_orders(COMPANY)
			self.assertEqual(sum(1 for o in processed if o["stage"] != cs.STAGE_DELIVERED), active)
			# Only-active universe: deliveries pushed out of the visible window
			# so the time reflects the n active orders alone.
			future = cs.planning_now(cs.settings().zona_horaria) + timedelta(days=60)
			with patch.object(cs, "planning_now", return_value=future), _Counter() as q2:
				t = time.monotonic()
				only = cs.dashboard(COMPANY, {}, view="kanban")
				t_only = time.monotonic() - t
			only_processed = sum(c["count"] for c in only["columns"])
			self.assertEqual(only["indicators"]["conditions"]["entregados"], 0)
			self.assertGreaterEqual(only_processed, n)
			_report(
				f"VOLUMEN {n}: universo procesado {len(processed)} pedidos (activos {active}, entregados en ventana "
				f"{len(processed) - active}) · kanban {t_kanban:.2f}s ({q.n} consultas SQL) · "
				f"última página tabla {t_table:.2f}s · filtro atrasados {t_filter:.2f}s ({late['total']} pedidos) · "
				f"SOLO ACTIVOS: {only_processed} pedidos en {t_only:.2f}s ({q2.n} consultas)"
			)
			return pls
		finally:
			frappe.db.rollback()

	def test_02_five_hundred(self):
		self._scenario(500)

	def test_03_one_thousand(self):
		self._scenario(1000)

	def test_04_five_thousand(self):
		pls = self._scenario(5000)
		# Rolled back: the site's orders are delivered again.
		self.assertEqual(
			frappe.db.count("Recorrido Parada", {"pick_list": ["in", pls[:50]], "status": "Pendiente"}), 0
		)
		self.assertEqual(frappe.db.count("Seguimiento de Pedido"), 0)

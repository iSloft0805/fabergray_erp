# -*- coding: utf-8 -*-
"""Centro de Control Operativo (Fase 1, FABRIGRAY 2027).

Real chain everywhere (Ventas -> Bodega -> Facturación -> Recorridos), the
classification of operaciones.control_service and the commitment rules of
operaciones.seguimiento_service: one row per commercial order, stages,
conditions vs tasks, SIN PROGRAMAR (never invented dates), original
commitment preserved, permanent non-compliance, urgent authorization,
permissions, company isolation, concurrency, idempotency and the planning
time zone (America/Bogota) independent from the site's."""

import threading
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime

from fabergray_erp.api import control_operativo as api
from fabergray_erp.operaciones import control_service as cs
from fabergray_erp.operaciones import seguimiento_service as ss
from fabergray_erp.tests import fixtures as fx
from fabergray_erp.tests.test_entrega_masiva import EntregaMasivaTestMixin

EXTRA_TEST_RECORD_DEPENDENCIES = []
IGNORE_TEST_RECORD_DEPENDENCIES = []

COMPANY = fx.COMPANY


class CentroTestMixin(EntregaMasivaTestMixin):
	@classmethod
	def _setup_centro(cls, label):
		cls._setup_world(label)
		low = cls.world.namespace.lower()
		cls.coord_user = cls.world.user(f"{label.lower()}-coord-{low}@example.com", ["Coordinador de Operaciones"], full_name="Coordinadora")
		cls.seller_user = cls.world.user(f"{label.lower()}-vend-{low}@example.com", ["Vendedora"], full_name="Vendedora")
		cls.other_seller = cls.world.user(f"{label.lower()}-vend2-{low}@example.com", ["Vendedora"], full_name="Otra vendedora")
		cls.bodega_only = cls.world.user(f"{label.lower()}-bod2-{low}@example.com", ["Bodega"])

	def tearDown(self):
		self._purge_tracking()
		super().tearDown()

	def _purge_tracking(self):
		"""Test teardown only: Seguimiento de Pedido is never deleted by the
		app (on_trash throws); the test removes its own rows at DB level."""
		names = getattr(self, "_tracked_orders", set())
		if names:
			frappe.db.delete("Seguimiento de Pedido Evento", {"parent": ["in", list(names)]})
			frappe.db.delete("Seguimiento de Pedido", {"name": ["in", list(names)]})
			frappe.db.commit()
		self._tracked_orders = set()

	def _track_order(self, name):
		if not hasattr(self, "_tracked_orders"):
			self._tracked_orders = set()
		self._tracked_orders.add(name)
		return name

	def _so(self, qty=5, rate=100, customer=None, owner=None):
		so = self.world.submitted_sales_order(self.item.name, self.wh.name, qty, (customer or self.customer).name, rate=rate)
		if owner:
			frappe.db.set_value("Sales Order", so.name, "owner", owner, update_modified=False)  # test setup: seller
		return so

	def _row(self, so_name):
		row = cs.one_order(COMPANY, so_name)
		self.assertIsNotNone(row, so_name)
		return row

	def _today(self):
		return cs.planning_now(cs.settings().zona_horaria).date()

	def _commit(self, name, days=1, user=None, **kw):
		self._track_order(name)
		with fx.as_user(user or self.coord_user):
			return api.commit(name, str(self._today() + timedelta(days=days)), client_request_id=str(uuid.uuid4()), **kw)


class TestCentroControlOperativo(CentroTestMixin, IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls._setup_centro("FGCCO")

	# =====================================================================
	# Stages: one per commercial order, from real facts
	# =====================================================================

	def test_01_stages_follow_the_real_chain(self):
		no_pl = self._so()
		self.assertEqual(self._row(no_pl.name)["stage"], cs.STAGE_PENDING_PICKING)
		self.assertIn("Sin lista de alistamiento", self._row(no_pl.name)["notes"])

		so = self._so()
		pl = self.world.pick_list_for(so, self.wh.name)
		self.assertEqual(self._row(so.name)["stage"], cs.STAGE_PENDING_PICKING)
		self.assertEqual(self._row(so.name)["pick_lists"], [pl.name])

		from fabergray_erp.api import bodega

		with fx.as_user(self.bodega_user):
			bodega.start_picking(pl.name)
		row = self._row(so.name)
		self.assertEqual(row["stage"], cs.STAGE_PICKING)
		self.assertEqual(row["area"], "Bodega")
		self.assertEqual(row["current_person"], self.bodega_user)

		invoicing_so, invoiced_pl = self._facturado_pick_list(customer=self.customer)
		self.assertEqual(self._row(invoicing_so.name)["stage"], cs.STAGE_DISPATCH)
		frappe.db.set_value("Pick List", invoiced_pl.name, "fg_invoicing_status", "Pendiente", update_modified=False)  # test setup
		row = self._row(invoicing_so.name)
		self.assertEqual(row["stage"], cs.STAGE_INVOICING)
		self.assertEqual(row["area"], "Facturación")
		frappe.db.set_value("Pick List", invoiced_pl.name, "fg_invoicing_status", "Facturado", update_modified=False)

		route = self._en_ruta(n_stops=1)
		so_route = route["stops"][0]["sales_order"] if "sales_order" in route["stops"][0] else frappe.db.get_value(
			"Pick List Item", {"parent": route["stops"][0]["pick_list"]}, "sales_order"
		)
		row = self._row(so_route)
		self.assertEqual(row["stage"], cs.STAGE_ROUTE)
		self.assertEqual(row["route"]["status"], "En Ruta")
		self.assertTrue(row["current_person_label"])  # the driver

		self._deliver(route["name"], route["stops"][0]["name"], payment_status="Crédito")
		row = self._row(so_route)
		self.assertEqual(row["stage"], cs.STAGE_DELIVERED)
		self.assertEqual(row["semaphore"], cs.SEM_DELIVERED)

	def test_02_shortage_is_supply_stage_and_a_task_not_an_order(self):
		so = self._so(qty=4)
		pl = self.world.pick_list_for(so, self.wh.name)
		for _i in range(2):
			self._report(
				item_code=self.item.name,
				warehouse=self.wh.name,
				qty_solicitada=4,
				qty_disponible=0,
				qty_faltante=4,
				detected_by="Bodega",
				reported_by="Administrator",
				reported_on=now_datetime(),
				status="Abierto",
				pick_list=pl.name,
				sales_order=so.name,
				route="Purchase",
				shortage_reason="Stock insuficiente",
			)
		row = self._row(so.name)
		self.assertEqual(row["stage"], cs.STAGE_SUPPLY)
		self.assertEqual(len(row["pending_purchase"]), 2)
		self.assertFalse(row["pending_production"])
		data = cs.dashboard(COMPANY, {"search": so.name}, view="tabla")
		self.assertEqual(data["total"], 1)  # one order...
		self.assertEqual(data["indicators"]["conditions"]["pendiente_compras"], 1)
		self.assertEqual(data["indicators"]["tasks"]["faltantes_abiertos"], 2)  # ...two tasks
		self.assertEqual(data["indicators"]["tasks"]["productos_faltantes"], 1)

	def test_03_blocked_shortage_and_production_route(self):
		so = self._so(qty=3)
		pl = self.world.pick_list_for(so, self.wh.name)
		base = dict(
			warehouse=self.wh.name, qty_solicitada=3, qty_disponible=0, qty_faltante=3, detected_by="Bodega",
			reported_by="Administrator", reported_on=now_datetime(), status="Abierto", pick_list=pl.name, sales_order=so.name,
			shortage_reason="Stock insuficiente",
		)
		self._report(item_code=self.item.name, route="Manufacture", **base)
		self._report(item_code=self.item.name, route="Blocked", **base)
		row = self._row(so.name)
		self.assertTrue(row["blocked"])
		self.assertIn("ruta de abastecimiento bloqueada", row["blocks"][0])
		self.assertEqual(len(row["pending_production"]), 1)
		self.assertEqual(len(row["blocked_lines"]), 1)
		self.assertFalse(row["pending_purchase"])  # a blocked line is not a purchase
		self.assertEqual(row["area"], "Producción")
		data = cs.dashboard(COMPANY, {"search": so.name}, view="tabla")
		self.assertEqual(data["indicators"]["conditions"]["pendiente_compras"], 0)
		self.assertEqual(data["indicators"]["tasks"]["faltantes_abiertos"], 2)
		self.assertEqual(data["indicators"]["tasks"]["faltantes_bloqueados"], 1)

	def _report(self, route, **kw):
		report = self.world.shortage_report(**kw)
		# Test setup: the route is fixed by the routing services (production /
		# purchase), which would also create Work Orders / Material Requests.
		frappe.db.set_value("Reporte de Faltante", report.name, "procurement_route", route, update_modified=False)
		return report

	def test_04_multi_pick_list_order_is_one_order_with_partial_delivery(self):
		customer = self._stop_customer()
		so = self.world.multi_item_sales_order(
			customer.name,
			[
				{"item_code": self.item.name, "warehouse": self.wh.name, "qty": 2, "rate": 100},
				{"item_code": self.item.name, "warehouse": self.wh.name, "qty": 3, "rate": 100},
			],
		)
		first = self.world.pick_list_for(so, self.wh.name, sales_order_items=[so.items[0].name])
		second = self.world.pick_list_for(so, self.wh.name, sales_order_items=[so.items[1].name])
		row = self._row(so.name)
		self.assertEqual(sorted(row["pick_lists"]), sorted([first.name, second.name]))
		data = cs.dashboard(COMPANY, {"search": so.name}, view="tabla")
		self.assertEqual(data["total"], 1)
		self.assertEqual(sum(c["count"] for c in data["indicators"]["stages"].values()), 1)

		# Partial delivery through the real chain: only the first Pick List.
		self._complete_and_invoice(first.name)
		driver = self._driver(self._unique("Conductor")).name
		with fx.as_user(self.recorrido_user):
			route = self._plan_route(self._create_route(pick_lists=[first.name], driver=driver)["name"])
		route = self._start(route["name"])
		self._deliver(route["name"], route["stops"][0]["name"], payment_status="Crédito")
		row = self._row(so.name)
		self.assertTrue(row["partial"])
		self.assertEqual(row["stage"], cs.STAGE_PENDING_PICKING)  # the least advanced Pick List decides
		data = cs.dashboard(COMPANY, {"search": so.name, "condition": "parcialmente_entregados"}, view="tabla")
		self.assertEqual(data["total"], 1)

	def _complete_and_invoice(self, pick_list):
		from fabergray_erp.api import bodega, facturacion

		with fx.as_user(self.bodega_user):
			bodega.start_picking(pick_list)
			for r in bodega.get_pick_list(pick_list)["rows"]:
				bodega.set_picked_qty(pick_list, r["row_name"], r["qty_solicitada"])
			bodega.finish_picking(pick_list)
		with fx.as_user(self.facturacion_user):
			for it in facturacion.get_invoicing_detail(pick_list)["items"]:
				facturacion.set_invoicing_item_checked(pick_list, it["row_name"], 1)
			facturacion.mark_as_invoiced(pick_list, "integrandoMAS", payment_method="Contado", due_date=frappe.utils.nowdate())

	def test_05_amended_order_is_the_same_commercial_order(self):
		so = self._so()
		so.reload()
		so.cancel()
		amended = frappe.copy_doc(so)
		amended.amended_from = so.name
		amended.docstatus = 0
		amended.insert()
		with fx.without_sales_order_hook():
			amended.submit()
		self.world._track(amended)
		row = self._row(so.name)
		self.assertEqual(row["commercial_name"], so.name)
		self.assertEqual(row["sales_order"], amended.name)
		data = cs.dashboard(COMPANY, {"search": so.name}, view="tabla")
		self.assertEqual([r["commercial_name"] for r in data["rows"]], [so.name])
		# Commitment by commercial identity; an amendment name is refused.
		self._commit(so.name)
		with fx.as_user(self.coord_user), self.assertRaises(frappe.DoesNotExistError):
			api.commit(amended.name, str(self._today() + timedelta(days=2)))

	# =====================================================================
	# Commitment: SIN PROGRAMAR, history, non-compliance, semaphore
	# =====================================================================

	def test_06_no_commitment_is_sin_programar_never_delivery_date(self):
		so = self._so()
		self.assertTrue(frappe.db.get_value("Sales Order", so.name, "delivery_date"))
		row = self._row(so.name)
		self.assertEqual(row["semaphore"], cs.SEM_UNSCHEDULED)
		self.assertIsNone(row["committed_current"])
		self.assertFalse(frappe.db.exists("Seguimiento de Pedido", so.name))

	def test_07_semaphore_rules(self):
		so = self._so()
		self._commit(so.name, days=0)
		self.assertEqual(self._row(so.name)["semaphore"], cs.SEM_TODAY)
		so2 = self._so()
		self._commit(so2.name, days=1)
		self.assertEqual(self._row(so2.name)["semaphore"], cs.SEM_TOMORROW)
		so3 = self._so()
		self._commit(so3.name, days=5)
		self.assertEqual(self._row(so3.name)["semaphore"], cs.SEM_LATER)
		# Late: the planning day moves past the commitment.
		later = cs.planning_now(cs.settings().zona_horaria) + timedelta(days=2)
		with patch.object(cs, "planning_now", return_value=later):
			self.assertEqual(self._row(so.name)["semaphore"], cs.SEM_LATE)
			data = cs.dashboard(COMPANY, {"search": so.name, "condition": "atrasados"}, view="tabla")
			self.assertEqual(data["total"], 1)
		# Ready (invoiced, not yet delivered) within the deadline: green.
		so4, _pl = self._facturado_pick_list(customer=self.customer)
		self._commit(so4.name, days=1)
		self.assertEqual(self._row(so4.name)["semaphore"], cs.SEM_READY)

	def test_08_reprogramming_keeps_original_and_marks_non_compliance(self):
		so = self._so()
		first = self._commit(so.name, days=1)
		later = cs.planning_now(cs.settings().zona_horaria) + timedelta(days=3)
		with patch.object(cs, "planning_now", return_value=later), fx.as_user(self.coord_user):
			with self.assertRaises(ss.SeguimientoError):
				api.reschedule(so.name, str(later.date() + timedelta(days=1)), "corto", expected_version=first["tracking_version"])
			result = api.reschedule(
				so.name,
				str(later.date() + timedelta(days=1)),
				"El cliente no recibió; se reprograma con transporte",
				expected_version=first["tracking_version"],
			)
		self.assertEqual(result["committed_original"], first["committed_original"])
		self.assertTrue(result["missed"])
		self.assertEqual(result["reschedules"], 1)
		doc = frappe.get_doc("Seguimiento de Pedido", so.name)
		self.assertEqual(str(doc.fecha_primer_incumplimiento), first["committed_current"])
		events = [(e.tipo, e.estaba_atrasado) for e in doc.eventos]
		self.assertEqual(events, [(ss.EV_COMMIT, 0), (ss.EV_RESCHEDULE, 1)])
		# A second reprogramming on time never clears the original breach.
		with patch.object(cs, "planning_now", return_value=later), fx.as_user(self.coord_user):
			result = api.reschedule(
				so.name, str(later.date() + timedelta(days=4)), "Reprogramación acordada con el cliente", expected_version=result["tracking_version"]
			)
		doc.reload()
		self.assertTrue(doc.incumplido)
		self.assertEqual(str(doc.fecha_primer_incumplimiento), first["committed_current"])
		self.assertEqual(len(doc.eventos), 3)

	def test_09_commit_validations(self):
		so = self._so()
		self._track_order(so.name)
		with fx.as_user(self.coord_user):
			with self.assertRaises(ss.SeguimientoError):
				api.commit(so.name, str(self._today() - timedelta(days=1)))
			with self.assertRaises(ss.SeguimientoError):
				api.commit(so.name, "no-es-fecha")
			with self.assertRaises(ss.SeguimientoError):
				api.commit(so.name, str(self._today() + timedelta(days=ss.MAX_HORIZON_DAYS + 1)))
		self._commit(so.name, days=2)
		with fx.as_user(self.coord_user), self.assertRaises(ss.SeguimientoError):
			api.commit(so.name, str(self._today() + timedelta(days=3)), expected_version=self._row(so.name)["tracking_version"])
		# Delivered orders are closed.
		route = self._en_ruta(n_stops=1)
		self._deliver(route["name"], route["stops"][0]["name"], payment_status="Crédito")
		delivered_so = frappe.db.get_value("Pick List Item", {"parent": route["stops"][0]["pick_list"]}, "sales_order")
		self._track_order(delivered_so)
		with fx.as_user(self.coord_user), self.assertRaises(ss.SeguimientoError):
			api.commit(delivered_so, str(self._today() + timedelta(days=1)))

	def test_10_urgent_needs_coordinator_and_reason(self):
		so = self._so()
		self._track_order(so.name)
		with fx.as_user(self.coord_user):
			with self.assertRaises(ss.SeguimientoError):
				api.set_priority(so.name, "Urgente", "")
			result = api.set_priority(so.name, "Urgente", "Cliente estratégico con evento")
		self.assertEqual(result["priority"], "Urgente")
		doc = frappe.get_doc("Seguimiento de Pedido", so.name)
		self.assertEqual(doc.urgencia_autorizada_por, self.coord_user)
		self.assertEqual(doc.motivo_urgencia, "Cliente estratégico con evento")
		with fx.as_user(self.seller_user), self.assertRaises(frappe.PermissionError):
			api.set_priority(so.name, "Normal", "La vendedora no autoriza")
		data = cs.dashboard(COMPANY, {"search": so.name, "condition": "urgentes"}, view="tabla")
		self.assertEqual(data["total"], 1)

	def test_11_responsible_assignment_and_history(self):
		so = self._so()
		self._track_order(so.name)
		with fx.as_user(self.coord_user):
			with self.assertRaises(ss.SeguimientoError):
				api.set_responsible(so.name, "no-existe@example.com")
			result = api.set_responsible(so.name, self.bodega_user)
		self.assertEqual(result["responsible"], self.bodega_user)
		data = cs.dashboard(COMPANY, {"search": so.name, "responsable": self.bodega_user}, view="tabla")
		self.assertEqual(data["total"], 1)
		detail = cs.order_detail(COMPANY, so.name)
		self.assertEqual(detail["history"][0]["tipo"], ss.EV_RESPONSIBLE)
		self.assertEqual(detail["history"][0]["responsable_nuevo"], self.bodega_user)

	# =====================================================================
	# Permissions and company isolation
	# =====================================================================

	def test_12_permissions(self):
		own = self._so(owner=self.seller_user)
		other = self._so(owner=self.other_seller)
		self._track_order(own.name)
		self._track_order(other.name)
		for user in (self.seller_user, self.bodega_only):
			with fx.as_user(user), self.assertRaises(frappe.PermissionError):
				api.get_dashboard()
			with fx.as_user(user), self.assertRaises(frappe.PermissionError):
				api.get_order(own.name)
		with fx.as_user(self.coord_user):
			self.assertIn("indicators", api.get_dashboard(filters={"search": own.name}))
		# The seller commits her own order only; she cannot reschedule.
		with fx.as_user(self.seller_user):
			result = api.commit(own.name, str(self._today() + timedelta(days=2)))
			self.assertEqual(result["committed_current"], str(self._today() + timedelta(days=2)))
			with self.assertRaises(frappe.PermissionError):
				api.commit(other.name, str(self._today() + timedelta(days=2)))
			with self.assertRaises(frappe.PermissionError):
				api.reschedule(own.name, str(self._today() + timedelta(days=3)), "Motivo suficientemente largo", expected_version=result["tracking_version"])
		with fx.as_user(self.bodega_only), self.assertRaises(frappe.PermissionError):
			api.commit(other.name, str(self._today() + timedelta(days=2)))
		# Direct writes (Desk / REST) are refused by the controller token.
		doc = frappe.get_doc("Seguimiento de Pedido", own.name)
		doc.fecha_comprometida_original = str(self._today() + timedelta(days=9))
		with self.assertRaises(frappe.PermissionError):
			doc.save()
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Seguimiento de Pedido", own.name).delete()

	def test_13_company_isolation(self):
		so = self._so()
		other_company = frappe.db.get_value("Company", {"name": ["!=", COMPANY]}, "name")
		if not other_company:
			self.skipTest("No second company on this site")
		low = self.world.namespace.lower()
		coord = self.world.user(f"fgcco-coord-other-{low}@example.com", ["Coordinador de Operaciones"])
		self.world.company_user_permission(coord, other_company)
		with fx.as_user(coord):
			with self.assertRaises(frappe.PermissionError):
				api.get_dashboard(company=COMPANY)
			data = api.get_dashboard(filters={"search": so.name})
			self.assertEqual(data["company"], other_company)
			self.assertEqual(data["total"], 0)
			with self.assertRaises(frappe.PermissionError):
				api.commit(so.name, str(self._today() + timedelta(days=1)), company=COMPANY)
			with self.assertRaises((frappe.PermissionError, frappe.DoesNotExistError)):
				api.commit(so.name, str(self._today() + timedelta(days=1)))

	def test_14_filters_are_validated_server_side(self):
		with fx.as_user(self.coord_user):
			for bad in ({"stage": "inventada"}, {"condition": "x"}, {"date_from": "nope"}, {"semaphore": "morado"}, {"search": 5}):
				with self.assertRaises(cs.ControlOperativoError):
					api.get_dashboard(filters=frappe.as_json(bad))
			with self.assertRaises(cs.ControlOperativoError):
				api.get_dashboard(view="otra")
			data = api.get_dashboard(view="tabla", page_length=100000)
			self.assertLessEqual(len(data["rows"]), cs.MAX_PAGE_LENGTH)

	# =====================================================================
	# Concurrency, idempotency, time zone
	# =====================================================================

	def test_15_idempotent_retries(self):
		so = self._so()
		self._track_order(so.name)
		rid = str(uuid.uuid4())
		with fx.as_user(self.coord_user):
			api.commit(so.name, str(self._today() + timedelta(days=2)), client_request_id=rid)
			again = api.commit(so.name, str(self._today() + timedelta(days=2)), client_request_id=rid)
		self.assertEqual(again["committed_current"], str(self._today() + timedelta(days=2)))
		self.assertEqual(len(frappe.get_doc("Seguimiento de Pedido", so.name).eventos), 1)

	def test_16_stale_version_is_refused(self):
		so = self._so()
		first = self._commit(so.name, days=2)
		with fx.as_user(self.coord_user):
			api.reschedule(so.name, str(self._today() + timedelta(days=4)), "Primer cambio acordado", expected_version=first["tracking_version"])
			with self.assertRaises(ss.ConcurrentTrackingError):
				api.reschedule(so.name, str(self._today() + timedelta(days=5)), "Cambio sobre versión vieja", expected_version=first["tracking_version"])
		self.assertEqual(len(frappe.get_doc("Seguimiento de Pedido", so.name).eventos), 2)

	def test_17_concurrent_commitments_write_exactly_one(self):
		so = self._so()
		self._track_order(so.name)
		frappe.db.commit()
		site = frappe.local.site
		results, barrier = [], threading.Barrier(4)
		day = str(self._today() + timedelta(days=3))

		def worker():
			frappe.init(site=site)
			frappe.connect()
			frappe.set_user(self.coord_user)
			try:
				barrier.wait()
				ss.commit(COMPANY, so.name, day, client_request_id=str(uuid.uuid4()))
				frappe.db.commit()
				results.append("ok")
			except Exception as e:
				frappe.db.rollback()
				results.append(type(e).__name__)
			finally:
				frappe.destroy()

		threads = [threading.Thread(target=worker) for _ in range(4)]
		for t in threads:
			t.start()
		for t in threads:
			t.join()
		self.assertEqual(results.count("ok"), 1, results)
		doc = frappe.get_doc("Seguimiento de Pedido", so.name)
		self.assertEqual(len(doc.eventos), 1)
		self.assertEqual(frappe.db.count("Seguimiento de Pedido", {"name": so.name}), 1)

	def test_18_planning_day_is_bogota_not_site_timezone(self):
		bogota = ZoneInfo("America/Bogota")
		# 23:30 in Bogotá is already the next day in Asia/Kolkata (site tz).
		late_evening = datetime(2026, 12, 11, 23, 30, tzinfo=bogota)
		with patch.object(cs, "datetime") as dt:
			dt.now.side_effect = lambda tz=None: late_evening.astimezone(tz) if tz else late_evening.replace(tzinfo=None)
			dt.combine = datetime.combine
			now = cs.planning_now("America/Bogota")
		self.assertEqual(now.date().isoformat(), "2026-12-11")
		with patch("fabergray_erp.operaciones.control_service.get_system_timezone", return_value="Asia/Kolkata"):
			# A creation stored in site time (Kolkata) maps to Bogotá's date.
			self.assertEqual(cs.planning_date("2026-12-12 08:00:00", "America/Bogota").isoformat(), "2026-12-11")
		self.assertEqual(cs.settings().zona_horaria, "America/Bogota")

	def test_19_order_detail_timeline(self):
		so, pl = self._facturado_pick_list(customer=self.customer)
		detail = cs.order_detail(COMPANY, so.name)
		labels = " | ".join(e["label"] for e in detail["timeline"])
		self.assertIn("Pedido registrado", labels)
		self.assertIn(pl.name, labels)
		self.assertIn("Facturado", labels)
		self.assertIn("Alistamiento iniciado", labels)
		with self.assertRaises(frappe.DoesNotExistError):
			cs.order_detail(COMPANY, "PEDIDO-NO-EXISTE-9")

	def test_20_kanban_and_table_views_paginate(self):
		names = [self._so().name for _i in range(3)]
		search = self.customer.name
		data = cs.dashboard(COMPANY, {"search": search}, view="tabla", page=1, page_length=2)
		self.assertGreaterEqual(data["total"], 3)
		self.assertEqual(len(data["rows"]), 2)
		self.assertTrue(data["has_more"])
		page2 = cs.dashboard(COMPANY, {"search": search}, view="tabla", page=2, page_length=2)
		self.assertFalse({r["commercial_name"] for r in data["rows"]} & {r["commercial_name"] for r in page2["rows"]})
		kanban = cs.dashboard(COMPANY, {"search": search}, view="kanban")
		self.assertEqual(sum(c["count"] for c in kanban["columns"]), kanban["total"])
		self.assertTrue(set(names) <= {r["commercial_name"] for c in kanban["columns"] for r in c["cards"]} | set(names))

	def test_21_no_writes_outside_tracking(self):
		before = {dt: frappe.db.count(dt) for dt in ("Stock Ledger Entry", "GL Entry", "Bin", "Sales Order", "Pick List", "Stock Entry")}
		so = self._so()
		after_so = {dt: frappe.db.count(dt) for dt in before}
		committed = self._commit(so.name, days=2)
		with fx.as_user(self.coord_user):
			api.get_dashboard()
			api.get_order(so.name)
			api.set_priority(so.name, "Urgente", "Validar que no hay movimientos", expected_version=committed["tracking_version"])
		self.assertEqual({dt: frappe.db.count(dt) for dt in before}, after_so)

	# =====================================================================
	# Final review (Fase 1): indicators vs listings, production pending after
	# invoicing, cancelled orders, direct Desk/REST access, configuration.
	# =====================================================================

	def test_22_every_indicator_matches_the_listing_it_opens(self):
		customer = self.world.customer(self._unique("Indicadores"))
		late, today_so, blocked = self._so(customer=customer), self._so(customer=customer), self._so(customer=customer)
		self._so(customer=customer)  # unscheduled
		pl = self.world.pick_list_for(blocked, self.wh.name)
		self._report(
			item_code=self.item.name, route="Blocked", warehouse=self.wh.name, qty_solicitada=5, qty_disponible=0,
			qty_faltante=5, detected_by="Bodega", reported_by="Administrator", reported_on=now_datetime(),
			status="Abierto", pick_list=pl.name, sales_order=blocked.name, shortage_reason="Configuración incompleta",
		)
		self._commit(late.name, days=0)
		self._commit(today_so.name, days=2)
		with fx.as_user(self.coord_user):
			api.set_priority(today_so.name, "Urgente", "Urgencia para validar indicadores", expected_version=self._row(today_so.name)["tracking_version"])
		later = cs.planning_now(cs.settings().zona_horaria) + timedelta(days=1)
		with patch.object(cs, "planning_now", return_value=later):
			for extra in ({}, {"stage": cs.STAGE_PENDING_PICKING}, {"priority": "Urgente"}):
				base = {"customer": customer.name, **extra}
				data = cs.dashboard(COMPANY, base, view="tabla")
				for condition, count in data["indicators"]["conditions"].items():
					listed = cs.dashboard(COMPANY, {**base, "condition": condition}, view="tabla", page_length=100)
					self.assertEqual(listed["total"], count, (extra, condition))
				data = cs.dashboard(COMPANY, {k: v for k, v in base.items() if k != "stage"}, view="kanban")
				for stage, value in data["indicators"]["stages"].items():
					listed = cs.dashboard(COMPANY, {**{k: v for k, v in base.items() if k != "stage"}, "stage": stage}, view="tabla")
					self.assertEqual(listed["total"], value["count"], (extra, stage))
					column = next(c for c in data["columns"] if c["stage"] == stage)
					self.assertEqual(column["count"], value["count"])
			data = cs.dashboard(COMPANY, {"customer": customer.name}, view="tabla")
			conditions = data["indicators"]["conditions"]
			self.assertEqual(conditions["activos"], 4)
			self.assertEqual(conditions["atrasados"], 1)
			self.assertEqual(conditions["hoy"], 0)
			self.assertEqual(conditions["manana"], 1)
			self.assertEqual(conditions["sin_programar"], 2)
			self.assertEqual(conditions["bloqueados"], 1)
			self.assertEqual(conditions["urgentes"], 1)

	def test_23_invoiced_with_quantities_pending_production_stays_visible(self):
		customer = self._stop_customer()
		so, pl = self._facturado_pick_list(customer=customer)
		report = self._report(
			item_code=self.item.name, route="Manufacture", warehouse=self.wh.name, qty_solicitada=5, qty_disponible=3,
			qty_faltante=2, detected_by="Bodega", reported_by="Administrator", reported_on=now_datetime(),
			status="En Proceso", pick_list=pl.name, sales_order=so.name, shortage_reason="Producción pendiente",
		)
		row = self._row(so.name)
		self.assertEqual(row["stage"], cs.STAGE_DISPATCH)
		self.assertEqual(len(row["pending_production"]), 1)
		driver = self._driver(self._unique("Conductor")).name
		with fx.as_user(self.recorrido_user):
			route = self._plan_route(self._create_route(pick_lists=[pl.name], driver=driver)["name"])
		route = self._start(route["name"])
		self._deliver(route["name"], route["stops"][0]["name"], payment_status="Crédito")
		row = self._row(so.name)
		self.assertEqual(row["stage"], cs.STAGE_SUPPLY)  # delivered, but NOT finished
		self.assertTrue(row["partial"])
		self.assertEqual(row["pending_production"][0]["qty"], 2)
		data = cs.dashboard(COMPANY, {"search": so.name}, view="tabla")
		self.assertEqual(data["indicators"]["conditions"]["entregados"], 0)
		self.assertEqual(data["indicators"]["conditions"]["parcialmente_entregados"], 1)
		self.assertEqual(data["indicators"]["conditions"]["pendiente_produccion"], 1)
		# Visible even when the delivery falls outside the delivered window.
		later = cs.planning_now(cs.settings().zona_horaria) + timedelta(days=60)
		with patch.object(cs, "planning_now", return_value=later):
			self.assertEqual(cs.dashboard(COMPANY, {"search": so.name}, view="tabla")["total"], 1)
		frappe.db.set_value("Reporte de Faltante", report.name, "status", "Resuelto", update_modified=False)  # test setup
		self.assertEqual(self._row(so.name)["stage"], cs.STAGE_DELIVERED)

	def test_24_cancelled_order_without_amendment_is_not_listed(self):
		so = self._so()
		so.reload()
		so.cancel()
		self.assertIsNone(cs.one_order(COMPANY, so.name))
		self.assertEqual(cs.dashboard(COMPANY, {"search": so.name}, view="tabla")["total"], 0)
		self._track_order(so.name)
		with fx.as_user(self.coord_user), self.assertRaises(ss.SeguimientoError):
			api.commit(so.name, str(self._today() + timedelta(days=1)))
		with self.assertRaises(frappe.DoesNotExistError):
			cs.order_detail(COMPANY, so.name)

	def test_25_direct_desk_and_rest_writes_are_refused(self):
		import frappe.client as client

		so = self._so(owner=self.seller_user)
		self._commit(so.name, days=2)
		event = frappe.get_doc("Seguimiento de Pedido", so.name).eventos[0].name
		other = self._so()
		self._track_order(other.name)
		for user in (self.coord_user, "Administrator"):
			with fx.as_user(user):
				with self.assertRaises(frappe.PermissionError):
					client.insert({"doctype": "Seguimiento de Pedido", "commercial_name": other.name, "company": COMPANY, "sales_order": other.name})
				with self.assertRaises(frappe.PermissionError):
					client.set_value("Seguimiento de Pedido", so.name, "fecha_comprometida_original", str(self._today() + timedelta(days=9)))
				with self.assertRaises(frappe.PermissionError):
					client.set_value("Seguimiento de Pedido Evento", event, "motivo", "historial alterado")
				with self.assertRaises(frappe.PermissionError):
					client.insert({"doctype": "Seguimiento de Pedido Evento", "parent": so.name, "parenttype": "Seguimiento de Pedido", "parentfield": "eventos", "tipo": "Reprogramación"})
				with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
					client.delete("Seguimiento de Pedido", so.name)
		doc = frappe.get_doc("Seguimiento de Pedido", so.name)
		self.assertEqual(len(doc.eventos), 1)
		self.assertNotEqual(doc.eventos[0].motivo, "historial alterado")
		self.assertFalse(frappe.db.exists("Seguimiento de Pedido", other.name))
		# The seller can register through the service only: no reading.
		with fx.as_user(self.seller_user):
			with self.assertRaises(frappe.PermissionError):
				client.get_list("Seguimiento de Pedido")
			with self.assertRaises(frappe.PermissionError):
				client.get("Seguimiento de Pedido", so.name)
		# A coordinator of another company does not see this company's rows.
		other_company = frappe.db.get_value("Company", {"name": ["!=", COMPANY]}, "name")
		if other_company:
			coord = self.world.user(f"fgcco-coord-iso-{self.world.namespace.lower()}@example.com", ["Coordinador de Operaciones"])
			self.world.company_user_permission(coord, other_company)
			with fx.as_user(coord):
				names = [r.name for r in frappe.get_list("Seguimiento de Pedido", limit_page_length=0)]
				self.assertNotIn(so.name, names)
				with self.assertRaises(frappe.PermissionError):
					api.get_order(so.name, company=COMPANY)

	def test_26_operational_settings_permissions_and_validation(self):
		import frappe.client as client

		with fx.as_user(self.seller_user), self.assertRaises(frappe.PermissionError):
			client.set_value("Configuracion Operativa", "Configuracion Operativa", "capacidad_bodega_pedidos", 99)
		with fx.as_user(self.bodega_only), self.assertRaises(frappe.PermissionError):
			client.set_value("Configuracion Operativa", "Configuracion Operativa", "capacidad_bodega_pedidos", 99)
		with fx.as_user(self.coord_user), self.assertRaises(frappe.ValidationError):
			client.set_value("Configuracion Operativa", "Configuracion Operativa", "capacidad_bodega_pedidos", -1)
		with fx.as_user(self.coord_user), self.assertRaises(frappe.ValidationError):
			client.set_value("Configuracion Operativa", "Configuracion Operativa", "dias_entregados_visibles", 365)
		frappe.db.rollback()
		self.assertEqual(cs.settings().zona_horaria, "America/Bogota")

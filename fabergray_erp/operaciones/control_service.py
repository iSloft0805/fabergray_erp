# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt
"""Centro de Control Operativo -- one row per COMMERCIAL ORDER.

Read-only. Classifies every active order (and the recently delivered ones)
from facts the existing modules already record; nothing here invents a
state, a date or a responsible:

- identity: the root of the Sales Order amendment chain
  (sales_order_naming.root_commercial_name semantics) -- PEDIDO-N-1/-2 are
  the same order; several Pick Lists of one order are one order;
- STAGE (exactly one per order, the least advanced undelivered Pick List):
  Bodega buckets (api.bodega._pick_list_bucket rules), fg_invoicing_status
  (Facturación), Recorrido/Recorrido Parada (Recorridos);
- CONDITIONS (unique orders, may overlap, never added to the stages):
  late/today/tomorrow/later/unscheduled, blocked, pending purchases,
  pending production, partially delivered, invoiced with shortage, urgent,
  new today;
- TASKS (not orders): open shortage reports, lines, units;
- commitment, responsible and priority: Seguimiento de Pedido (only when
  someone committed; otherwise SIN PROGRAMAR -- never a fictitious date).
  Sales Order.delivery_date is NOT a commitment (Ventas fills it with
  today + 7 for ERPNext's own validation).

"Today" is the planning day in Configuracion Operativa.zona_horaria
(America/Bogota), independent of the site's time zone.

Set-based reads only (no query per order). Company isolation is applied
explicitly (raw SQL): permission_conditions._allowed_companies()."""

from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, get_system_timezone, getdate

SETTINGS = "Configuracion Operativa"
DEFAULT_TZ = "America/Bogota"
DEFAULT_DELIVERED_DAYS = 7

# -- stages (one per order) ---------------------------------------------------
STAGE_PENDING_PICKING = "pendiente_alistamiento"
STAGE_PICKING = "en_alistamiento"
STAGE_SUPPLY = "pendiente_abastecimiento"
STAGE_INVOICING = "pendiente_facturacion"
STAGE_DISPATCH = "listo_despacho"
STAGE_ROUTE = "en_recorrido"
STAGE_DELIVERED = "entregado"
STAGES = (
	STAGE_PENDING_PICKING,
	STAGE_PICKING,
	STAGE_SUPPLY,
	STAGE_INVOICING,
	STAGE_DISPATCH,
	STAGE_ROUTE,
	STAGE_DELIVERED,
)
STAGE_RANK = {s: i for i, s in enumerate(STAGES)}
STAGE_LABELS = {
	STAGE_PENDING_PICKING: "Pendiente de alistamiento",
	STAGE_PICKING: "En alistamiento",
	STAGE_SUPPLY: "Pendiente de abastecimiento",
	STAGE_INVOICING: "Pendiente de facturación",
	STAGE_DISPATCH: "Listo para despacho",
	STAGE_ROUTE: "En recorrido",
	STAGE_DELIVERED: "Entregado",
}
STAGE_AREAS = {
	STAGE_PENDING_PICKING: "Bodega",
	STAGE_PICKING: "Bodega",
	STAGE_SUPPLY: "Compras",
	STAGE_INVOICING: "Facturación",
	STAGE_DISPATCH: "Recorridos",
	STAGE_ROUTE: "Recorridos",
	STAGE_DELIVERED: None,
}

# -- semaphore (commitment), independent from blocks --------------------------
SEM_LATE = "rojo"
SEM_TODAY = "naranja"
SEM_TOMORROW = "azul"
SEM_READY = "verde"
SEM_LATER = "gris"
SEM_UNSCHEDULED = "sin_programar"
SEM_DELIVERED = "entregado"
SEMAPHORES = (SEM_LATE, SEM_TODAY, SEM_TOMORROW, SEM_READY, SEM_LATER, SEM_UNSCHEDULED, SEM_DELIVERED)
SEM_RANK = {s: i for i, s in enumerate(SEMAPHORES)}
SEM_LABELS = {
	SEM_LATE: "Atrasado",
	SEM_TODAY: "Comprometido hoy",
	SEM_TOMORROW: "Comprometido mañana",
	SEM_READY: "Listo dentro del plazo",
	SEM_LATER: "Programado después",
	SEM_UNSCHEDULED: "SIN PROGRAMAR",
	SEM_DELIVERED: "Entregado",
}

# -- conditions (unique orders, overlapping) -----------------------------------
CONDITIONS = (
	"activos",
	"nuevos",
	"atrasados",
	"hoy",
	"manana",
	"posteriores",
	"sin_programar",
	"bloqueados",
	"pendiente_compras",
	"pendiente_produccion",
	"parcialmente_entregados",
	"facturado_con_faltantes",
	"urgentes",
	"entregados",
)

OPEN_SHORTAGE = ("Abierto", "En Proceso")
ACTIVE_ROUTE = ("Borrador", "Planificado", "En Ruta")
ROUTE_RUNNING = "En Ruta"
STOP_DELIVERED = "Entregado"
STOP_FAILED = "No Entregado"
INVOICED = "Facturado"
SO_EXCLUDED_STATUSES = ("Closed", "Completed")
GESTION_PRODUCCION = "Enviado a producción"
GESTION_NO_CONSEGUIDO = "No conseguido"
ROUTE_MANUFACTURE = "Manufacture"
ROUTE_BLOCKED = "Blocked"
REASON_CONFIG = "Configuración incompleta"

MAX_PAGE_LENGTH = 100
KANBAN_CARDS = 12


class ControlOperativoError(frappe.ValidationError):
	pass


# ---------------------------------------------------------------------------
# Settings and planning clock
# ---------------------------------------------------------------------------


def settings():
	values = frappe._dict(
		zona_horaria=DEFAULT_TZ,
		dias_entregados_visibles=DEFAULT_DELIVERED_DAYS,
		capacidad_bodega_pedidos=0,
		capacidad_facturacion_pedidos=0,
		capacidad_recorridos_entregas=0,
		capacidad_produccion_ordenes=0,
	)
	if frappe.db.table_exists(SETTINGS):
		for row in frappe.db.sql("SELECT field, value FROM `tabSingles` WHERE doctype = %s", SETTINGS, as_dict=True):
			if row.field in values and row.value not in (None, ""):
				values[row.field] = row.value
	for key in list(values):
		if key != "zona_horaria":
			values[key] = cint(values[key])
	if values.dias_entregados_visibles <= 0:
		values.dias_entregados_visibles = DEFAULT_DELIVERED_DAYS
	try:
		ZoneInfo(values.zona_horaria)
	except Exception:
		values.zona_horaria = DEFAULT_TZ
	return values


def _system_tz():
	return ZoneInfo(get_system_timezone() or "UTC")


def planning_now(tz_name=None):
	"""Aware datetime in the planning time zone."""
	return datetime.now(ZoneInfo(tz_name or settings().zona_horaria))


def to_planning(value, tz_name):
	"""A naive datetime stored in the site's time zone -> aware planning dt."""
	if not value:
		return None
	dt = get_datetime(value)
	if dt.tzinfo is None:
		dt = dt.replace(tzinfo=_system_tz())
	return dt.astimezone(ZoneInfo(tz_name))


def planning_date(value, tz_name):
	dt = to_planning(value, tz_name)
	return dt.date() if dt else None


def _iso(value, tz_name):
	dt = to_planning(value, tz_name)
	return dt.isoformat(timespec="minutes") if dt else None


def _hours_since(value, now_aware, tz_name):
	dt = to_planning(value, tz_name)
	if not dt:
		return None
	return round(max((now_aware - dt).total_seconds(), 0) / 3600.0, 1)


# ---------------------------------------------------------------------------
# Company isolation
# ---------------------------------------------------------------------------


def allowed_company(company=None):
	"""The one company this request operates on (explicit isolation for the
	raw SQL below). System Manager may pick any; others only theirs."""
	from fabergray_erp.permission_conditions import _allowed_companies

	allowed = _allowed_companies()
	if company:
		if not isinstance(company, str) or not frappe.db.exists("Company", company):
			frappe.throw(_("Empresa inválida."), ControlOperativoError)
		if allowed is not None and company not in allowed:
			frappe.throw(_("No tienes acceso a la empresa {0}.").format(company), frappe.PermissionError)
		return company
	if allowed is None:
		from erpnext import get_default_company

		company = get_default_company()
	elif allowed:
		company = allowed[0]
	if not company:
		frappe.throw(_("No hay una empresa configurada para este usuario."), frappe.PermissionError)
	return company


# ---------------------------------------------------------------------------
# Loading (set-based)
# ---------------------------------------------------------------------------


def _in_chunks(values, size=2000):
	values = list(values)
	for i in range(0, len(values), size):
		yield tuple(values[i : i + size])


def _sql_in(query, values, params=None, size=2000):
	"""Runs `query` (with %(names)s) per chunk of `values`, concatenating."""
	out = []
	for chunk in _in_chunks(values, size):
		out.extend(frappe.db.sql(query, {**(params or {}), "names": chunk}, as_dict=True))
	return out


def _root_map(names):
	"""{sales_order: root} walking amended_from (all ancestors loaded)."""
	parent = {}
	pending = set(names)
	while pending:
		rows = _sql_in(
			"SELECT name, amended_from FROM `tabSales Order` WHERE name IN %(names)s", pending
		)
		pending = set()
		for r in rows:
			parent[r.name] = r.amended_from
			if r.amended_from and r.amended_from not in parent:
				pending.add(r.amended_from)
	roots = {}
	for name in names:
		current, seen = name, set()
		while parent.get(current) and current not in seen:
			seen.add(current)
			current = parent[current]
		roots[name] = current
	return roots


def chain_members(roots):
	"""Every Sales Order of the amendment chains of `roots` (forward walk)."""
	members = set(roots)
	frontier = set(roots)
	while frontier:
		children = {r.name for r in _sql_in("SELECT name FROM `tabSales Order` WHERE amended_from IN %(names)s", frontier)}
		frontier = children - members
		members |= children
	return members


def load_orders(company, delivered_days=None, tz_name=None, roots=None):
	"""Every active commercial order of `company` plus the ones delivered in
	the last `delivered_days` planning days, classified. Returns a list of
	dicts (one per order). `roots`: only those commercial orders (any
	delivery date)."""
	conf = settings()
	tz_name = tz_name or conf.zona_horaria
	delivered_days = cint(delivered_days) or conf.dias_entregados_visibles
	now_aware = planning_now(tz_name)
	today = now_aware.date()
	cutoff_local = datetime.combine(today - timedelta(days=delivered_days), datetime.min.time(), ZoneInfo(tz_name))
	cutoff_system = cutoff_local.astimezone(_system_tz()).replace(tzinfo=None)

	if roots is not None:
		so_names = {
			r.name
			for r in _sql_in(
				"SELECT name FROM `tabSales Order` WHERE name IN %(names)s AND company = %(company)s AND docstatus = 1",
				chain_members(roots) if roots else [],
				{"company": company},
			)
		}
		pl_orders = []
		return _load_classified(company, so_names, pl_orders, tz_name, delivered_days, now_aware, today, roots_only=True)

	# 1. Pick Lists in scope: open, or submitted and not delivered, or
	#    delivered inside the window.
	scope_pls = frappe.db.sql(
		"""SELECT pl.name FROM `tabPick List` pl
		WHERE pl.company = %(company)s AND pl.docstatus < 2 AND (
			pl.docstatus = 0
			OR NOT EXISTS (SELECT 1 FROM `tabRecorrido Parada` p WHERE p.pick_list = pl.name AND p.status = %(delivered)s)
			OR EXISTS (SELECT 1 FROM `tabRecorrido Parada` p WHERE p.pick_list = pl.name AND p.status = %(delivered)s
				AND COALESCE(p.delivered_on, p.regularized_on, p.modified) >= %(cutoff)s)
			OR EXISTS (SELECT 1 FROM `tabReporte de Faltante` r WHERE r.pick_list = pl.name AND r.status IN %(open)s))""",
		{"company": company, "delivered": STOP_DELIVERED, "cutoff": cutoff_system, "open": OPEN_SHORTAGE},
		pluck=True,
	)
	pl_orders = _sql_in(
		"""SELECT DISTINCT parent AS pick_list, sales_order FROM `tabPick List Item`
		WHERE parent IN %(names)s AND sales_order IS NOT NULL AND sales_order != ''""",
		scope_pls,
	)
	so_names = {r.sales_order for r in pl_orders}
	# Submitted orders with no live Pick List at all (never silently dropped).
	no_pl = frappe.db.sql(
		"""SELECT so.name FROM `tabSales Order` so
		LEFT JOIN (SELECT DISTINCT pli.sales_order FROM `tabPick List Item` pli
			JOIN `tabPick List` pl ON pl.name = pli.parent AND pl.docstatus < 2
			WHERE pli.sales_order IS NOT NULL) x ON x.sales_order = so.name
		WHERE so.company = %(company)s AND so.docstatus = 1 AND x.sales_order IS NULL
			AND so.status NOT IN %(excluded)s""",
		{"company": company, "excluded": SO_EXCLUDED_STATUSES},
		pluck=True,
	)
	so_names |= set(no_pl)
	return _load_classified(company, so_names, pl_orders, tz_name, delivered_days, now_aware, today)


def _load_classified(company, so_names, pl_orders, tz_name, delivered_days, now_aware, today, roots_only=False):
	if not so_names:
		return []

	roots = _root_map(so_names)
	all_so = set(so_names) | set(roots.values())
	so_rows = {
		r.name: r
		for r in _sql_in(
			"""SELECT name, docstatus, status, customer, customer_name, owner, creation, grand_total,
				transaction_date, company FROM `tabSales Order` WHERE name IN %(names)s""",
			all_so,
		)
	}
	# Every order of the same root (other live amendments too).
	live_by_root = defaultdict(list)
	for name in so_names:
		so = so_rows.get(name)
		if so and so.docstatus == 1 and so.company == company and so.status not in SO_EXCLUDED_STATUSES:
			live_by_root[roots[name]].append(name)
	if not live_by_root:
		return []

	# 2. Every Pick List of those orders (also delivered long ago: partial).
	live_names = {n for names in live_by_root.values() for n in names}
	pl_links = _sql_in(
		"""SELECT DISTINCT pli.parent AS pick_list, pli.sales_order FROM `tabPick List Item` pli
		JOIN `tabPick List` pl ON pl.name = pli.parent AND pl.docstatus < 2
		WHERE pli.sales_order IN %(names)s""",
		live_names,
	)
	pls_by_so = defaultdict(set)
	for r in pl_links:
		pls_by_so[r.sales_order].add(r.pick_list)
	pl_names = {p for s in pls_by_so.values() for p in s}
	pl_rows = {
		r.name: r
		for r in _sql_in(
			"""SELECT name, docstatus, creation, fg_started_by, fg_started_on, fg_invoicing_status,
				fg_invoiced_on, fg_shortage_invoice_authorized FROM `tabPick List` WHERE name IN %(names)s""",
			pl_names,
		)
	}
	shortages = defaultdict(list)
	for r in _sql_in(
		"""SELECT r.name, r.pick_list, r.item_code, r.qty_faltante, r.shortage_reason, r.procurement_route,
			r.status, r.creation, r.resolution_note, g.estado_compra, i.item_name, i.stock_uom
		FROM `tabReporte de Faltante` r
		LEFT JOIN `tabGestion Faltante` g ON g.reporte = r.name
		LEFT JOIN `tabItem` i ON i.name = r.item_code
		WHERE r.pick_list IN %(names)s AND r.status IN %(open)s""",
		pl_names,
		{"open": OPEN_SHORTAGE},
	):
		shortages[r.pick_list].append(r)
	issued_on = {
		r.pick_list: r.created
		for r in _sql_in(
			"""SELECT pick_list, MIN(creation) AS created FROM `tabStock Entry`
			WHERE docstatus = 1 AND pick_list IN %(names)s GROUP BY pick_list""",
			[n for n, r in pl_rows.items() if r.docstatus == 1],
		)
	}
	stops = defaultdict(list)
	for r in _sql_in(
		"""SELECT p.pick_list, p.status, p.delivered_on, p.regularized_on, p.effective_delivery_date,
			p.delivery_issues, p.delivery_note, p.modified, r.name AS route, r.status AS route_status,
			r.driver, r.vehicle, r.started_on, r.route_date
		FROM `tabRecorrido Parada` p JOIN `tabRecorrido` r ON r.name = p.recorrido
		WHERE p.pick_list IN %(names)s""",
		pl_names,
	):
		stops[r.pick_list].append(r)
	drivers = {}
	driver_ids = {s.driver for rows in stops.values() for s in rows if s.driver}
	if driver_ids and frappe.db.table_exists("Driver"):
		drivers = {
			r.name: r.full_name for r in _sql_in("SELECT name, full_name FROM `tabDriver` WHERE name IN %(names)s", driver_ids)
		}
	tracking = {}
	if frappe.db.table_exists("Seguimiento de Pedido"):
		tracking = {
			r.name: r
			for r in _sql_in(
				"""SELECT name, fecha_comprometida_original, fecha_comprometida_vigente, comprometido_por,
					comprometido_en, reprogramaciones, incumplido, fecha_primer_incumplimiento, responsable,
					prioridad, motivo_urgencia, urgencia_autorizada_por, modified
				FROM `tabSeguimiento de Pedido` WHERE name IN %(names)s""",
				live_by_root.keys(),
			)
		}

	ctx = frappe._dict(
		tz=tz_name,
		now=now_aware,
		today=today,
		tomorrow=today + timedelta(days=1),
		cutoff_date=None if roots_only else today - timedelta(days=delivered_days),
	)
	orders = []
	for root, names in live_by_root.items():
		order = _classify(root, names, so_rows, pls_by_so, pl_rows, shortages, issued_on, stops, drivers, tracking.get(root), ctx)
		if order:
			orders.append(order)
	_attach_user_names(orders)
	return orders


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _pick_list_state(pl, shortages, issued_on, stops):
	"""(stage, entry_timestamp, extra) of one Pick List."""
	pl_stops = stops.get(pl.name, [])
	delivered = [s for s in pl_stops if s.status == STOP_DELIVERED]
	if pl.docstatus == 1 and delivered:
		last = max(delivered, key=lambda s: get_datetime(s.delivered_on or s.regularized_on or s.modified))
		return STAGE_DELIVERED, last.delivered_on or last.regularized_on or last.modified, {"stop": last}
	if pl.docstatus == 0:
		if shortages.get(pl.name):
			first = min(get_datetime(r.creation) for r in shortages[pl.name])
			return STAGE_SUPPLY, first, {}
		if pl.fg_started_by:
			return STAGE_PICKING, pl.fg_started_on or pl.creation, {}
		return STAGE_PENDING_PICKING, pl.creation, {}
	if pl.fg_invoicing_status != INVOICED:
		return STAGE_INVOICING, issued_on.get(pl.name), {}
	running = [s for s in pl_stops if s.route_status == ROUTE_RUNNING and s.status == "Pendiente"]
	if running:
		return STAGE_ROUTE, running[0].started_on, {"stop": running[0]}
	planned = [s for s in pl_stops if s.route_status in ACTIVE_ROUTE and s.status == "Pendiente"]
	return STAGE_DISPATCH, pl.fg_invoiced_on, {"stop": planned[0] if planned else None}


def _semaphore(stage, vigente, ctx):
	if stage == STAGE_DELIVERED:
		return SEM_DELIVERED
	if not vigente:
		return SEM_UNSCHEDULED
	if vigente < ctx.today:
		return SEM_LATE
	if stage in (STAGE_DISPATCH, STAGE_ROUTE):
		return SEM_READY
	if vigente == ctx.today:
		return SEM_TODAY
	if vigente == ctx.tomorrow:
		return SEM_TOMORROW
	return SEM_LATER


def _qty(value):
	value = flt(value, 3)
	return int(value) if value == int(value) else value


def _classify(root, names, so_rows, pls_by_so, pl_rows, shortages, issued_on, stops, drivers, track, ctx):
	root_so = so_rows.get(root) or so_rows[names[0]]
	current = max(names, key=lambda n: get_datetime(so_rows[n].creation))
	so = so_rows[current]
	pls = sorted({p for n in names for p in pls_by_so.get(n, ())})
	pl_docs = [pl_rows[p] for p in pls if p in pl_rows]

	states = {pl.name: _pick_list_state(pl, shortages, issued_on, stops) for pl in pl_docs}
	pending_states = {k: v for k, v in states.items() if v[0] != STAGE_DELIVERED}
	notes = []
	if not pl_docs:
		stage, entered = STAGE_PENDING_PICKING, root_so.creation
		notes.append(_("Sin lista de alistamiento"))
	elif pending_states:
		rank = min(STAGE_RANK[s[0]] for s in pending_states.values())
		stage = STAGES[rank]
		entries = [get_datetime(s[1]) for s in pending_states.values() if s[0] == stage and s[1]]
		entered = min(entries) if entries else None
	else:
		stage = STAGE_DELIVERED
		entered = max(get_datetime(s[1]) for s in states.values() if s[1])

	delivered_pls = [k for k, v in states.items() if v[0] == STAGE_DELIVERED]
	partial = bool(delivered_pls) and bool(pending_states)
	open_in_delivered = [r for p in delivered_pls for r in shortages.get(p, [])]
	if stage == STAGE_DELIVERED and open_in_delivered:
		# Delivered, but quantities are still pending (production/purchase):
		# the order is NOT finished -- it stays visible until resolved.
		stage = STAGE_SUPPLY
		partial = True
		entered = min(get_datetime(r.creation) for r in open_in_delivered)
		notes.append(_("Entregado parcialmente: quedan cantidades pendientes de abastecimiento o fabricación"))
	delivered_date = None
	if stage == STAGE_DELIVERED:
		stop = max((states[k][2]["stop"] for k in delivered_pls), key=lambda s: get_datetime(s.delivered_on or s.regularized_on or s.modified))
		delivered_date = getdate(stop.effective_delivery_date) if stop.effective_delivery_date else planning_date(entered, ctx.tz)
		if ctx.cutoff_date and delivered_date and delivered_date < ctx.cutoff_date:
			return None  # delivered before the visible window

	open_shortages = [r for p in pls for r in shortages.get(p, [])]
	purchase, production, blocked_lines, blocks = [], [], [], []
	for r in open_shortages:
		line = {
			"report": r.name,
			"pick_list": r.pick_list,
			"item_code": r.item_code,
			"item_name": r.item_name or r.item_code,
			"qty": _qty(r.qty_faltante),
			"uom": r.stock_uom,
			"reason": r.shortage_reason or None,
			"gestion": r.estado_compra or None,
			"route": r.procurement_route or None,
			"since": _iso(r.creation, ctx.tz),
		}
		is_blocked = r.procurement_route == ROUTE_BLOCKED or r.shortage_reason == REASON_CONFIG
		is_production = r.procurement_route == ROUTE_MANUFACTURE or r.estado_compra == GESTION_PRODUCCION
		# A blocked line is neither a purchase nor a production task until
		# someone unblocks it (its own list; still an open supply task).
		(blocked_lines if is_blocked else production if is_production else purchase).append(line)
		if is_blocked:
			blocks.append(
				_("Faltante bloqueado: {0} ({1} {2}) — {3}").format(
					line["item_code"], line["qty"], line["uom"] or "", r.procurement_route == ROUTE_BLOCKED and _("ruta de abastecimiento bloqueada") or REASON_CONFIG
				)
			)
		elif r.estado_compra == GESTION_NO_CONSEGUIDO:
			blocks.append(_("No conseguido por Compras: {0} ({1} {2})").format(line["item_code"], line["qty"], line["uom"] or ""))
	for p in pls:
		if states.get(p, (None,))[0] == STAGE_DELIVERED:
			continue
		failed = [s for s in stops.get(p, []) if s.status == STOP_FAILED]
		if failed:
			last = max(failed, key=lambda s: get_datetime(s.modified))
			detail = (last.delivery_issues or last.delivery_note or "").strip()
			blocks.append(
				_("Entrega fallida ({0}){1}").format(
					frappe.utils.formatdate(last.route_date) if last.route_date else last.route,
					": " + detail[:200] if detail else "",
				)
			)
	if so.status == "On Hold":
		blocks.append(_("Pedido en espera en ERPNext"))

	invoiced_with_shortage = any(
		pl.docstatus == 0 and pl.fg_invoicing_status == INVOICED for pl in pl_docs
	)

	# Commitment (only Seguimiento de Pedido; never delivery_date).
	vigente = getdate(track.fecha_comprometida_vigente) if track and track.fecha_comprometida_vigente else None
	original = getdate(track.fecha_comprometida_original) if track and track.fecha_comprometida_original else None
	sem = _semaphore(stage, vigente, ctx)
	on_time = None
	if stage == STAGE_DELIVERED and original and delivered_date:
		on_time = delivered_date <= original

	# Current responsible (facts only).
	area = STAGE_AREAS[stage]
	person, person_label = None, None
	stage_pl = None
	if pending_states:
		stage_pl = next((pl_rows[k] for k, v in pending_states.items() if v[0] == stage), None)
	if stage == STAGE_PICKING and stage_pl:
		person = stage_pl.fg_started_by
	elif stage == STAGE_SUPPLY:
		if purchase and production:
			area = "Compras y Producción"
		elif production:
			area = "Producción"
		elif purchase:
			area = "Compras"
		else:
			area = "Bloqueado (por resolver)"
	elif stage in (STAGE_DISPATCH, STAGE_ROUTE) and stage_pl:
		stop = pending_states[stage_pl.name][2].get("stop")
		if stop and stop.driver:
			person_label = drivers.get(stop.driver) or stop.driver
	route = None
	if stage in (STAGE_DISPATCH, STAGE_ROUTE) and stage_pl:
		stop = pending_states[stage_pl.name][2].get("stop")
		if stop:
			route = {"name": stop.route, "status": stop.route_status, "date": str(stop.route_date) if stop.route_date else None, "vehicle": stop.vehicle}

	created_date = planning_date(root_so.creation, ctx.tz)
	return {
		"commercial_name": root,
		"sales_order": current,
		"sales_orders": sorted(names),
		"pick_lists": pls,
		"customer": so.customer,
		"customer_name": so.customer_name or so.customer,
		"vendedora": root_so.owner,
		"created_on": _iso(root_so.creation, ctx.tz),
		"created_date": str(created_date) if created_date else None,
		"value": flt(sum(flt(so_rows[n].grand_total) for n in names if so_rows[n].docstatus == 1), 2),
		"stage": stage,
		"stage_label": _(STAGE_LABELS[stage]),
		"stage_since": _iso(entered, ctx.tz),
		"hours_in_stage": _hours_since(entered, ctx.now, ctx.tz) if entered and stage != STAGE_DELIVERED else None,
		"hours_total": _hours_since(root_so.creation, ctx.now, ctx.tz) if stage != STAGE_DELIVERED else None,
		"area": area,
		"current_person": person,
		"current_person_label": person_label,
		"route": route,
		"notes": notes,
		"semaphore": sem,
		"semaphore_label": _(SEM_LABELS[sem]),
		"committed_original": str(original) if original else None,
		"committed_current": str(vigente) if vigente else None,
		"reschedules": cint(track.reprogramaciones) if track else 0,
		"missed": bool(track and cint(track.incumplido)),
		"delivered_date": str(delivered_date) if delivered_date else None,
		"delivered_on_time": on_time,
		"responsible": track.responsable if track else None,
		"priority": (track.prioridad if track else None) or "Normal",
		"urgent_reason": track.motivo_urgencia if track else None,
		"tracking_version": str(track.modified) if track else None,
		"blocked": bool(blocks),
		"blocks": blocks,
		"pending_purchase": purchase,
		"pending_production": production,
		"blocked_lines": blocked_lines,
		"partial": partial,
		"invoiced_with_shortage": invoiced_with_shortage,
		"is_new": created_date == ctx.today,
	}


def _attach_user_names(orders):
	users = set()
	for o in orders:
		users.update(u for u in (o["vendedora"], o["current_person"], o["responsible"]) if u)
	names = {}
	if users:
		names = {
			r.name: r.full_name or r.name
			for r in _sql_in("SELECT name, full_name FROM `tabUser` WHERE name IN %(names)s", users)
		}
	for o in orders:
		o["vendedora_name"] = names.get(o["vendedora"], o["vendedora"])
		if o["current_person"]:
			o["current_person_label"] = names.get(o["current_person"], o["current_person"])
		o["responsible_name"] = names.get(o["responsible"]) if o["responsible"] else None


# ---------------------------------------------------------------------------
# Conditions, filters, indicators
# ---------------------------------------------------------------------------


def has_condition(o, condition):
	active = o["stage"] != STAGE_DELIVERED
	return {
		"activos": active,
		"nuevos": o["is_new"],
		"atrasados": o["semaphore"] == SEM_LATE,
		"hoy": active and o["_committed_today"],
		"manana": active and o["_committed_tomorrow"],
		"posteriores": active and o["_committed_later"],
		"sin_programar": o["semaphore"] == SEM_UNSCHEDULED,
		"bloqueados": active and o["blocked"],
		"pendiente_compras": bool(o["pending_purchase"]),
		"pendiente_produccion": bool(o["pending_production"]),
		"parcialmente_entregados": o["partial"],
		"facturado_con_faltantes": o["invoiced_with_shortage"],
		"urgentes": active and o["priority"] == "Urgente",
		"entregados": not active,
	}[condition]


def _mark_commitment_days(orders, ctx_today):
	tomorrow = ctx_today + timedelta(days=1)
	for o in orders:
		d = getdate(o["committed_current"]) if o["committed_current"] else None
		o["_committed_today"] = d == ctx_today
		o["_committed_tomorrow"] = d == tomorrow
		o["_committed_later"] = bool(d and d > tomorrow)


FILTER_KEYS = (
	"search",
	"date_from",
	"date_to",
	"customer",
	"vendedora",
	"responsable",
	"stage",
	"priority",
	"semaphore",
	"committed_from",
	"committed_to",
	"condition",
)


def clean_filters(filters):
	if isinstance(filters, str):
		filters = frappe.parse_json(filters) if filters.strip() else {}
	if not isinstance(filters, dict):
		frappe.throw(_("Filtros inválidos."), ControlOperativoError)
	out = frappe._dict()
	for key in FILTER_KEYS:
		value = filters.get(key)
		if value in (None, "", []):
			continue
		if not isinstance(value, str):
			frappe.throw(_("Filtro inválido: {0}").format(key), ControlOperativoError)
		value = value.strip()[:140]
		if key in ("date_from", "date_to", "committed_from", "committed_to"):
			try:
				value = getdate(value)
			except Exception:
				frappe.throw(_("Fecha inválida en el filtro {0}.").format(key), ControlOperativoError)
		if key == "stage" and value not in STAGES:
			frappe.throw(_("Etapa inválida."), ControlOperativoError)
		if key == "semaphore" and value not in SEMAPHORES:
			frappe.throw(_("Semáforo inválido."), ControlOperativoError)
		if key == "condition" and value not in CONDITIONS:
			frappe.throw(_("Indicador inválido."), ControlOperativoError)
		if key == "priority" and value not in ("Normal", "Urgente"):
			frappe.throw(_("Prioridad inválida."), ControlOperativoError)
		out[key] = value
	if out.get("date_from") and out.get("date_to") and out.date_from > out.date_to:
		frappe.throw(_("La fecha «Desde» no puede ser posterior a «Hasta»."), ControlOperativoError)
	return out


def apply_filters(orders, f, include_selectors=True):
	"""Base filters (always) + stage/condition/semaphore selectors."""
	search = (f.get("search") or "").lower()
	out = []
	for o in orders:
		if search and not any(
			search in (v or "").lower()
			for v in [o["commercial_name"], o["customer_name"], o["customer"], o["sales_order"], *o["pick_lists"]]
		):
			continue
		if f.get("date_from") and (not o["created_date"] or getdate(o["created_date"]) < f.date_from):
			continue
		if f.get("date_to") and (not o["created_date"] or getdate(o["created_date"]) > f.date_to):
			continue
		if f.get("customer") and o["customer"] != f.customer:
			continue
		if f.get("vendedora") and o["vendedora"] != f.vendedora:
			continue
		if f.get("responsable") and f.responsable not in (o["responsible"], o["current_person"]):
			continue
		if f.get("priority") and o["priority"] != f.priority:
			continue
		if f.get("committed_from") and (not o["committed_current"] or getdate(o["committed_current"]) < f.committed_from):
			continue
		if f.get("committed_to") and (not o["committed_current"] or getdate(o["committed_current"]) > f.committed_to):
			continue
		if include_selectors:
			if f.get("stage") and o["stage"] != f.stage:
				continue
			if f.get("semaphore") and o["semaphore"] != f.semaphore:
				continue
			if f.get("condition") and not has_condition(o, f.condition):
				continue
		out.append(o)
	return out


def sort_key(o):
	return (
		SEM_RANK[o["semaphore"]],
		0 if o["priority"] == "Urgente" else 1,
		0 if o["blocked"] else 1,
		o["created_on"] or "",
		o["commercial_name"],
	)


def indicators(orders, conf, today, stage_universe=None):
	active = [o for o in orders if o["stage"] != STAGE_DELIVERED]
	counts = {c: 0 for c in CONDITIONS}
	for o in orders:
		for c in CONDITIONS:
			if has_condition(o, c):
				counts[c] += 1
	stages = {s: {"count": 0, "value": 0.0} for s in STAGES}
	for o in orders if stage_universe is None else stage_universe:
		stages[o["stage"]]["count"] += 1
		stages[o["stage"]]["value"] = flt(stages[o["stage"]]["value"] + o["value"], 2)
	shortage_lines = [line for o in active for line in o["pending_purchase"] + o["pending_production"] + o["blocked_lines"]]
	tasks = {
		"faltantes_abiertos": len({line["report"] for line in shortage_lines}),
		"productos_faltantes": len({line["item_code"] for line in shortage_lines}),
		"faltantes_compras": sum(len(o["pending_purchase"]) for o in active),
		"faltantes_produccion": sum(len(o["pending_production"]) for o in active),
		"faltantes_bloqueados": sum(len(o["blocked_lines"]) for o in active),
	}
	due_today = [o for o in active if o["_committed_today"] or o["semaphore"] == SEM_LATE]
	capacity = []
	for key, label, stage_set in (
		("capacidad_bodega_pedidos", _("Bodega"), (STAGE_PENDING_PICKING, STAGE_PICKING, STAGE_SUPPLY)),
		("capacidad_facturacion_pedidos", _("Facturación"), (STAGE_INVOICING,)),
		("capacidad_recorridos_entregas", _("Recorridos"), (STAGE_DISPATCH, STAGE_ROUTE)),
	):
		load = sum(1 for o in due_today if o["stage"] in stage_set)
		cap = cint(conf.get(key))
		capacity.append(
			{
				"area": label,
				"load": load,
				"capacity": cap or None,
				"percent": round(load * 100.0 / cap, 1) if cap else None,
			}
		)
	return {
		"conditions": counts,
		"stages": stages,
		"active_value": flt(sum(o["value"] for o in active), 2),
		"tasks": tasks,
		"capacity": capacity,
	}


def public_row(o):
	return {k: v for k, v in o.items() if not k.startswith("_")}


def dashboard(company, filters, view="kanban", page=1, page_length=50):
	"""Indicators over the filtered universe + the requested view."""
	conf = settings()
	f = clean_filters(filters or {})
	orders = load_orders(company)
	today = planning_now(conf.zona_horaria).date()
	_mark_commitment_days(orders, today)
	base = apply_filters(orders, f, include_selectors=False)
	selected = apply_filters(base, f)
	selected.sort(key=sort_key)
	result = {
		"company": company,
		"timezone": conf.zona_horaria,
		"planning_now": planning_now(conf.zona_horaria).isoformat(timespec="minutes"),
		"today": str(today),
		"filters": {k: str(v) for k, v in f.items()},
		# Every indicator counts exactly what its listing shows: computed
		# with all filters except the one the indicator itself sets.
		"indicators": indicators(
			apply_filters(base, frappe._dict({k: v for k, v in f.items() if k != "condition"})), conf, today,
			stage_universe=apply_filters(base, frappe._dict({k: v for k, v in f.items() if k != "stage"})),
		),
		"total": len(selected),
		"labels": {"stages": {s: _(STAGE_LABELS[s]) for s in STAGES}, "semaphores": {s: _(SEM_LABELS[s]) for s in SEMAPHORES}},
	}
	if view == "kanban":
		columns = []
		for s in STAGES:
			col = [o for o in selected if o["stage"] == s]
			columns.append(
				{
					"stage": s,
					"label": _(STAGE_LABELS[s]),
					"count": len(col),
					"value": flt(sum(o["value"] for o in col), 2),
					"cards": [public_row(o) for o in col[:KANBAN_CARDS]],
				}
			)
		result["columns"] = columns
	else:
		page = max(cint(page), 1)
		page_length = min(max(cint(page_length) or 50, 1), MAX_PAGE_LENGTH)
		start = (page - 1) * page_length
		result.update(
			{
				"rows": [public_row(o) for o in selected[start : start + page_length]],
				"page": page,
				"page_length": page_length,
				"has_more": start + page_length < len(selected),
			}
		)
	result["filter_options"] = {
		"vendedoras": sorted({(o["vendedora"], o["vendedora_name"]) for o in base if o["vendedora"]}, key=lambda x: x[1] or ""),
		"responsables": sorted(
			{(u, n) for o in base for u, n in ((o["responsible"], o["responsible_name"]), (o["current_person"], o["current_person_label"])) if u},
			key=lambda x: x[1] or "",
		),
	}
	return result


def one_order(company, commercial_name):
	"""The classified row of one commercial order (any delivery date), or None."""
	rows = [o for o in load_orders(company, roots=[commercial_name]) if o["commercial_name"] == commercial_name]
	if not rows:
		return None
	today = planning_now(settings().zona_horaria).date()
	_mark_commitment_days(rows, today)
	return rows[0]


def order_detail(company, commercial_name):
	"""One order with its full timeline (read-only facts)."""
	if not commercial_name or not isinstance(commercial_name, str):
		frappe.throw(_("Pedido inválido."), ControlOperativoError)
	orders = [o for o in load_orders(company, roots=[commercial_name]) if o["commercial_name"] == commercial_name]
	if not orders:
		frappe.throw(_("El pedido {0} no existe en esta empresa.").format(commercial_name), frappe.DoesNotExistError)
	o = public_row(orders[0])
	conf = settings()
	tz = conf.zona_horaria
	timeline = [{"at": o["created_on"], "label": _("Pedido registrado"), "by": o["vendedora_name"]}]
	for pl in frappe.get_all(
		"Pick List",
		filters={"name": ["in", o["pick_lists"]] if o["pick_lists"] else ["in", ["__none__"]]},
		fields=["name", "docstatus", "creation", "fg_started_by", "fg_started_on", "fg_invoiced_on", "fg_invoiced_by", "fg_invoice_number"],
	):
		timeline.append({"at": _iso(pl.creation, tz), "label": _("Lista de alistamiento {0} creada").format(pl.name)})
		if pl.fg_started_on:
			timeline.append({"at": _iso(pl.fg_started_on, tz), "label": _("Alistamiento iniciado ({0})").format(pl.name), "by": pl.fg_started_by})
		issued = frappe.db.sql(
			"SELECT name, creation FROM `tabStock Entry` WHERE docstatus = 1 AND pick_list = %s ORDER BY creation LIMIT 1",
			pl.name,
			as_dict=True,
		)
		if issued:
			timeline.append({"at": _iso(issued[0].creation, tz), "label": _("Pedido completado en Bodega ({0})").format(issued[0].name)})
		if pl.fg_invoiced_on:
			timeline.append({"at": _iso(pl.fg_invoiced_on, tz), "label": _("Facturado {0}").format(pl.fg_invoice_number or ""), "by": pl.fg_invoiced_by})
		for r in frappe.get_all(
			"Reporte de Faltante",
			filters={"pick_list": pl.name},
			fields=["name", "creation", "item_code", "qty_faltante", "status", "shortage_reason"],
			order_by="creation asc",
		):
			timeline.append(
				{
					"at": _iso(r.creation, tz),
					"label": _("Faltante {0}: {1} ({2}) — {3}").format(r.name, r.item_code, _qty(r.qty_faltante), r.status),
				}
			)
		for s in frappe.db.sql(
			"""SELECT p.status, p.delivered_on, p.modified, r.name AS route, r.started_on FROM `tabRecorrido Parada` p
			JOIN `tabRecorrido` r ON r.name = p.recorrido WHERE p.pick_list = %s""",
			pl.name,
			as_dict=True,
		):
			if s.started_on:
				timeline.append({"at": _iso(s.started_on, tz), "label": _("Salió en el recorrido {0}").format(s.route)})
			if s.status == STOP_DELIVERED:
				timeline.append({"at": _iso(s.delivered_on or s.modified, tz), "label": _("Entregado ({0})").format(s.route)})
			elif s.status == STOP_FAILED:
				timeline.append({"at": _iso(s.modified, tz), "label": _("Entrega fallida ({0})").format(s.route)})
	timeline.sort(key=lambda e: e["at"] or "")
	history = []
	if frappe.db.exists("Seguimiento de Pedido", commercial_name):
		history = [
			{
				"tipo": e.tipo,
				"fecha_anterior": str(e.fecha_anterior) if e.fecha_anterior else None,
				"fecha_nueva": str(e.fecha_nueva) if e.fecha_nueva else None,
				"motivo": e.motivo,
				"responsable_anterior": e.responsable_anterior,
				"responsable_nuevo": e.responsable_nuevo,
				"estaba_atrasado": cint(e.estaba_atrasado),
				"etapa": e.etapa,
				"usuario": e.usuario,
				"registrado_en": _iso(e.registrado_en, tz),
			}
			for e in frappe.get_all(
				"Seguimiento de Pedido Evento",
				filters={"parent": commercial_name, "parenttype": "Seguimiento de Pedido"},
				fields=["*"],
				order_by="idx asc",
			)
		]
	o["timeline"] = timeline
	o["history"] = history
	return o

# -*- coding: utf-8 -*-
"""fabergray_erp/completado_masivo_service.py -- Bodega: "COMPLETAR PEDIDOS EN
ALISTAMIENTO" (bulk completion of orders whose physical picking is done).

What a bulk completion does to ONE order is exactly what COMPLETAR PEDIDO
does (api.bodega._complete_pick_list()), plus one step agreed with the
business: the Jefe de Bodega's explicit confirmation that every product of
the selected orders was picked and verified physically authorizes the
system to record, on the lines still below the requested quantity, picked
= requested. Nothing else:

- one implementation of lock (Bin rows, then the Pick List) -> re-read ->
  idempotency -> `prepare` -> COMPLETAR guards (shortage reports, the
  quantity-conservation guard of the split-quantities hotfix, "facturación
  con faltantes") -> stock validation -> submit + ONE Material Issue under
  a savepoint. A submitted Pick List is never issued twice: a second
  attempt answers already_completed and is recorded as Omitido;
- "Completar sin inventario" (fulfillment.bodega_settings) is honored
  exactly like the individual COMPLETAR PEDIDO (honor_force_policy=True):
  ON only lifts the Bin.actual_qty refusal, the Material Issue is still
  real, and the order is flagged completed_without_stock everywhere
  (preview, result, history). OFF requires the stock;
- never lifted by the policy nor by the confirmation: an OPEN Reporte de
  Faltante (a resolved one is never inferred from stock on the shelf), a
  quantity/assignment inconsistency (duplicated, lost, unexplained or
  badly converted quantities -- pick_list_guard), an order invoiced or
  authorized to be invoiced with shortages, a Sales Order that is not open,
  a line to fill in a non-picking warehouse, an order nobody started;
- requested quantities and rows are never changed (the hotfix's structure
  guard still applies: only picked_qty and fg_* fields are written);
- no Sales Invoice, Payment Entry or Cartera record is ever created.

`prepare` re-runs the whole classification on the LOCKED, freshly re-read
Pick List: the preview is never trusted. The fill, the note, the submit,
the Material Issue and the batch result of one order are one transaction,
committed on its own; any failure rolls all of it back and the order is
reported Error/Omitido untouched.

Execution: a background job (queue "long") processes the batch one order
per transaction. A per-company unique lock allows a single active batch; a
batch whose worker died (no heartbeat for STALE_AFTER_MINUTES) can be
resumed (only its Pendiente orders) or closed. The worker token guarantees a
resumed batch is never processed by two workers at once. The confirmation
is idempotent per client_request_id (double click, network retry).

Jefe de Bodega and System Manager only (api/completado_masivo.py).
"""

import json
import uuid
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, escape_html, flt, format_datetime, get_datetime, getdate, now_datetime

from erpnext import get_default_company

from fabergray_erp import commercial_lines
from fabergray_erp.fulfillment import bodega_settings, shortage_invoice
from fabergray_erp.fulfillment.pick_list_guard import TOLERANCE
from fabergray_erp.fulfillment.stock_issue_service import IncompleteStockIssueError, InsufficientStockForIssueError
from fabergray_erp.fulfillment import valuation_service
from fabergray_erp.sales_order_naming import root_commercial_name
from fabergray_erp.warehouses import non_picking_warehouses

BATCH = "Completado Masivo Bodega"
ITEM = "Completado Masivo Bodega Pedido"
ROLES = ("Jefe de Bodega", "System Manager")

CONFIRMATION_TEXT = (
	"Confirmo que todos los productos de los pedidos seleccionados fueron recogidos y verificados físicamente."
)

STATUS_QUEUED = "En cola"
STATUS_RUNNING = "En proceso"
STATUS_INTERRUPTED = "Interrumpido"
STATUS_DONE = "Completado"
STATUS_DONE_WITH_ERRORS = "Completado con errores"
STATUS_CLOSED = "Cerrado"
ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_RUNNING, STATUS_INTERRUPTED)

RESULT_PENDING = "Pendiente"
RESULT_COMPLETED = "Completado"
RESULT_SKIPPED = "Omitido"
RESULT_ERROR = "Error"
RESULTS = (RESULT_PENDING, RESULT_COMPLETED, RESULT_SKIPPED, RESULT_ERROR)

#: Heartbeat/counters refreshed every HEARTBEAT_EVERY orders.
HEARTBEAT_EVERY = 10
STALE_AFTER_MINUTES = 10
MAX_RANGE_DAYS = 366
MAX_BATCH_ORDERS = 2000
PREVIEW_CACHE_SECONDS = 300
JOB_TIMEOUT_SECONDS = 4 * 3600

OPEN_REPORT_STATUSES = ("Abierto", "En Proceso")
OPEN_SALES_ORDER_BLOCKED = ("Closed", "On Hold", "Completed", "Cancelled")

#: Exclusion codes, in the order they are checked (the first one found is
#: the reason shown).
EXCLUSION_REASONS = {
	"cancelado": "El Pick List está cancelado",
	"ya_completado": "El pedido ya fue completado",
	"no_iniciado": "El alistamiento no ha sido iniciado",
	"sin_lineas": "El Pick List no tiene líneas para alistar",
	"facturado": "Facturado o autorizado para facturar con faltantes",
	"pedido_no_abierto": "El pedido de venta no está abierto (cerrado, en espera, completado o cancelado)",
	"faltante_pendiente": "Tiene faltantes pendientes",
	"inconsistencia": "Inconsistencia de cantidades o asignaciones",
	"almacen_no_valido": "Tiene líneas por completar en un almacén no válido para alistamiento",
	"inventario_insuficiente": "Inventario insuficiente (la política «Completar sin inventario» está desactivada)",
	"sin_valoracion": "Sin tasa de valoración válida para completarlo sin inventario",
}

_SERVICE_TOKEN = object()
#: Structured detail other paths leave on frappe.local.response; a refused
#: order must not leak it into the worker's or the API's response.
_RESPONSE_SIDE_CHANNELS = ("fg_stock_shortages", "fg_incomplete_stock_issue", "fg_valuation_problems")


class CompletadoMasivoError(frappe.ValidationError):
	pass


class ActiveBatchError(CompletadoMasivoError):
	pass


class BulkCompletionSkip(frappe.ValidationError):
	"""The locked, re-read order is no longer eligible: nothing was written."""

	code = None
	detail = None


def authorize(doc):
	doc.flags.completado_masivo_token = _SERVICE_TOKEN
	return doc


def is_authorized(doc):
	return doc.flags.get("completado_masivo_token") is _SERVICE_TOKEN


# ---------------------------------------------------------------------------
# Access and parameters
# ---------------------------------------------------------------------------


def require_access():
	"""Jefe de Bodega or System Manager, read permission on Pick List, and
	the site's company -- never one sent by a client."""
	from fabergray_erp.api.bodega import _require_login
	from fabergray_erp.permission_conditions import _allowed_companies

	_require_login()
	frappe.only_for(ROLES)
	frappe.has_permission("Pick List", "read", throw=True)
	company = get_default_company()
	allowed = _allowed_companies()
	if not company or (allowed is not None and company not in allowed):
		frappe.throw(_("No tienes acceso a los pedidos de esta empresa."), frappe.PermissionError)
	return company


def _parse_date(value, label):
	if value in (None, ""):
		return None
	try:
		return getdate(value)
	except Exception:
		frappe.throw(_("{0}: fecha inválida.").format(label), CompletadoMasivoError)


def validate_params(date_from, date_to, search):
	date_from = _parse_date(date_from, _("Desde"))
	date_to = _parse_date(date_to, _("Hasta"))
	if date_from and date_to:
		if date_from > date_to:
			frappe.throw(_("La fecha «Desde» no puede ser posterior a «Hasta»."), CompletadoMasivoError)
		if (date_to - date_from).days > MAX_RANGE_DAYS:
			frappe.throw(
				_("El rango no puede superar {0} días.").format(MAX_RANGE_DAYS), CompletadoMasivoError
			)
	search = (search or "").strip()
	from fabergray_erp.api.bodega import QUEUE_SEARCH_MAX_LENGTH

	if len(search) > QUEUE_SEARCH_MAX_LENGTH:
		frappe.throw(
			_("La búsqueda no puede superar {0} caracteres.").format(QUEUE_SEARCH_MAX_LENGTH), CompletadoMasivoError
		)
	return date_from, date_to, search


# ---------------------------------------------------------------------------
# Facts (batched, read-only) and classification
# ---------------------------------------------------------------------------


def candidate_names(company, date_from=None, date_to=None, search=None):
	"""The universe of the bulk completion: DRAFT Pick Lists of the company
	whose picking was started (en alistamiento, with or without shortages),
	that the caller may read (frappe.get_list: Role + User Permissions),
	oldest first. Pendientes (never started) are not part of it."""
	from fabergray_erp.api.bodega import _queue_search_or_filters

	filters = [["docstatus", "=", 0], ["company", "=", company], ["fg_started_by", "is", "set"]]
	if date_from:
		filters.append(["creation", ">=", f"{date_from} 00:00:00"])
	if date_to:
		filters.append(["creation", "<=", f"{date_to} 23:59:59.999999"])
	return frappe.get_list(
		"Pick List",
		filters=filters,
		or_filters=_queue_search_or_filters(search),
		pluck="name",
		order_by="creation asc, name asc",
		limit_page_length=0,
	)


def load_facts(names):
	"""{pick_list: facts} for `names`, in a constant number of queries.
	Plain reads (no locks): the preview never blocks Bodega. The worker
	re-runs this under the Pick List lock (see _prepare())."""
	if not names:
		return {}
	names = list(names)
	headers = {
		h.name: h
		for h in frappe.get_all(
			"Pick List",
			filters={"name": ["in", names]},
			fields=[
				"name",
				"docstatus",
				"company",
				"customer",
				"creation",
				"fg_started_by",
				"fg_started_on",
				"fg_invoicing_status",
				shortage_invoice.FIELD_AUTHORIZED,
			],
		)
	}
	rows_by_parent = defaultdict(list)
	for row in frappe.get_all(
		"Pick List Item",
		filters={"parent": ["in", names], "parenttype": "Pick List"},
		fields=[
			"name",
			"parent",
			"idx",
			"item_code",
			"item_name",
			"warehouse",
			"qty",
			"stock_qty",
			"picked_qty",
			"uom",
			"stock_uom",
			"conversion_factor",
			"sales_order",
			"sales_order_item",
			"delivered_qty",
			"transferred_qty",
		],
		order_by="parent asc, idx asc",
	):
		rows_by_parent[row.parent].append(row)

	row_parent = {row.name: parent for parent, rows in rows_by_parent.items() for row in rows}
	open_reports = defaultdict(set)
	for report in frappe.get_all(
		"Reporte de Faltante",
		filters={"pick_list": ["in", names], "status": ["in", OPEN_REPORT_STATUSES]},
		fields=["name", "pick_list"],
	):
		open_reports[report.pick_list].add(report.name)
	if row_parent:
		for report in frappe.get_all(
			"Reporte de Faltante",
			filters={"pick_list_item": ["in", list(row_parent)], "status": ["in", OPEN_REPORT_STATUSES]},
			fields=["name", "pick_list_item"],
		):
			open_reports[row_parent[report.pick_list_item]].add(report.name)

	sales_orders = {row.sales_order for rows in rows_by_parent.values() for row in rows if row.sales_order}
	so_state = {}
	if sales_orders:
		so_state = {
			so.name: so
			for so in frappe.get_all(
				"Sales Order",
				filters={"name": ["in", list(sales_orders)]},
				fields=["name", "docstatus", "status", "customer_name"],
			)
		}

	line_problems = _line_problems(
		{row.sales_order_item for rows in rows_by_parent.values() for row in rows if row.sales_order_item}
	)

	customers = {h.customer for h in headers.values() if h.customer}
	customer_names = {}
	if customers:
		customer_names = {
			c.name: c.customer_name
			for c in frappe.get_all("Customer", filters={"name": ["in", list(customers)]}, fields=["name", "customer_name"])
		}

	pairs = {(row.item_code, row.warehouse) for rows in rows_by_parent.values() for row in rows}
	stock = {}
	if pairs:
		for b in frappe.get_all(
			"Bin",
			filters={
				"item_code": ["in", sorted({p[0] for p in pairs})],
				"warehouse": ["in", sorted({p[1] for p in pairs if p[1]})],
			},
			fields=["item_code", "warehouse", "actual_qty"],
		):
			stock[(b.item_code, b.warehouse)] = flt(b.actual_qty)

	excluded_warehouses = {}
	facts = {}
	for name in names:
		header = headers.get(name)
		if not header:
			continue
		if header.company not in excluded_warehouses:
			excluded_warehouses[header.company] = non_picking_warehouses(header.company)
		rows = rows_by_parent.get(name, [])
		sales_order = next((row.sales_order for row in rows if row.sales_order), None)
		facts[name] = frappe._dict(
			name=name,
			header=header,
			rows=rows,
			open_reports=sorted(open_reports.get(name, ())),
			sales_orders={row.sales_order: so_state.get(row.sales_order) for row in rows if row.sales_order},
			line_problems=[line_problems[row.sales_order_item] for row in rows if row.sales_order_item in line_problems],
			conversion_problems=_conversion_problems(rows),
			non_picking=excluded_warehouses[header.company],
			stock=stock,
			sales_order=sales_order,
			commercial_name=root_commercial_name(sales_order) if sales_order else None,
			customer_name=customer_names.get(header.customer)
			or (so_state.get(sales_order) or {}).get("customer_name"),
		)
	return facts


def _line_problems(sales_order_items):
	"""{soi: message} for Sales Order lines whose live Pick Lists do not
	claim exactly the demand -- the batched, read-only twin of
	pick_list_guard.line_states() (draft rows claim stock_qty, submitted ones
	picked_qty; a gap is legitimate only if covered by an OPEN shortage report
	whose row still exists). The authoritative guard
	(pick_list_guard.assert_quantities_conserved(), deletion history
	included) still runs under lock inside COMPLETAR PEDIDO."""
	if not sales_order_items:
		return {}
	sois = tuple(sorted(sales_order_items))
	demand = {
		r.name: r
		for r in frappe.db.sql(
			"""SELECT soi.name, soi.item_code, soi.item_name, soi.stock_qty
			FROM `tabSales Order Item` soi WHERE soi.name IN %s""",
			(sois,),
			as_dict=True,
		)
	}
	claims = defaultdict(float)
	for r in frappe.db.sql(
		"""SELECT pli.sales_order_item,
			SUM(CASE WHEN pl.docstatus = 1 THEN pli.picked_qty ELSE pli.stock_qty END) AS claimed
		FROM `tabPick List Item` pli JOIN `tabPick List` pl ON pl.name = pli.parent
		WHERE pli.sales_order_item IN %s AND pli.parenttype = 'Pick List' AND pl.docstatus < 2
		GROUP BY pli.sales_order_item""",
		(sois,),
		as_dict=True,
	):
		claims[r.sales_order_item] = flt(r.claimed)
	coverage = defaultdict(float)
	orphans = defaultdict(list)
	for r in frappe.db.sql(
		"""SELECT r.name, r.sales_order_item, r.pick_list_item, r.qty_faltante,
			EXISTS(SELECT 1 FROM `tabPick List Item` pli JOIN `tabPick List` pl ON pl.name = pli.parent
				WHERE pli.name = r.pick_list_item AND pl.docstatus < 2) AS row_exists
		FROM `tabReporte de Faltante` r
		WHERE r.sales_order_item IN %s AND r.status IN %s""",
		(sois, OPEN_REPORT_STATUSES),
		as_dict=True,
	):
		if r.pick_list_item and not r.row_exists:
			orphans[r.sales_order_item].append(r.name)
		else:
			coverage[r.sales_order_item] += flt(r.qty_faltante)

	problems = {}
	for soi in sois:
		line = demand.get(soi)
		if not line:
			problems[soi] = _("la línea {0} del pedido no existe").format(soi)
			continue
		label = line.item_name or line.item_code
		wanted = flt(line.stock_qty)
		claimed = flt(claims.get(soi), 6)
		if claimed > wanted + TOLERANCE:
			problems[soi] = _("{0}: cantidades duplicadas (pedido {1}, en Pick Lists {2})").format(
				label, _qty(wanted), _qty(claimed)
			)
		elif orphans.get(soi):
			problems[soi] = _("{0}: reporte de faltante sin fila ({1})").format(label, ", ".join(orphans[soi]))
		elif flt(wanted - claimed - coverage.get(soi, 0), 6) > TOLERANCE:
			problems[soi] = _("{0}: faltan {1} unidad(es) frente al pedido sin Pick List ni faltante reportado").format(
				label, _qty(wanted - claimed - coverage.get(soi, 0))
			)
	return problems


def _conversion_problems(rows):
	problems = []
	for row in rows:
		if row.sales_order_item and flt(row.conversion_factor) > 0:
			expected = flt(flt(row.qty) * flt(row.conversion_factor), 6)
			if abs(expected - flt(row.stock_qty)) > 1e-4:
				problems.append(
					_("{0}: conversión inconsistente en la fila #{1}").format(row.item_code, row.idx)
				)
	return problems


def _qty(value):
	return "{0:g}".format(flt(value, 6))


def fill_plan(rows):
	"""The commercial lines whose recorded picked quantity is below the
	requested one: what the confirmation will record. Rows of one Sales
	Order line (an internal 3 + 1 split) are shown as ONE line."""
	plan = []
	for _key, members in commercial_lines.group_rows(rows):
		requested = sum(flt(r.stock_qty) for r in members)
		picked = sum(min(flt(r.picked_qty), flt(r.stock_qty)) for r in members)
		to_fill = flt(requested - picked, 6)
		if to_fill <= TOLERANCE:
			continue
		first = members[0]
		plan.append(
			{
				"item_code": first.item_code,
				"item_name": first.item_name or first.item_code,
				"warehouse": ", ".join(sorted({r.warehouse for r in members if r.warehouse})),
				"uom": first.stock_uom or first.uom,
				"requested_qty": flt(requested, 6),
				"picked_qty": flt(picked, 6),
				"fill_qty": to_fill,
			}
		)
	return plan


def stock_shortages(f):
	"""Item/warehouse pairs whose Bin.actual_qty cannot cover what this
	order will issue once every line is at its requested quantity -- the
	same measure as stock_issue_service.validate_stock_for_issue()."""
	required = defaultdict(float)
	for row in f.rows:
		target = max(flt(row.picked_qty), flt(row.stock_qty))
		pending = flt(target - flt(row.delivered_qty) - flt(row.transferred_qty), 6)
		if pending > 0:
			required[(row.item_code, row.warehouse)] += pending
	out = []
	for (item_code, warehouse), qty in sorted(required.items()):
		available = flt(f.stock.get((item_code, warehouse)), 6)
		if flt(qty, 6) > available + TOLERANCE:
			out.append(
				{
					"item_code": item_code,
					"warehouse": warehouse,
					"required_qty": flt(qty, 6),
					"available_qty": available,
					"shortage_qty": flt(qty - available, 6),
				}
			)
	return out


def classify(f, force_enabled, check_stock=True, valuation_memo=None):
	"""frappe._dict(code, detail, fill, without_stock, shortages,
	valuation_problems). code None = eligible. Same rules for the preview
	and for the locked re-read. A forced order (stock short, policy ON) also
	needs a valid valuation rate for every short item/warehouse, under
	ERPNext's own conditions (fulfillment.valuation_service) -- the same
	check COMPLETAR PEDIDO repeats under lock."""
	result = frappe._dict(code=None, detail=None, fill=[], without_stock=False, shortages=[], valuation_problems=[])
	header = f.header

	def refuse(code, detail=None):
		result.code, result.detail = code, detail
		return result

	if header.docstatus == 2:
		return refuse("cancelado")
	if header.docstatus == 1:
		return refuse("ya_completado")
	if not header.fg_started_by:
		return refuse("no_iniciado")
	if not f.rows:
		return refuse("sin_lineas")
	if header.get("fg_invoicing_status") == shortage_invoice.FACTURADO or cint(
		header.get(shortage_invoice.FIELD_AUTHORIZED)
	):
		return refuse("facturado")
	for so_name, so in f.sales_orders.items():
		if not so or so.docstatus != 1 or so.status in OPEN_SALES_ORDER_BLOCKED:
			return refuse("pedido_no_abierto", so_name)
	if f.open_reports:
		return refuse("faltante_pendiente", ", ".join(f.open_reports))
	problems = list(dict.fromkeys(f.line_problems + f.conversion_problems))
	if problems:
		return refuse("inconsistencia", "; ".join(problems))
	blocked = sorted(
		{
			f"{row.item_code} — {row.warehouse}"
			for row in f.rows
			if row.warehouse in f.non_picking and flt(row.picked_qty) < flt(row.stock_qty) - TOLERANCE
		}
	)
	if blocked:
		return refuse("almacen_no_valido", ", ".join(blocked))

	result.fill = fill_plan(f.rows)
	if check_stock:
		result.shortages = stock_shortages(f)
		if result.shortages:
			if not force_enabled:
				return refuse("inventario_insuficiente", _shortage_text(result.shortages))
			result.without_stock = True
			pairs = [
				{"item_code": s["item_code"], "warehouse": s["warehouse"], "qty": s["shortage_qty"]}
				for s in result.shortages
			]
			problems, _validated = valuation_service.problems_for(
				header.company, pairs, with_suggestions=False, memo=valuation_memo
			)
			if problems:
				for p in problems:
					p["orders"] = [f.commercial_name or f.name]
				result.valuation_problems = problems
				return refuse(
					"sin_valoracion",
					"; ".join(
						"{0} ({1})".format(
							p["item_code"],
							_("REQUIERE AJUSTE DE INVENTARIO") if p["requires_adjustment"] else _("sin costo"),
						)
						for p in problems
					),
				)
	return result


def reason_text(code, detail=None):
	text = _(EXCLUSION_REASONS[code])
	return f"{text}: {detail}" if detail else text


def _shortage_text(shortages):
	return "; ".join(
		_("{0} en {1}: se requieren {2}, hay {3}").format(
			s["item_code"], s["warehouse"], _qty(s["required_qty"]), _qty(s["available_qty"])
		)
		for s in shortages
	)


def preview_row(f, c):
	header = f.header
	return {
		"pick_list": f.name,
		"sales_order": f.sales_order,
		"commercial_name": f.commercial_name,
		"customer": header.customer,
		"customer_name": f.customer_name,
		"creation": str(header.creation),
		"fg_started_by": header.fg_started_by,
		"fg_started_on": str(header.fg_started_on) if header.fg_started_on else None,
		"item_count": len({commercial_lines.group_key(r) for r in f.rows}),
		"eligible": c.code is None,
		"reason_code": c.code,
		"reason": reason_text(c.code, c.detail) if c.code else None,
		"fill": c.fill,
		"fill_units": flt(sum(line["fill_qty"] for line in c.fill), 6),
		"without_stock": bool(c.without_stock),
		"stock_shortages": c.shortages,
		"valuation_problems": c.get("valuation_problems") or [],
	}


def build_preview(company, date_from, date_to, search):
	"""[preview_row] for every order of the universe. Writes nothing."""
	force_enabled = bodega_settings.force_complete_enabled()
	names = candidate_names(company, date_from, date_to, search)
	facts = load_facts(names)
	memo = {}
	return [
		preview_row(facts[name], classify(facts[name], force_enabled, valuation_memo=memo))
		for name in names
		if name in facts
	]


def valuation_required(company, problems):
	"""Products that need a valuation, grouped by product (one cost per
	product, never repeated per order), with the suggestions of each."""
	groups = valuation_service.group_by_item(problems)
	for g in groups:
		first = g["warehouses"][0]["warehouse"] if g["warehouses"] else None
		g["suggestions"] = valuation_service.suggestions(g["item_code"], first, company) if first else []
	return groups


def summarize(rows):
	eligible = [r for r in rows if r["eligible"]]
	return {
		"total": len(rows),
		"eligible": len(eligible),
		"excluded": len(rows) - len(eligible),
		"with_pending_shortages": sum(1 for r in rows if r["reason_code"] == "faltante_pendiente"),
		"without_valuation": sum(1 for r in rows if r["reason_code"] == "sin_valoracion"),
		"inconsistent": sum(1 for r in rows if r["reason_code"] == "inconsistencia"),
		"without_stock": sum(1 for r in eligible if r["without_stock"]),
		"orders_with_fill": sum(1 for r in eligible if r["fill"]),
		"lines_to_fill": sum(len(r["fill"]) for r in eligible),
		"units_to_fill": flt(sum(r["fill_units"] for r in eligible), 6),
		"force_complete_enabled": bool(bodega_settings.force_complete_enabled()),
	}


# ---------------------------------------------------------------------------
# Batch
# ---------------------------------------------------------------------------


def stale_cutoff():
	return add_to_date(now_datetime(), minutes=-STALE_AFTER_MINUTES)


def is_stale(batch):
	if batch.status not in (STATUS_QUEUED, STATUS_RUNNING):
		return False
	last = batch.heartbeat_on or batch.started_on or batch.queued_on or batch.creation
	return bool(last) and get_datetime(last) < stale_cutoff()


def active_batch(company):
	name = frappe.db.get_value(BATCH, {"active_company_lock": company}, "name")
	return frappe.get_doc(BATCH, name) if name else None


def create_batch(company, params, selected, client_request_id):
	"""Inserts the batch (unique active lock per company) and one Pendiente
	result per selected order, then enqueues the job. `selected`:
	[preview_row] already revalidated in this same request. Returns
	(batch, created)."""
	date_from, date_to, search = params
	now = now_datetime()
	batch = frappe.get_doc(
		{
			"doctype": BATCH,
			"company": company,
			"status": STATUS_QUEUED,
			"requested_by": frappe.session.user,
			"physical_confirmed": 1,
			"confirmation_text": CONFIRMATION_TEXT,
			"date_from": date_from,
			"date_to": date_to,
			"search": search or None,
			"force_policy_enabled": 1 if bodega_settings.force_complete_enabled() else 0,
			"total_selected": len(selected),
			"queued_on": now,
			"heartbeat_on": now,
			"client_request_id": client_request_id,
			"active_company_lock": company,
			"worker_token": uuid.uuid4().hex,
		}
	)
	frappe.db.savepoint("cmb_batch_insert")
	try:
		authorize(batch).insert()
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		frappe.db.rollback(save_point="cmb_batch_insert")
		existing = frappe.db.get_value(BATCH, {"client_request_id": client_request_id}, "name")
		if existing:
			return frappe.get_doc(BATCH, existing), False
		running = active_batch(company)
		frappe.throw(
			_("Ya hay un completado masivo activo ({0}). Espera a que termine o reanúdalo si se interrumpió.").format(
				running.name if running else "?"
			),
			ActiveBatchError,
		)

	for row in selected:
		authorize(
			frappe.get_doc(
				{
					"doctype": ITEM,
					"completado_masivo": batch.name,
					"pick_list": row["pick_list"],
					"sales_order": row["sales_order"],
					"commercial_name": row["commercial_name"],
					"customer": row["customer"],
					"customer_name": row["customer_name"],
					"item_count": row["item_count"],
					"preview_fill": json.dumps(row["fill"], ensure_ascii=False),
					"preview_without_stock": 1 if row["without_stock"] else 0,
					"result": RESULT_PENDING,
				}
			)
		).insert()
	enqueue(batch)
	return batch, True


def enqueue(batch):
	batch.db_set("job_id", f"completado_masivo::{batch.name}::{batch.worker_token[:8]}", update_modified=False)
	in_test = bool(frappe.flags.in_test or getattr(frappe, "in_test", False))
	if in_test and frappe.flags.get("completado_masivo_defer_job"):
		# Tests that drive run_batch() by hand (interruption/recovery).
		return
	frappe.enqueue(
		"fabergray_erp.completado_masivo_service.run_batch",
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		job_id=batch.job_id,
		enqueue_after_commit=True,
		now=in_test,
		batch_name=batch.name,
		worker_token=batch.worker_token,
	)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------


def _lock_batch(batch_name):
	return frappe.db.get_value(BATCH, batch_name, ["name", "status", "worker_token"], as_dict=True, for_update=True)


def _owns(row, worker_token, statuses=(STATUS_RUNNING,)):
	return bool(row) and row.worker_token == worker_token and row.status in statuses


def run_batch(batch_name, worker_token):
	"""Background job. One order per transaction. Stops at once if the batch
	was taken over (resume) or closed. An unexpected crash marks the batch
	Interrumpido (resumable); a killed worker leaves it En proceso with a
	stale heartbeat (also resumable)."""
	try:
		_run_batch(batch_name, worker_token)
	except Exception:
		frappe.db.rollback()
		mark_interrupted(batch_name, frappe.get_traceback(), worker_token=worker_token)
		frappe.db.commit()
		frappe.log_error(title=_("Completado masivo {0} interrumpido").format(batch_name))


def _run_batch(batch_name, worker_token):
	row = _lock_batch(batch_name)
	if not _owns(row, worker_token, (STATUS_QUEUED, STATUS_RUNNING)):
		frappe.db.rollback()
		return
	batch = frappe.get_doc(BATCH, batch_name)
	batch.status = STATUS_RUNNING
	batch.started_on = batch.started_on or now_datetime()
	batch.heartbeat_on = now_datetime()
	authorize(batch).save()
	frappe.db.commit()

	processed = 0
	while True:
		pending = frappe.get_all(
			ITEM,
			filters={"completado_masivo": batch_name, "result": RESULT_PENDING},
			pluck="name",
			order_by="name asc",
			limit=HEARTBEAT_EVERY,
		)
		if not pending:
			break
		for item_name in pending:
			row = _lock_batch(batch_name)
			if not _owns(row, worker_token):
				frappe.db.rollback()
				return
			# The batch row is only checked, never held while an order is
			# processed: release it before taking the order's own locks.
			frappe.db.commit()
			process_item_isolated(batch_name, item_name)
			processed += 1
		row = _lock_batch(batch_name)
		if not _owns(row, worker_token):
			frappe.db.rollback()
			return
		_refresh_counters(batch_name, heartbeat=True)
		frappe.db.commit()

	row = _lock_batch(batch_name)
	if not _owns(row, worker_token):
		frappe.db.rollback()
		return
	_finish(batch_name)
	frappe.db.commit()


def process_item_isolated(batch_name, item_name):
	"""One order, one transaction: commit on success; on any refusal or
	failure roll EVERYTHING of that order back (fill, note, submit, Material
	Issue, result) and record the outcome in a fresh transaction. Messages
	and structured error details never leak into the batch."""
	message_log = frappe.local.message_log
	logged = len(message_log)
	try:
		_retrying_on_deadlock(process_item)(batch_name, item_name)
		frappe.db.commit()
	except BulkCompletionSkip as e:
		frappe.db.rollback()
		_record(item_name, RESULT_SKIPPED, reason_text(e.code, e.detail))
	except InsufficientStockForIssueError as e:
		frappe.db.rollback()
		_record(
			item_name,
			RESULT_SKIPPED,
			reason_text("inventario_insuficiente", _shortage_text(getattr(e, "shortages", ()) or ())),
		)
	except valuation_service.MissingValuationRateForForcedIssueError as e:
		frappe.db.rollback()
		problems = list(getattr(e, "problems", ()) or ())
		item_row = frappe.db.get_value(ITEM, item_name, ["commercial_name", "pick_list"], as_dict=True) or {}
		for p in problems:
			p["orders"] = [item_row.get("commercial_name") or item_row.get("pick_list")]
		_record(
			item_name,
			RESULT_ERROR,
			reason_text(
				"sin_valoracion",
				", ".join(sorted({p["item_code"] for p in problems})),
			),
			valuation_problems=valuation_service.problems_json(problems) if problems else None,
		)
	except IncompleteStockIssueError as e:
		frappe.db.rollback()
		_record(
			item_name,
			RESULT_ERROR,
			_("Finalizado sin salida de inventario completa: requiere revisión administrativa. {0}").format(
				_short_error(e)
			),
		)
	except Exception as e:
		frappe.db.rollback()
		_record(item_name, RESULT_ERROR, _short_error(e))
		frappe.log_error(title=_("Completado masivo {0}: error en {1}").format(batch_name, item_name))
	finally:
		del message_log[logged:]
		for key in _RESPONSE_SIDE_CHANNELS:
			frappe.local.response.pop(key, None)


def _record(item_name, result, message, **values):
	item = frappe.get_doc(ITEM, item_name, for_update=True)
	if item.result == RESULT_PENDING:
		_finish_item(item, result, message, **values)
	frappe.db.commit()


def process_item(batch_name, item_name):
	"""The body of one order -- runs inside its own transaction (re-run whole
	on a deadlock). Reuses api.bodega._complete_pick_list(): locks, re-read,
	idempotency, every COMPLETAR guard, stock policy, submit + Material
	Issue under its savepoint."""
	from fabergray_erp.api.bodega import _complete_pick_list

	item = frappe.get_doc(ITEM, item_name, for_update=True)
	if item.result != RESULT_PENDING:
		return
	batch = frappe.get_doc(BATCH, batch_name)
	pick_list = item.pick_list
	frappe.get_doc("Pick List", pick_list).check_permission("read")
	if frappe.db.get_value("Pick List", pick_list, "docstatus") == 2:
		raise _skip("cancelado")

	filled = []  # fresh per attempt

	def prepare(pl):
		filled.extend(_prepare(pl, batch.company))

	outcome = _complete_pick_list(pick_list, prepare=prepare, system_action=True, honor_force_policy=True)
	if outcome["already_completed"]:
		_finish_item(
			item, RESULT_SKIPPED, reason_text("ya_completado"), stock_entry=outcome["stock_entry"]
		)
		return

	without_stock = bool(outcome.get("completed_without_stock"))
	doc = frappe.get_doc("Pick List", pick_list)
	doc.add_comment("Comment", completion_note(batch, filled, without_stock))
	_finish_item(
		item,
		RESULT_COMPLETED,
		_("Completado sin inventario suficiente (política «Completar sin inventario» activa).")
		if without_stock
		else _("Completado."),
		stock_entry=outcome["stock_entry"],
		completed_without_stock=1 if without_stock else 0,
		filled_lines=json.dumps(filled, ensure_ascii=False),
	)


def _skip(code, detail=None):
	exc = BulkCompletionSkip(reason_text(code, detail))
	exc.code, exc.detail = code, detail
	return exc


def _prepare(pl, company):
	"""COMPLETAR PEDIDO's `prepare` hook, on the LOCKED, freshly re-read
	draft: the whole classification again (nothing from the preview is
	trusted), then -- authorized by the physical confirmation -- every line
	below its requested quantity is recorded as picked in full. In memory
	only: nothing is written until the submit inside COMPLETAR's savepoint.
	Returns the filled lines for the note and the batch result."""
	if pl.company != company:
		raise _skip("pedido_no_abierto", _("otra empresa"))
	facts = load_facts([pl.name]).get(pl.name)
	if not facts:
		raise _skip("cancelado")
	# Stock is decided by COMPLETAR PEDIDO itself (policy read fresh, Bin
	# rows already locked): validate_stock_for_issue() or the forced issue.
	c = classify(facts, force_enabled=False, check_stock=False)
	if c.code:
		raise _skip(c.code, c.detail)

	precision = frappe.get_precision("Pick List Item", "picked_qty") or 6
	filled = []
	for row in pl.get("locations") or []:
		requested = flt(row.stock_qty, precision)
		before = flt(row.picked_qty, precision)
		if requested > 0 and before < requested:
			filled.append(
				{
					"item_code": row.item_code,
					"item_name": row.item_name or row.item_code,
					"warehouse": row.warehouse,
					"uom": row.stock_uom or row.uom,
					"requested_qty": requested,
					"picked_before": before,
					"fill_qty": flt(requested - before, precision),
				}
			)
			row.picked_qty = requested
	from fabergray_erp.api.bodega import _lock_manual_picking

	_lock_manual_picking(pl)
	return filled


def completion_note(batch, filled, without_stock):
	"""Permanent note on the Pick List: who, when, the confirmation, and the
	exact quantities recorded administratively."""
	when = format_datetime(now_datetime(), "dd/MM/yyyy HH:mm")
	user = frappe.utils.get_fullname(frappe.session.user) or frappe.session.user
	parts = [
		_("Completado masivo {0} — {1} por {2} ({3}).").format(
			escape_html(batch.name), when, escape_html(user), escape_html(frappe.session.user)
		),
		_("Confirmación de alistamiento físico: «{0}»").format(escape_html(CONFIRMATION_TEXT)),
	]
	if filled:
		lines = "".join(
			"<br>- {0} ({1}) — {2}: alistado {3} → {4} {5} (+{6})".format(
				escape_html(line["item_code"]),
				escape_html(line["item_name"]),
				escape_html(line["warehouse"] or ""),
				_qty(line["picked_before"]),
				_qty(line["requested_qty"]),
				escape_html(line["uom"] or ""),
				_qty(line["fill_qty"]),
			)
			for line in filled
		)
		parts.append(_("Cantidades alistadas registradas administrativamente:{0}").format(lines))
	else:
		parts.append(_("Bodega ya había registrado todas las cantidades; no se registraron cantidades administrativamente."))
	if without_stock:
		parts.append(_("Completado sin inventario suficiente: la política «Completar sin inventario» estaba activa."))
	return "<br>".join(parts)


def _finish_item(item, result, message, **values):
	item.update({"result": result, "message": (message or "")[:1000], "processed_on": now_datetime(), **values})
	authorize(item).save()


def _short_error(e):
	text = frappe.utils.strip_html(str(e) or e.__class__.__name__).strip()
	return (text or e.__class__.__name__)[:400]


def _retrying_on_deadlock(fn):
	from fabergray_erp.api.recorridos import _retrying_on_deadlock as retrying

	return retrying(fn)


def counts_for(batch_name):
	rows = frappe.get_all(
		ITEM,
		filters={"completado_masivo": batch_name},
		fields=["result", "completed_without_stock", {"COUNT": "name", "as": "n"}],
		group_by="result, completed_without_stock",
	)
	counts = {result: 0 for result in RESULTS}
	without_stock = 0
	for r in rows:
		counts[r.result] = counts.get(r.result, 0) + cint(r.n)
		if r.result == RESULT_COMPLETED and cint(r.completed_without_stock):
			without_stock += cint(r.n)
	return counts, without_stock


def _refresh_counters(batch_name, heartbeat=False):
	counts, without_stock = counts_for(batch_name)
	batch = frappe.get_doc(BATCH, batch_name)
	batch.completed_count = counts[RESULT_COMPLETED]
	batch.completed_without_stock_count = without_stock
	batch.skipped_count = counts[RESULT_SKIPPED]
	batch.failed_count = counts[RESULT_ERROR]
	batch.processed_count = counts[RESULT_COMPLETED] + counts[RESULT_SKIPPED] + counts[RESULT_ERROR]
	if heartbeat:
		batch.heartbeat_on = now_datetime()
	authorize(batch).save()
	return batch, counts


def _finish(batch_name):
	batch, counts = _refresh_counters(batch_name)
	if counts[RESULT_PENDING]:
		return batch
	batch.status = STATUS_DONE_WITH_ERRORS if counts[RESULT_ERROR] else STATUS_DONE
	batch.finished_on = now_datetime()
	batch.active_company_lock = None
	authorize(batch).save()
	return batch


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------


def resume(batch_name):
	"""Re-enqueues an interrupted/stale batch with a NEW worker token (the old
	worker, if it ever wakes up, stops before its next order). Only Pendiente
	orders are processed; a committed order is never redone, and an order a
	dead worker had half-processed was rolled back by the database."""
	if not _lock_batch(batch_name):
		frappe.throw(_("El completado masivo no existe."), frappe.DoesNotExistError)
	batch = frappe.get_doc(BATCH, batch_name)
	if not (batch.status == STATUS_INTERRUPTED or is_stale(batch)):
		frappe.throw(
			_("Solo se puede reanudar un completado masivo interrumpido o sin avance reciente."), CompletadoMasivoError
		)
	batch.status = STATUS_QUEUED
	batch.worker_token = uuid.uuid4().hex
	batch.heartbeat_on = now_datetime()
	batch.last_error = _("Reanudado por {0} el {1}.").format(frappe.session.user, now_datetime())
	authorize(batch).save()
	enqueue(batch)
	return batch


def batch_valuation_problems(batch_name):
	"""Every problem recorded on this batch's orders that failed for lack of
	valuation (still Error), re-resolved NOW: a product already resolved by
	a registered cost is reported as resolved."""
	problems = []
	for row in frappe.get_all(
		ITEM,
		filters={"completado_masivo": batch_name, "result": RESULT_ERROR, "valuation_problems": ["is", "set"]},
		fields=["name", "valuation_problems"],
		limit_page_length=0,
	):
		try:
			problems.extend(json.loads(row.valuation_problems) or [])
		except ValueError:
			continue
	return problems


def retry_valuation_failed(batch_name):
	"""Back to Pendiente every order of a FINISHED batch that failed only for
	lack of valuation, and re-enqueue it (same batch, same physical
	confirmation, new worker token). The worker revalidates each order under
	its locks exactly as the first time: nothing is duplicated (COMPLETAR
	PEDIDO is idempotent and a failed order was rolled back whole)."""
	if not _lock_batch(batch_name):
		frappe.throw(_("El completado masivo no existe."), frappe.DoesNotExistError)
	batch = frappe.get_doc(BATCH, batch_name)
	if batch.status != STATUS_DONE_WITH_ERRORS:
		frappe.throw(
			_("Solo se pueden reintentar pedidos de un completado masivo terminado con errores."), CompletadoMasivoError
		)
	names = frappe.get_all(
		ITEM,
		filters={"completado_masivo": batch_name, "result": RESULT_ERROR, "valuation_problems": ["is", "set"]},
		pluck="name",
		limit_page_length=0,
	)
	if not names:
		frappe.throw(_("No hay pedidos bloqueados por valoración para reintentar."), CompletadoMasivoError)
	running = active_batch(batch.company)
	if running and running.name != batch.name:
		frappe.throw(
			_("Ya hay un completado masivo activo ({0}). Espera a que termine.").format(running.name), ActiveBatchError
		)
	batch.status = STATUS_QUEUED
	batch.worker_token = uuid.uuid4().hex
	batch.active_company_lock = batch.company
	batch.heartbeat_on = now_datetime()
	batch.finished_on = None
	batch.last_error = _("Reintento de {0} pedido(s) bloqueados por valoración, por {1} el {2}.").format(
		len(names), frappe.session.user, now_datetime()
	)
	frappe.db.savepoint("cmb_retry_lock")
	try:
		authorize(batch).save()
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		frappe.db.rollback(save_point="cmb_retry_lock")
		frappe.throw(_("Ya hay un completado masivo activo. Espera a que termine."), ActiveBatchError)
	for name in names:
		item = frappe.get_doc(ITEM, name, for_update=True)
		item.update({"result": RESULT_PENDING, "message": _("Reintento tras registrar la valoración."), "processed_on": None, "valuation_problems": None})
		authorize(item).save()
	_refresh_counters(batch_name)
	enqueue(batch)
	return batch


def close(batch_name):
	"""Releases the company lock of an interrupted/stale batch WITHOUT
	processing its pending orders (Omitido "lote cerrado"). Completed
	orders stay completed."""
	if not _lock_batch(batch_name):
		frappe.throw(_("El completado masivo no existe."), frappe.DoesNotExistError)
	batch = frappe.get_doc(BATCH, batch_name)
	if not (batch.status == STATUS_INTERRUPTED or is_stale(batch)):
		frappe.throw(
			_("Solo se puede cerrar un completado masivo interrumpido o sin avance reciente."), CompletadoMasivoError
		)
	batch.worker_token = uuid.uuid4().hex  # any old worker stops
	authorize(batch).save()
	for name in frappe.get_all(
		ITEM, filters={"completado_masivo": batch_name, "result": RESULT_PENDING}, pluck="name", limit_page_length=0
	):
		item = frappe.get_doc(ITEM, name, for_update=True)
		_finish_item(item, RESULT_SKIPPED, _("Lote cerrado sin procesar este pedido."))
	batch, _counts = _refresh_counters(batch_name)
	batch.status = STATUS_CLOSED
	batch.finished_on = now_datetime()
	batch.active_company_lock = None
	authorize(batch).save()
	return batch


def mark_interrupted(batch_name, error, worker_token=None):
	row = _lock_batch(batch_name)
	if not row or (worker_token and row.worker_token != worker_token):
		return
	batch = frappe.get_doc(BATCH, batch_name)
	if batch.status in (STATUS_QUEUED, STATUS_RUNNING):
		batch.status = STATUS_INTERRUPTED
		batch.last_error = (error or "")[:1000]
		authorize(batch).save()

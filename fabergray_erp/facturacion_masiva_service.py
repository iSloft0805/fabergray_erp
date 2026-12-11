# -*- coding: utf-8 -*-
"""fabergray_erp/facturacion_masiva_service.py -- Facturación: FACTURACIÓN MASIVA.

What a bulk invoicing does to ONE order is exactly what FACTURAR does
(api.facturacion._mark_as_invoiced(), the code behind mark_as_invoiced()):
lock + re-read the Pick List, idempotency (AlreadyInvoicedError), issuer
validation, the issuer's own series under its tabSeries row lock
(_next_invoice_number), payment method + due date, quantity conservation,
price freeze, commercial snapshot -- ONE `.save()` with real permissions.
The only difference is the gate: instead of the per-line physical checklist
(which is NOT marked: nobody reviewed the lines one by one), the order passes
the automatic validation below, re-run on the LOCKED Pick List, and the
invoice records it (Pick List.fg_invoicing_validation / fg_invoicing_bulk_batch
+ a comment).

Automatic validation (evaluate()), first failure wins and is shown verbatim:
cancelled / other company / already invoiced / not facturable (picking not
completed nor authorized with shortages) / no lines / lines without or with
several Sales Orders / Sales Order not submitted / quantity inconsistencies
(pick_list_guard) / nothing billable / line without a valid price / the
commercial calculation itself (units, fractions of indivisible units, taxes,
discounts, totals -- the same function the PDF and the snapshot use) / issuer
(required, whitelisted, series configured, never moved once numbered) /
payment method and due date. Billable quantities are those of the existing
rule (api.facturacion.invoice_qty): a product sent to Producción with 0
picked bills 0 -- never raised.

Never: a Sales Invoice, Payment Entry, GL/Stock movement, Cartera obligation
or payment (the obligation is born at delivery, as always); a number reserved
or consumed by the preview; an issuer or previously registered commercial
conditions replaced silently (the per-order values are resolved and shown
before confirming, and the worker skips an order whose registered conditions
changed after the confirmation); a route created or an order marked
delivered. An invoiced, submitted order simply becomes eligible in Recorridos
(its existing rule: submitted AND Facturado).

Execution: background job ("long"), one order per transaction (commit per
order; any failure rolls that order back, others continue). An order can be
in a single ACTIVE batch (unique active_order_lock), so two users never
invoice the same order; idempotent confirmation per client_request_id; a dead
worker (no heartbeat) can be resumed with a new worker token; failed orders
can be retried safely (the locked re-read makes a second invoice impossible).
PDFs are a separate job: a failure never touches the invoices and can be
regenerated; earlier generated files are kept (never deleted).

System Manager and the "Facturación Masiva" role only (api/facturacion_masiva.py).
"""

import hashlib
import io
import json
import uuid
import zipfile
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_days, add_to_date, cint, escape_html, flt, format_datetime, get_datetime, getdate, nowdate, now_datetime

from erpnext import get_default_company

from fabergray_erp.fulfillment import shortage_invoice
from fabergray_erp.invoice_issuers import (
	INVOICE_ISSUER_LABELS,
	INVOICE_ISSUERS,
	format_invoice_number,
	invoice_numbering_configured,
	invoice_print_format,
)

BATCH = "Facturacion Masiva"
ITEM = "Facturacion Masiva Pedido"
ROLE = "Facturación Masiva"
ROLES = ("System Manager", ROLE)

CONFIRMATION_TEXT = (
	"Confirmo los valores, la empresa emisora, la forma de pago y el vencimiento de cada pedido. "
	"Cada pedido se facturará por separado con su propio consecutivo, validado automáticamente "
	"(sin revisión física línea por línea)."
)

STATUS_QUEUED = "En cola"
STATUS_RUNNING = "En proceso"
STATUS_INTERRUPTED = "Interrumpido"
STATUS_DONE = "Completado"
STATUS_DONE_WITH_ERRORS = "Completado con errores"
STATUS_CLOSED = "Cerrado"
FINISHED_STATUSES = (STATUS_DONE, STATUS_DONE_WITH_ERRORS, STATUS_CLOSED)

RESULT_PENDING = "Pendiente"
RESULT_INVOICED = "Facturado"
RESULT_SKIPPED = "Omitido"
RESULT_ERROR = "Error"
RESULTS = (RESULT_PENDING, RESULT_INVOICED, RESULT_SKIPPED, RESULT_ERROR)

PDF_PENDING = "Pendiente"
PDF_RUNNING = "Generando"
PDF_DONE = "Generado"
PDF_DONE_WITH_ERRORS = "Generado con errores"
PDF_ERROR = "Error"

DUE_MODE_SUGGESTED = "sugerido"
DUE_MODE_DAYS = "dias"
DUE_MODE_DATE = "fecha"
DUE_MODES = (DUE_MODE_SUGGESTED, DUE_MODE_DAYS, DUE_MODE_DATE)

STATE_COMPLETE = "completo"
STATE_PARTIAL = "parcial"
STATE_SHORTAGE = "faltantes"
STATES = {
	STATE_COMPLETE: "Completamente alistado",
	STATE_PARTIAL: "Completado con cantidades pendientes",
	STATE_SHORTAGE: "Autorizado con faltantes",
}
ISSUER_NONE = "__sin_asignar__"

HEARTBEAT_EVERY = 10
STALE_AFTER_MINUTES = 10
MAX_RANGE_DAYS = 366
MAX_BATCH_ORDERS = 2000
JOB_TIMEOUT_SECONDS = 4 * 3600
PDF_JOB_TIMEOUT_SECONDS = 2 * 3600
SEARCH_MAX_LENGTH = 140

#: Exclusion codes (the first one found is the reason shown).
EXCLUSION_REASONS = {
	"cancelado": "El Pick List está cancelado",
	"otra_empresa": "El pedido pertenece a otra empresa",
	"ya_facturado": "El pedido ya fue facturado",
	"no_listo": "El alistamiento no está completo en Bodega ni autorizado para facturar con faltantes",
	"sin_lineas": "El Pick List no tiene líneas",
	"sin_pedido": "Tiene líneas sin Orden de Venta asociada",
	"multi_pedido": "Está asociado a más de una Orden de Venta",
	"pedido_no_vigente": "La Orden de Venta no está vigente",
	"inconsistencia": "Inconsistencia de productos, cantidades o unidades",
	"sin_cantidades": "No tiene cantidades facturables (nada alistado)",
	"precio": "Productos sin precio válido",
	"calculo": "El cálculo comercial de la factura no es válido",
	"sin_empresa": "Falta la empresa emisora",
	"empresa": "Empresa emisora no válida",
	"empresa_bloqueada": "La factura ya tiene número de otra empresa emisora",
	"condiciones": "Forma de pago o vencimiento no válidos",
	"en_otro_lote": "Está en otra facturación masiva en curso",
	"condiciones_cambiaron": "La empresa o las condiciones registradas cambiaron después de la confirmación",
}

_SERVICE_TOKEN = object()


class FacturacionMasivaError(frappe.ValidationError):
	pass


class BulkInvoiceSkip(frappe.ValidationError):
	"""The order is not eligible: nothing was written."""

	code = None
	detail = None


def authorize(doc):
	doc.flags.facturacion_masiva_token = _SERVICE_TOKEN
	return doc


def is_authorized(doc):
	return doc.flags.get("facturacion_masiva_token") is _SERVICE_TOKEN


def assert_bulk_context(automatic):
	"""api.facturacion._mark_as_invoiced(): the automatic gate only opens with
	this service's private token (a client can never produce it)."""
	if (
		not isinstance(automatic, dict)
		or automatic.get("token") is not _SERVICE_TOKEN
		or not automatic.get("batch")
		or not callable(automatic.get("validate"))
	):
		frappe.throw(_("Validación automática no autorizada."), frappe.PermissionError)


def _skip(code, detail=None):
	exc = BulkInvoiceSkip(reason_text(code, detail))
	exc.code, exc.detail = code, detail
	return exc


def reason_text(code, detail=None):
	text = _(EXCLUSION_REASONS[code])
	return f"{text}: {detail}" if detail else text


def issuer_label(issuer):
	return INVOICE_ISSUER_LABELS.get(issuer, issuer) if issuer else None


def _plain(e):
	text = frappe.utils.strip_html(str(e) or e.__class__.__name__).strip()
	return (text or e.__class__.__name__)[:400]


# ---------------------------------------------------------------------------
# Access and parameters
# ---------------------------------------------------------------------------


def can_use(user=None):
	return bool(set(frappe.get_roles(user or frappe.session.user)) & set(ROLES))


def require_access():
	"""System Manager or the "Facturación Masiva" role, write permission on
	Pick List (the same grant FACTURAR uses), and the site's company."""
	from fabergray_erp.api.facturacion import _require_login
	from fabergray_erp.permission_conditions import _allowed_companies

	_require_login()
	frappe.only_for(ROLES)
	frappe.has_permission("Pick List", "write", throw=True)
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
		frappe.throw(_("{0}: fecha inválida.").format(label), FacturacionMasivaError)


def _clean_text(value, label):
	value = value.strip() if isinstance(value, str) else ""
	if len(value) > SEARCH_MAX_LENGTH:
		frappe.throw(_("{0}: máximo {1} caracteres.").format(label, SEARCH_MAX_LENGTH), FacturacionMasivaError)
	return value


def _parse_json_dict(value, label):
	if value in (None, ""):
		return {}
	if isinstance(value, str):
		try:
			value = json.loads(value)
		except ValueError:
			frappe.throw(_("{0}: valor inválido.").format(label), FacturacionMasivaError)
	if not isinstance(value, dict):
		frappe.throw(_("{0}: valor inválido.").format(label), FacturacionMasivaError)
	return value


def strict_bool(value):
	if value in (None, "", 0, "0", False, "false", "False"):
		return False
	if value in (1, "1", True, "true", "True"):
		return True
	frappe.throw(_("Valor inválido."), FacturacionMasivaError)


def parse_filters(raw):
	"""{date_from, date_to, customer, order, pick_list, issuer, state}."""
	raw = _parse_json_dict(raw, _("Filtros"))
	date_from = _parse_date(raw.get("date_from"), _("Desde"))
	date_to = _parse_date(raw.get("date_to"), _("Hasta"))
	if date_from and date_to:
		if date_from > date_to:
			frappe.throw(_("La fecha «Desde» no puede ser posterior a «Hasta»."), FacturacionMasivaError)
		if (date_to - date_from).days > MAX_RANGE_DAYS:
			frappe.throw(_("El rango no puede superar {0} días.").format(MAX_RANGE_DAYS), FacturacionMasivaError)
	issuer = raw.get("issuer") or ""
	if issuer and issuer != ISSUER_NONE and issuer not in INVOICE_ISSUERS:
		frappe.throw(_("Empresa emisora inválida."), FacturacionMasivaError)
	state = raw.get("state") or ""
	if state and state not in STATES:
		frappe.throw(_("Estado de alistamiento inválido."), FacturacionMasivaError)
	return frappe._dict(
		date_from=str(date_from) if date_from else None,
		date_to=str(date_to) if date_to else None,
		customer=_clean_text(raw.get("customer"), _("Cliente")),
		order=_clean_text(raw.get("order"), _("Pedido")),
		pick_list=_clean_text(raw.get("pick_list"), _("Pick List")),
		issuer=issuer,
		state=state,
	)


def parse_options(raw):
	"""General values for every selected order + per-order overrides.

	{issuer, payment_method, due_mode (sugerido|dias|fecha), due_days,
	 due_date, replace_issuer, replace_terms,
	 overrides: {pick_list: {issuer?, payment_method?, due_date?}}}

	Only the shape is checked here; every value is validated per order by
	evaluate() with FACTURAR's own validators."""
	from fabergray_erp.api.facturacion import INVOICE_DUE_QUICK_DAYS

	raw = _parse_json_dict(raw, _("Opciones"))
	due_mode = raw.get("due_mode") or DUE_MODE_SUGGESTED
	if due_mode not in DUE_MODES:
		frappe.throw(_("Modo de vencimiento inválido."), FacturacionMasivaError)
	due_days = cint(raw.get("due_days")) if raw.get("due_days") not in (None, "") else None
	if due_mode == DUE_MODE_DAYS and due_days not in INVOICE_DUE_QUICK_DAYS:
		frappe.throw(_("Plazo inválido."), FacturacionMasivaError)
	overrides = {}
	for name, value in _parse_json_dict(raw.get("overrides"), _("Ajustes individuales")).items():
		if not isinstance(name, str) or not isinstance(value, dict):
			frappe.throw(_("Ajustes individuales inválidos."), FacturacionMasivaError)
		clean = {k: value.get(k) for k in ("issuer", "payment_method", "due_date") if value.get(k)}
		if any(not isinstance(v, str) or len(v) > 40 for v in clean.values()):
			frappe.throw(_("Ajustes individuales inválidos."), FacturacionMasivaError)
		if clean:
			overrides[name] = clean
	if len(overrides) > MAX_BATCH_ORDERS:
		frappe.throw(_("Demasiados ajustes individuales."), FacturacionMasivaError)
	return frappe._dict(
		issuer=raw.get("issuer") or None,
		payment_method=raw.get("payment_method") or None,
		due_mode=due_mode,
		due_days=due_days,
		due_date=raw.get("due_date") or None,
		replace_issuer=strict_bool(raw.get("replace_issuer")),
		replace_terms=strict_bool(raw.get("replace_terms")),
		overrides=overrides,
	)


# ---------------------------------------------------------------------------
# Candidates (server-side filters, batched reads)
# ---------------------------------------------------------------------------


def candidate_rows(company, filters):
	"""Every order still pending invoicing that matches the filters, that the
	caller may read (frappe.get_list: Role + User Permissions), oldest order
	first. Light rows (a constant number of batched queries); the validation
	runs only for what is shown or selected."""
	from fabergray_erp.api.facturacion import FG_INVOICING_FACTURADO, _invoiceable_pick_lists

	conditions = [["company", "=", company], ["fg_invoicing_status", "!=", FG_INVOICING_FACTURADO]]
	if filters.pick_list:
		conditions.append(["name", "like", f"%{filters.pick_list}%"])
	if filters.issuer == ISSUER_NONE:
		conditions.append(["fg_invoice_issuer", "is", "not set"])
	elif filters.issuer:
		conditions.append(["fg_invoice_issuer", "=", filters.issuer])
	if filters.state == STATE_SHORTAGE:
		conditions.append(["docstatus", "=", 0])
	elif filters.state in (STATE_COMPLETE, STATE_PARTIAL):
		conditions.append(["docstatus", "=", 1])

	if filters.order or filters.date_from or filters.date_to:
		so_filters = [["company", "=", company], ["docstatus", "=", 1]]
		if filters.order:
			so_filters.append(["name", "like", f"%{filters.order}%"])
		if filters.date_from:
			so_filters.append(["transaction_date", ">=", filters.date_from])
		if filters.date_to:
			so_filters.append(["transaction_date", "<=", filters.date_to])
		sales_orders = frappe.get_list("Sales Order", filters=so_filters, pluck="name", limit_page_length=0)
		if not sales_orders:
			return []
		names = frappe.get_list(
			"Pick List Item",
			filters={"sales_order": ["in", sales_orders]},
			pluck="parent",
			distinct=True,
			parent_doctype="Pick List",
			limit_page_length=0,
		)
		if not names:
			return []
		conditions.append(["name", "in", names])

	customer_or = None
	if filters.customer:
		customer_or = [["customer", "like", f"%{filters.customer}%"], ["customer_name", "like", f"%{filters.customer}%"]]

	headers = _invoiceable_pick_lists(
		filters=conditions,
		txt_or_filters=customer_or,
		fields=[
			"name",
			"docstatus",
			"customer",
			"customer_name",
			"fg_invoice_issuer",
			"fg_invoice_payment_method",
			"fg_invoice_due_date",
		],
		order_by="creation asc, name asc",
		limit_page_length=0,
	)
	if not headers:
		return []
	names = [h.name for h in headers]
	rows_by_parent = defaultdict(list)
	for row in frappe.get_all(
		"Pick List Item",
		filters={"parent": ["in", names], "parenttype": "Pick List"},
		fields=["parent", "sales_order", "stock_qty", "picked_qty"],
	):
		rows_by_parent[row.parent].append(row)
	so_names = {r.sales_order for rows in rows_by_parent.values() for r in rows if r.sales_order}
	so_info = {}
	if so_names:
		so_info = {
			so.name: so
			for so in frappe.get_all(
				"Sales Order", filters={"name": ["in", list(so_names)]}, fields=["name", "transaction_date", "customer_name"]
			)
		}
	locked = active_locks(names)

	out = []
	for h in headers:
		rows = rows_by_parent.get(h.name, [])
		if h.docstatus == 0:
			state = STATE_SHORTAGE
		elif rows and all(flt(r.picked_qty) >= flt(r.stock_qty) - 1e-6 for r in rows):
			state = STATE_COMPLETE
		else:
			state = STATE_PARTIAL
		if filters.state and state != filters.state:
			continue
		so = next((r.sales_order for r in rows if r.sales_order), None)
		info = so_info.get(so) or {}
		out.append(
			frappe._dict(
				pick_list=h.name,
				sales_order=so,
				customer=h.customer,
				customer_name=h.customer_name or info.get("customer_name"),
				order_date=str(info.get("transaction_date")) if info.get("transaction_date") else None,
				state=state,
				existing_issuer=h.fg_invoice_issuer or None,
				existing_payment_method=h.fg_invoice_payment_method or None,
				existing_due_date=str(getdate(h.fg_invoice_due_date)) if h.fg_invoice_due_date else None,
				locked_by=locked.get(h.name),
			)
		)
	out.sort(key=lambda r: (r.order_date or "9999", r.pick_list))
	return out


def active_locks(pick_lists):
	"""{pick_list: batch} of orders pending in an active batch."""
	if not pick_lists:
		return {}
	return {
		r.active_order_lock: r.facturacion_masiva
		for r in frappe.get_all(
			ITEM,
			filters={"active_order_lock": ["in", list(pick_lists)]},
			fields=["active_order_lock", "facturacion_masiva"],
		)
	}


# ---------------------------------------------------------------------------
# Per-order resolution of issuer / payment terms
# ---------------------------------------------------------------------------


def _billing_date():
	return getdate(nowdate())


def general_due_date(options, payment_method, billing_date=None):
	from fabergray_erp.api.facturacion import INVOICE_PAYMENT_SUGGESTED_DAYS

	billing_date = billing_date or _billing_date()
	if options.due_mode == DUE_MODE_DATE:
		return options.due_date
	if options.due_mode == DUE_MODE_DAYS:
		return str(add_days(billing_date, cint(options.due_days)))
	if payment_method in INVOICE_PAYMENT_SUGGESTED_DAYS:
		return str(add_days(billing_date, INVOICE_PAYMENT_SUGGESTED_DAYS[payment_method]))
	return None


def _terms_text(method, due):
	return f"{method or '—'} · {due or '—'}" if (method or due) else None


def resolve(candidate, options):
	"""The issuer and terms this order would be invoiced with, where each
	value comes from (individual / ya registrado en el pedido / general), and
	the warnings to show. A value already registered on the order is kept
	unless the order is adjusted individually or "replace" was chosen."""
	override = options.overrides.get(candidate.pick_list) or {}
	warnings = []

	existing_issuer = candidate.existing_issuer
	if override.get("issuer"):
		issuer, issuer_source = override["issuer"], "individual"
	elif existing_issuer and not options.replace_issuer:
		issuer, issuer_source = existing_issuer, "pedido"
	else:
		issuer, issuer_source = options.issuer, "general"
	issuer_changed = bool(existing_issuer and issuer and issuer != existing_issuer)
	if issuer_changed:
		warnings.append(
			_("Reemplaza la empresa ya asignada {0} por {1}.").format(issuer_label(existing_issuer), issuer_label(issuer))
		)
	elif existing_issuer and options.issuer and options.issuer != existing_issuer:
		warnings.append(
			_("Ya tiene asignada {0}: se conserva (no se cambia a {1}).").format(
				issuer_label(existing_issuer), issuer_label(options.issuer)
			)
		)

	previous_terms = _terms_text(candidate.existing_payment_method, candidate.existing_due_date)
	keep_existing_terms = bool(previous_terms) and not options.replace_terms
	if override.get("payment_method") or override.get("due_date"):
		payment_method = override.get("payment_method") or (
			candidate.existing_payment_method if keep_existing_terms else options.payment_method
		)
		due_date = override.get("due_date") or (
			candidate.existing_due_date if keep_existing_terms else general_due_date(options, payment_method)
		)
		terms_source = "individual"
	elif keep_existing_terms:
		payment_method = candidate.existing_payment_method
		due_date = candidate.existing_due_date
		terms_source = "pedido"
	else:
		payment_method = options.payment_method
		due_date = general_due_date(options, payment_method)
		terms_source = "general"
	terms_replaced = bool(previous_terms) and _terms_text(payment_method, due_date) != previous_terms
	if terms_replaced:
		warnings.append(_("Reemplaza las condiciones ya registradas ({0}).").format(previous_terms))
	elif terms_source == "pedido" and options.payment_method and _terms_text(
		options.payment_method, general_due_date(options, options.payment_method)
	) != previous_terms:
		warnings.append(_("Ya tiene condiciones registradas ({0}): se conservan.").format(previous_terms))

	return frappe._dict(
		issuer=issuer,
		issuer_source=issuer_source,
		issuer_changed=issuer_changed,
		previous_issuer=existing_issuer,
		payment_method=payment_method,
		due_date=due_date,
		terms_source=terms_source,
		previous_terms=previous_terms,
		terms_replaced=terms_replaced,
		warnings=warnings,
	)


# ---------------------------------------------------------------------------
# Automatic validation -- FACTURAR's own rules, in place of the checklist
# ---------------------------------------------------------------------------


def evaluate(pl, issuer, payment_method, due_date, company, billing_date=None):
	"""Raises BulkInvoiceSkip (code, detail) for the first rule the order
	breaks; otherwise returns (sales_order, lines, totals). Never writes.
	Runs on a plain read for the preview and on the LOCKED re-read inside
	_mark_as_invoiced() for the real invoice."""
	from fabergray_erp.api import facturacion as f
	from fabergray_erp.fulfillment import pick_list_guard

	billing_date = billing_date or _billing_date()
	if pl.docstatus == 2:
		raise _skip("cancelado")
	if pl.company != company:
		raise _skip("otra_empresa")
	if pl.fg_invoicing_status == f.FG_INVOICING_FACTURADO:
		raise _skip("ya_facturado")
	if not f.is_invoiceable(pl):
		raise _skip("no_listo")
	locations = pl.get("locations") or []
	if not locations:
		raise _skip("sin_lineas")
	missing = sorted({str(r.idx) for r in locations if not r.sales_order})
	if missing:
		raise _skip("sin_pedido", _("filas {0}").format(", ".join(missing)))
	sales_order_names = sorted({r.sales_order for r in locations})
	if len(sales_order_names) > 1:
		raise _skip("multi_pedido", ", ".join(sales_order_names))
	so = frappe.get_doc("Sales Order", sales_order_names[0])
	if so.docstatus != 1:
		raise _skip("pedido_no_vigente", so.name)
	if so.company != company:
		raise _skip("otra_empresa")

	log = frappe.local.message_log
	logged = len(log)
	try:
		try:
			pick_list_guard.assert_quantities_conserved(pl, _("facturarse"))
		except frappe.ValidationError as e:
			raise _skip("inconsistencia", _plain(e))
		if flt(sum(f.invoice_qty(pl, r) for r in locations), 6) <= 0:
			raise _skip("sin_cantidades")
		price_lines = f._resolve_invoice_lines(pl, {so.name: so})
		no_price = sorted({line.item_code for line in price_lines if not line.final_rate})
		if no_price:
			raise _skip("precio", ", ".join(no_price))
		try:
			lines, totals = f._build_commercial_invoice_lines(pl, so)
		except frappe.ValidationError as e:
			raise _skip("calculo", _plain(e))
		if not lines or flt(totals.get("total")) <= 0:
			raise _skip("calculo", _("total en cero"))

		if not issuer:
			raise _skip("sin_empresa")
		if issuer not in INVOICE_ISSUERS:
			raise _skip("empresa", issuer)
		if not invoice_numbering_configured(issuer):
			raise _skip("empresa", _("{0} no tiene serie de facturación configurada").format(issuer_label(issuer)))
		if cint(pl.fg_invoice_number) and pl.fg_invoice_issuer != issuer:
			raise _skip(
				"empresa_bloqueada",
				format_invoice_number(pl.fg_invoice_issuer, pl.fg_invoice_number) or str(pl.fg_invoice_number),
			)
		try:
			f._validate_invoice_payment_method(payment_method)
			f._validate_invoice_due_date(due_date, billing_date)
		except frappe.ValidationError as e:
			raise _skip("condiciones", _plain(e))
	finally:
		del log[logged:]
	return so, lines, totals


def _qty_summary(lines):
	by_uom = defaultdict(float)
	for line in lines:
		by_uom[line["uom"] or ""] += flt(line["qty"])
	return " · ".join(f"{flt(q, 6):g} {u}".strip() for u, q in by_uom.items())


def production_pending(pl):
	"""Lines sent to Producción still pending (open shortage report managed
	by Producción) -- informative: their billable quantity is what was picked."""
	from fabergray_erp.api.bodega import _production_managed_rows

	return bool(_production_managed_rows([r.name for r in pl.get("locations") or []]))


def evaluate_candidate(candidate, options, company):
	"""One table row: resolution + automatic validation + values."""
	from fabergray_erp.sales_order_naming import root_commercial_name

	res = resolve(candidate, options)
	row = {
		"pick_list": candidate.pick_list,
		"sales_order": candidate.sales_order,
		"commercial_name": root_commercial_name(candidate.sales_order) if candidate.sales_order else None,
		"customer": candidate.customer,
		"customer_name": candidate.customer_name,
		"order_date": candidate.order_date,
		"state": candidate.state,
		"state_label": _(STATES[candidate.state]),
		"issuer": res.issuer,
		"issuer_label": issuer_label(res.issuer),
		"issuer_source": res.issuer_source,
		"issuer_changed": res.issuer_changed,
		"previous_issuer": res.previous_issuer,
		"payment_method": res.payment_method,
		"due_date": res.due_date,
		"terms_source": res.terms_source,
		"previous_terms": res.previous_terms,
		"terms_replaced": res.terms_replaced,
		"warnings": list(res.warnings),
		"references": 0,
		"quantities": "",
		"lines": [],
		"total": 0,
		"production_pending": False,
		"authorized_with_shortage": candidate.state == STATE_SHORTAGE,
		"eligible": False,
		"reason_code": None,
		"reason": None,
	}
	try:
		if candidate.locked_by:
			raise _skip("en_otro_lote", candidate.locked_by)
		pl = frappe.get_doc("Pick List", candidate.pick_list)
		row["production_pending"] = production_pending(pl)
		_so, lines, totals = evaluate(pl, res.issuer, res.payment_method, res.due_date, company)
	except BulkInvoiceSkip as e:
		row["reason_code"], row["reason"] = e.code, reason_text(e.code, e.detail)
		return row
	except frappe.DoesNotExistError:
		row["reason_code"], row["reason"] = "cancelado", reason_text("cancelado")
		return row
	row.update(
		eligible=True,
		references=len(lines),
		quantities=_qty_summary(lines),
		lines=[
			{
				"item_code": line["item_code"],
				"description": line["description"],
				"qty": line["qty"],
				"uom": line["uom"],
				"rate": line["rate"],
				"amount": line["amount"],
			}
			for line in lines
		],
		total=flt(totals["total"], 2),
	)
	if row["production_pending"]:
		row["warnings"].append(_("Incluye productos enviados a Producción: se factura solo lo alistado."))
	if row["authorized_with_shortage"]:
		row["warnings"].append(_("Autorizado con faltantes: se factura lo pedido; no se despacha hasta completarse."))
	return row


def select(candidates, select_all, pick_lists, excluded):
	if select_all:
		return [c for c in candidates if c.pick_list not in excluded]
	wanted = set(pick_lists)
	return [c for c in candidates if c.pick_list in wanted]


def summarize(rows):
	eligible = [r for r in rows if r["eligible"]]
	by_issuer = defaultdict(lambda: {"count": 0, "total": 0.0})
	by_terms = defaultdict(lambda: {"count": 0, "total": 0.0})
	by_due = defaultdict(int)
	for r in eligible:
		by_issuer[r["issuer"]]["count"] += 1
		by_issuer[r["issuer"]]["total"] += r["total"]
		by_terms[r["payment_method"]]["count"] += 1
		by_terms[r["payment_method"]]["total"] += r["total"]
		by_due[r["due_date"]] += 1

	def issuer_order(item):
		return INVOICE_ISSUERS.index(item[0]) if item[0] in INVOICE_ISSUERS else 99

	return {
		"selected": len(rows),
		"eligible": len(eligible),
		"excluded": len(rows) - len(eligible),
		"total": flt(sum(r["total"] for r in eligible), 2),
		"by_issuer": [
			{"issuer": k, "issuer_label": issuer_label(k), "count": v["count"], "total": flt(v["total"], 2)}
			for k, v in sorted(by_issuer.items(), key=issuer_order)
		],
		"by_payment_method": [
			{"payment_method": k, "count": v["count"], "total": flt(v["total"], 2)} for k, v in sorted(by_terms.items())
		],
		"by_due_date": [{"due_date": k, "count": v} for k, v in sorted(by_due.items())],
		"with_warnings": sum(1 for r in eligible if r["warnings"]),
		"issuer_changes": sum(1 for r in eligible if r["issuer_changed"]),
		"terms_replaced": sum(1 for r in eligible if r["terms_replaced"]),
		"production_pending": sum(1 for r in eligible if r["production_pending"]),
		"with_shortage": sum(1 for r in eligible if r["authorized_with_shortage"]),
	}


def fingerprint(rows):
	"""What the user confirms: every eligible order with its issuer, terms
	and exact value. confirm() recomputes it and refuses any difference."""
	payload = sorted(
		(r["pick_list"], r["issuer"], r["payment_method"], r["due_date"], f"{flt(r['total'], 2):.2f}")
		for r in rows
		if r["eligible"]
	)
	return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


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


def create_batch(company, filters, options, rows, client_request_id):
	"""Inserts the batch and one Pendiente result per eligible order, each
	taking the order's unique active lock (an order already in another active
	batch is reported back, never invoiced twice). Returns (batch, created,
	not_inserted)."""
	now = now_datetime()
	eligible = [r for r in rows if r["eligible"]]
	batch = frappe.get_doc(
		{
			"doctype": BATCH,
			"company": company,
			"status": STATUS_QUEUED,
			"requested_by": frappe.session.user,
			"values_confirmed": 1,
			"confirmation_text": CONFIRMATION_TEXT,
			"default_issuer": options.issuer,
			"default_payment_method": options.payment_method,
			"default_due_mode": options.due_mode,
			"default_due_days": options.due_days,
			"default_due_date": options.due_date if options.due_mode == DUE_MODE_DATE else None,
			"replace_issuer": 1 if options.replace_issuer else 0,
			"replace_terms": 1 if options.replace_terms else 0,
			"filters_json": json.dumps(filters, ensure_ascii=False, default=str),
			"total_selected": len(eligible),
			"expected_total": flt(sum(r["total"] for r in eligible), 2),
			"queued_on": now,
			"heartbeat_on": now,
			"client_request_id": client_request_id,
			"worker_token": uuid.uuid4().hex,
		}
	)
	frappe.db.savepoint("fm_batch_insert")
	try:
		authorize(batch).insert()
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		frappe.db.rollback(save_point="fm_batch_insert")
		existing = frappe.db.get_value(BATCH, {"client_request_id": client_request_id}, "name")
		if existing:
			return frappe.get_doc(BATCH, existing), False, []
		raise

	inserted, not_inserted = [], []
	for row in eligible:
		frappe.db.savepoint("fm_item_insert")
		try:
			_insert_item(batch, row)
			inserted.append(row)
		except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
			frappe.db.rollback(save_point="fm_item_insert")
			other = active_locks([row["pick_list"]]).get(row["pick_list"])
			not_inserted.append({"pick_list": row["pick_list"], "reason": reason_text("en_otro_lote", other)})
	if not inserted:
		frappe.db.rollback(save_point="fm_batch_insert")
		frappe.throw(_("Los pedidos seleccionados ya están en otra facturación masiva en curso."), FacturacionMasivaError)
	if not_inserted:
		batch.total_selected = len(inserted)
		batch.expected_total = flt(sum(r["total"] for r in inserted), 2)
		authorize(batch).save()
	enqueue(batch)
	return batch, True, not_inserted


def _insert_item(batch, row):
	authorize(
		frappe.get_doc(
			{
				"doctype": ITEM,
				"facturacion_masiva": batch.name,
				"pick_list": row["pick_list"],
				"sales_order": row["sales_order"],
				"commercial_name": row["commercial_name"],
				"customer": row["customer"],
				"customer_name": row["customer_name"],
				"issuer": row["issuer"],
				"previous_issuer": row["previous_issuer"],
				"issuer_changed": 1 if row["issuer_changed"] else 0,
				"payment_method": row["payment_method"],
				"due_date": row["due_date"],
				"previous_terms": row["previous_terms"],
				"terms_replaced": 1 if row["terms_replaced"] else 0,
				"expected_total": row["total"],
				"result": RESULT_PENDING,
				"attempts": 0,
				"active_order_lock": row["pick_list"],
			}
		)
	).insert()


def _in_test():
	return bool(frappe.flags.in_test or getattr(frappe, "in_test", False))


def enqueue(batch):
	batch.db_set("job_id", f"facturacion_masiva::{batch.name}::{batch.worker_token[:8]}", update_modified=False)
	if _in_test() and frappe.flags.get("facturacion_masiva_defer_job"):
		return
	frappe.enqueue(
		"fabergray_erp.facturacion_masiva_service.run_batch",
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		job_id=batch.job_id,
		enqueue_after_commit=True,
		now=_in_test(),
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
	was taken over (resume/retry) or closed. An unexpected crash marks the
	batch Interrumpido (resumable); a killed worker leaves it En proceso with
	a stale heartbeat (also resumable). When it finishes, the PDF job is
	queued -- separately: its failure never affects an invoice."""
	try:
		finished = _run_batch(batch_name, worker_token)
	except Exception:
		frappe.db.rollback()
		mark_interrupted(batch_name, frappe.get_traceback(), worker_token=worker_token)
		frappe.db.commit()
		frappe.log_error(title=_("Facturación masiva {0} interrumpida").format(batch_name))
		return
	if finished:
		try:
			enqueue_pdf(batch_name)
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=_("Facturación masiva {0}: no se pudo encolar el PDF").format(batch_name))


def _run_batch(batch_name, worker_token):
	row = _lock_batch(batch_name)
	if not _owns(row, worker_token, (STATUS_QUEUED, STATUS_RUNNING)):
		frappe.db.rollback()
		return False
	batch = frappe.get_doc(BATCH, batch_name)
	batch.status = STATUS_RUNNING
	batch.started_on = batch.started_on or now_datetime()
	batch.heartbeat_on = now_datetime()
	authorize(batch).save()
	frappe.db.commit()

	while True:
		pending = frappe.get_all(
			ITEM,
			filters={"facturacion_masiva": batch_name, "result": RESULT_PENDING},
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
				return False
			# Only checked, never held while an order is processed.
			frappe.db.commit()
			process_item_isolated(batch_name, item_name)
		row = _lock_batch(batch_name)
		if not _owns(row, worker_token):
			frappe.db.rollback()
			return False
		_refresh_counters(batch_name, heartbeat=True)
		frappe.db.commit()

	row = _lock_batch(batch_name)
	if not _owns(row, worker_token):
		frappe.db.rollback()
		return False
	_finish(batch_name)
	frappe.db.commit()
	return True


def process_item_isolated(batch_name, item_name):
	"""One order, one transaction: commit on success; on any refusal or
	failure roll EVERYTHING of that order back (number, status, prices,
	snapshot) and record the outcome in a fresh transaction."""
	log = frappe.local.message_log
	logged = len(log)
	try:
		process_item(batch_name, item_name)
		frappe.db.commit()
	except BulkInvoiceSkip as e:
		frappe.db.rollback()
		_record(item_name, RESULT_SKIPPED, reason_text(e.code, e.detail))
	except Exception as e:
		frappe.db.rollback()
		_record(item_name, RESULT_ERROR, _plain(e))
		frappe.log_error(title=_("Facturación masiva {0}: error en {1}").format(batch_name, item_name))
	finally:
		del log[logged:]


def _record(item_name, result, message):
	item = frappe.get_doc(ITEM, item_name, for_update=True)
	if item.result == RESULT_PENDING:
		item.attempts = cint(item.attempts) + 1
		_finish_item(item, result, message)
	frappe.db.commit()


def _assert_conditions_unchanged(pl, item):
	"""Nothing registered on the order changed after the user confirmed:
	otherwise the confirmation no longer describes what would be invoiced."""
	if (pl.fg_invoice_issuer or None) != (item.previous_issuer or None):
		raise _skip(
			"condiciones_cambiaron",
			_("empresa {0} → {1}").format(issuer_label(item.previous_issuer) or "—", issuer_label(pl.fg_invoice_issuer) or "—"),
		)
	current = _terms_text(
		pl.fg_invoice_payment_method, str(getdate(pl.fg_invoice_due_date)) if pl.fg_invoice_due_date else None
	)
	if (current or None) != (item.previous_terms or None):
		raise _skip("condiciones_cambiaron", _("condiciones {0} → {1}").format(item.previous_terms or "—", current or "—"))


def process_item(batch_name, item_name):
	"""The body of one order, inside its own transaction. Reuses FACTURAR
	(api.facturacion._mark_as_invoiced) with the automatic gate; its own
	decorator retries a deadlock on a fresh snapshot."""
	from fabergray_erp.api import facturacion as f

	item = frappe.get_doc(ITEM, item_name, for_update=True)
	if item.result != RESULT_PENDING:
		return
	batch = frappe.get_doc(BATCH, batch_name)
	pick_list = item.pick_list
	if not frappe.db.exists("Pick List", pick_list):
		raise _skip("cancelado")
	frappe.get_doc("Pick List", pick_list).check_permission("write")
	due_date = str(getdate(item.due_date)) if item.due_date else None

	def validate(locked_pl):
		_assert_conditions_unchanged(locked_pl, item)
		evaluate(locked_pl, item.issuer, item.payment_method, due_date, batch.company)

	automatic = {"token": _SERVICE_TOKEN, "batch": batch.name, "validate": validate}
	try:
		result = f._mark_as_invoiced(pick_list, item.issuer, item.payment_method, due_date, automatic=automatic)
	except f.AlreadyInvoicedError:
		frappe.db.rollback()
		previous = frappe.db.get_value(
			"Pick List", pick_list, ["fg_invoicing_bulk_batch", "fg_invoice_number", "fg_invoice_issuer"], as_dict=True
		)
		if previous and previous.fg_invoicing_bulk_batch == batch.name:
			# Invoiced by this same batch in an earlier attempt: record it, never redo it.
			item = frappe.get_doc(ITEM, item_name, for_update=True)
			item.attempts = cint(item.attempts) + 1
			_finish_invoiced(item, pick_list, previous.fg_invoice_issuer, previous.fg_invoice_number)
			return
		raise _skip("ya_facturado")

	frappe.get_doc("Pick List", pick_list).add_comment("Comment", invoice_note(batch, item))
	item.attempts = cint(item.attempts) + 1
	_finish_invoiced(item, pick_list, result["fg_invoice_issuer"], result["fg_invoice_number"])


def _finish_invoiced(item, pick_list, issuer, number):
	total = None
	snapshot = frappe.db.get_value("Pick List", pick_list, "fg_invoice_snapshot")
	if snapshot:
		try:
			total = flt((json.loads(snapshot).get("totals") or {}).get("total"), 2)
		except ValueError:
			total = None
	_finish_item(
		item,
		RESULT_INVOICED,
		_("Facturado con validación automática."),
		invoice_number=cint(number),
		invoice_number_display=format_invoice_number(issuer, number),
		issuer=issuer,
		invoiced_total=total if total is not None else item.expected_total,
		pdf_status=PDF_PENDING,
	)


def invoice_note(batch, item):
	when = format_datetime(now_datetime(), "dd/MM/yyyy HH:mm")
	user = frappe.utils.get_fullname(frappe.session.user) or frappe.session.user
	parts = [
		_("Facturado mediante facturación masiva {0} — {1} por {2} ({3}).").format(
			escape_html(batch.name), when, escape_html(user), escape_html(frappe.session.user)
		),
		_("Validación automática de la facturación masiva: no hubo revisión física línea por línea (el checklist no se marcó)."),
		_("Empresa emisora: {0}. Forma de pago: {1}. Vencimiento: {2}.").format(
			escape_html(issuer_label(item.issuer) or ""), escape_html(item.payment_method or ""), escape_html(str(item.due_date or ""))
		),
	]
	if cint(item.issuer_changed):
		parts.append(_("Empresa reemplazada explícitamente (antes: {0}).").format(escape_html(issuer_label(item.previous_issuer) or "")))
	if cint(item.terms_replaced):
		parts.append(_("Condiciones reemplazadas explícitamente (antes: {0}).").format(escape_html(item.previous_terms or "")))
	return "<br>".join(parts)


def _finish_item(item, result, message, **values):
	item.update({"result": result, "message": (message or "")[:1000], "processed_on": now_datetime(), **values})
	if result != RESULT_PENDING:
		item.active_order_lock = None
	authorize(item).save()


def counts_for(batch_name):
	rows = frappe.get_all(
		ITEM,
		filters={"facturacion_masiva": batch_name},
		fields=["result", {"COUNT": "name", "as": "n"}, {"SUM": "invoiced_total", "as": "amount"}],
		group_by="result",
	)
	counts = {result: 0 for result in RESULTS}
	invoiced_total = 0.0
	for r in rows:
		counts[r.result] = counts.get(r.result, 0) + cint(r.n)
		if r.result == RESULT_INVOICED:
			invoiced_total += flt(r.amount)
	return counts, flt(invoiced_total, 2)


def _refresh_counters(batch_name, heartbeat=False):
	counts, invoiced_total = counts_for(batch_name)
	batch = frappe.get_doc(BATCH, batch_name)
	batch.invoiced_count = counts[RESULT_INVOICED]
	batch.skipped_count = counts[RESULT_SKIPPED]
	batch.failed_count = counts[RESULT_ERROR]
	batch.processed_count = counts[RESULT_INVOICED] + counts[RESULT_SKIPPED] + counts[RESULT_ERROR]
	batch.invoiced_total = invoiced_total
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
	authorize(batch).save()
	return batch


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------


def _assert_owner_or_admin(batch):
	if batch.requested_by != frappe.session.user and "System Manager" not in frappe.get_roles():
		frappe.throw(_("Solo quien ejecutó la facturación masiva o un administrador puede hacer esto."), frappe.PermissionError)


def resume(batch_name):
	"""Re-enqueues an interrupted/stale batch with a NEW worker token (the old
	worker, if it ever wakes up, stops before its next order). Only Pendiente
	orders are processed; a committed invoice is never redone."""
	if not _lock_batch(batch_name):
		frappe.throw(_("La facturación masiva no existe."), frappe.DoesNotExistError)
	batch = frappe.get_doc(BATCH, batch_name)
	_assert_owner_or_admin(batch)
	if not (batch.status == STATUS_INTERRUPTED or is_stale(batch)):
		frappe.throw(_("Solo se puede reanudar una facturación masiva interrumpida o sin avance reciente."), FacturacionMasivaError)
	batch.status = STATUS_QUEUED
	batch.worker_token = uuid.uuid4().hex
	batch.heartbeat_on = now_datetime()
	batch.last_error = _("Reanudada por {0} el {1}.").format(frappe.session.user, now_datetime())
	authorize(batch).save()
	enqueue(batch)
	return batch


def retry_failed(batch_name):
	"""Puts the Error orders of a finished batch back to Pendiente and
	processes only them. Safe: each one is re-validated under lock, and an
	order invoiced meanwhile is never invoiced again."""
	if not _lock_batch(batch_name):
		frappe.throw(_("La facturación masiva no existe."), frappe.DoesNotExistError)
	batch = frappe.get_doc(BATCH, batch_name)
	_assert_owner_or_admin(batch)
	if batch.status not in (STATUS_DONE, STATUS_DONE_WITH_ERRORS):
		frappe.throw(_("Solo se reintentan los pedidos fallidos de una facturación masiva terminada."), FacturacionMasivaError)
	failed = frappe.get_all(
		ITEM, filters={"facturacion_masiva": batch_name, "result": RESULT_ERROR}, pluck="name", limit_page_length=0
	)
	if not failed:
		frappe.throw(_("No hay pedidos fallidos para reintentar."), FacturacionMasivaError)
	retried = 0
	for name in failed:
		item = frappe.get_doc(ITEM, name, for_update=True)
		frappe.db.savepoint("fm_retry_item")
		try:
			item.update(
				{
					"result": RESULT_PENDING,
					"message": _("Reintento solicitado por {0}.").format(frappe.session.user),
					"active_order_lock": item.pick_list,
				}
			)
			authorize(item).save()
			retried += 1
		except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
			frappe.db.rollback(save_point="fm_retry_item")
			item = frappe.get_doc(ITEM, name, for_update=True)
			_finish_item(item, RESULT_SKIPPED, reason_text("en_otro_lote", active_locks([item.pick_list]).get(item.pick_list)))
	batch.reload()
	if retried:
		batch.status = STATUS_QUEUED
		batch.finished_on = None
		batch.worker_token = uuid.uuid4().hex
		batch.heartbeat_on = now_datetime()
		batch.last_error = _("Reintento de {0} pedido(s) fallido(s) por {1} el {2}.").format(
			retried, frappe.session.user, now_datetime()
		)
		authorize(batch).save()
		enqueue(batch)
	else:
		_finish(batch_name)
	return batch


def close(batch_name):
	"""Releases an interrupted/stale batch WITHOUT processing its pending
	orders (Omitido "lote cerrado"). Invoiced orders stay invoiced."""
	if not _lock_batch(batch_name):
		frappe.throw(_("La facturación masiva no existe."), frappe.DoesNotExistError)
	batch = frappe.get_doc(BATCH, batch_name)
	_assert_owner_or_admin(batch)
	if not (batch.status == STATUS_INTERRUPTED or is_stale(batch)):
		frappe.throw(_("Solo se puede cerrar una facturación masiva interrumpida o sin avance reciente."), FacturacionMasivaError)
	batch.worker_token = uuid.uuid4().hex
	authorize(batch).save()
	for name in frappe.get_all(
		ITEM, filters={"facturacion_masiva": batch_name, "result": RESULT_PENDING}, pluck="name", limit_page_length=0
	):
		item = frappe.get_doc(ITEM, name, for_update=True)
		_finish_item(item, RESULT_SKIPPED, _("Lote cerrado sin procesar este pedido."))
	batch, _counts = _refresh_counters(batch_name)
	batch.status = STATUS_CLOSED
	batch.finished_on = now_datetime()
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


# ---------------------------------------------------------------------------
# PDF -- independent of the invoicing: a failure never touches an invoice
# ---------------------------------------------------------------------------


def enqueue_pdf(batch_name):
	"""Queues the consolidated PDF + ZIP of every invoice of the batch (also
	REGENERAR PDF). Returns the generation token, or None if the batch has no
	invoice."""
	row = frappe.db.get_value(BATCH, batch_name, ["name", "status"], as_dict=True, for_update=True)
	if not row or row.status not in FINISHED_STATUSES:
		frappe.throw(_("La facturación masiva todavía no ha terminado."), FacturacionMasivaError)
	if not frappe.db.exists(ITEM, {"facturacion_masiva": batch_name, "result": RESULT_INVOICED}):
		frappe.db.rollback()
		return None
	token = uuid.uuid4().hex
	batch = frappe.get_doc(BATCH, batch_name)
	batch.pdf_status = PDF_RUNNING
	batch.pdf_token = token
	batch.pdf_error = None
	authorize(batch).save()
	frappe.db.commit()
	if _in_test() and frappe.flags.get("facturacion_masiva_defer_pdf"):
		return token
	frappe.enqueue(
		"fabergray_erp.facturacion_masiva_service.generate_pdfs",
		queue="long",
		timeout=PDF_JOB_TIMEOUT_SECONDS,
		job_id=f"facturacion_masiva_pdf::{batch_name}::{token[:8]}",
		enqueue_after_commit=True,
		now=_in_test(),
		batch_name=batch_name,
		pdf_token=token,
	)
	return token


def render_invoice_pdf(pick_list, issuer):
	"""PDF bytes of one invoice with its issuer's own Print Format, through
	the same pipeline as DESCARGAR PDF (the before_print guard validates it
	again)."""
	return frappe.get_print(
		"Pick List", pick_list, print_format=invoice_print_format(issuer), as_pdf=True, no_letterhead=1
	)


def invoice_file_name(item):
	number = item.invoice_number_display or str(item.invoice_number or "")
	return f"Factura-{item.issuer}-{number}-{item.pick_list}.pdf".replace(" ", "-").replace("/", "-")


def generate_pdfs(batch_name, pdf_token):
	"""One PDF per invoice (each starting on its own page, each with its own
	issuer's format), merged into one consolidated PDF, plus a ZIP of the
	individual files, saved as private Files of the batch. An invoice whose
	PDF fails is marked (Error + reason) and the rest continue. Earlier
	generations stay as files (history); the batch points to the newest."""
	from pypdf import PdfReader, PdfWriter

	items = frappe.get_all(
		ITEM,
		filters={"facturacion_masiva": batch_name, "result": RESULT_INVOICED},
		fields=["name", "pick_list", "issuer", "invoice_number", "invoice_number_display"],
		order_by="issuer asc, invoice_number asc",
		limit_page_length=0,
	)
	writer = PdfWriter()
	buffer = io.BytesIO()
	ok = failed = 0
	with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
		for item in items:
			if frappe.db.get_value(BATCH, batch_name, "pdf_token") != pdf_token:
				return  # superseded by a newer generation
			log = frappe.local.message_log
			logged = len(log)
			try:
				content = render_invoice_pdf(item.pick_list, item.issuer)
				writer.append_pages_from_reader(PdfReader(io.BytesIO(content)))
				archive.writestr(invoice_file_name(item), content)
				_set_item_pdf(item.name, PDF_DONE, None)
				ok += 1
			except Exception as e:
				frappe.db.rollback()
				_set_item_pdf(item.name, PDF_ERROR, _plain(e))
				failed += 1
			finally:
				del log[logged:]
			frappe.db.commit()

	batch = frappe.get_doc(BATCH, batch_name)
	if batch.pdf_token != pdf_token:
		return
	stamp = now_datetime().strftime("%Y%m%d-%H%M%S")
	if ok:
		pdf_bytes = io.BytesIO()
		writer.write(pdf_bytes)
		batch.pdf_file = _save_file(batch, f"Facturas-{batch.name}-{stamp}.pdf", pdf_bytes.getvalue())
		batch.zip_file = _save_file(batch, f"Facturas-{batch.name}-{stamp}.zip", buffer.getvalue())
	else:
		batch.pdf_file = None
		batch.zip_file = None
	batch.pdf_status = PDF_DONE if ok and not failed else (PDF_DONE_WITH_ERRORS if ok else PDF_ERROR)
	batch.pdf_error = (
		_("{0} factura(s) sin PDF; puedes regenerarlas sin volver a facturar.").format(failed) if failed else None
	)
	batch.pdf_generated_on = now_datetime()
	authorize(batch).save()
	frappe.db.commit()


def _set_item_pdf(item_name, status, error):
	item = frappe.get_doc(ITEM, item_name)
	item.pdf_status = status
	item.pdf_error = (error or "")[:1000] or None
	authorize(item).save()


def _save_file(batch, file_name, content):
	"""Private File attached to the batch (real permissions: File allows
	create to every user; reading it requires access to the batch)."""
	doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"attached_to_doctype": BATCH,
			"attached_to_name": batch.name,
			"is_private": 1,
			"content": content,
		}
	)
	doc.insert()
	return doc.name


def file_content(file_name):
	doc = frappe.get_doc("File", file_name)
	with open(doc.get_full_path(), "rb") as handle:
		return doc.file_name, handle.read()

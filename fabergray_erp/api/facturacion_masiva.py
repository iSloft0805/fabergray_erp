# -*- coding: utf-8 -*-
"""api/facturacion_masiva.py -- Facturación: FACTURACIÓN MASIVA.

Whitelisted layer over fabergray_erp.facturacion_masiva_service (see its
docstring for the rules). Every endpoint: logged in, System Manager or the
"Facturación Masiva" role, write permission on Pick List, the site's company
resolved server-side. get_orders/get_summary never write and never reserve or
consume an invoice number; confirm recomputes everything from the database
(never trusts the browser), refuses any difference from what the user
reviewed (fingerprint), creates the audited batch and queues it; the worker
revalidates each order once more under its own locks.
"""

import re

import frappe
from frappe import _
from frappe.utils import cint, flt

from fabergray_erp import facturacion_masiva_service as service
from fabergray_erp.api.facturacion import (
	INVOICE_DUE_QUICK_DAYS,
	INVOICE_PAYMENT_METHODS,
	INVOICE_PAYMENT_SUGGESTED_DAYS,
	MAX_INVOICE_DUE_DAYS,
)
from fabergray_erp.invoice_issuers import INVOICE_ISSUERS

PAGE_LENGTH = 25
MAX_PAGE_LENGTH = 100
_REQUEST_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def _parse_names(value, label):
	import json

	if value in (None, ""):
		return []
	if isinstance(value, str):
		try:
			value = json.loads(value)
		except ValueError:
			frappe.throw(_("{0}: lista inválida.").format(label), service.FacturacionMasivaError)
	if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
		frappe.throw(_("{0}: lista inválida.").format(label), service.FacturacionMasivaError)
	if len(value) > service.MAX_BATCH_ORDERS:
		frappe.throw(_("{0}: demasiados pedidos.").format(label), service.FacturacionMasivaError)
	return list(dict.fromkeys(value))


@frappe.whitelist()
def get_config():
	"""Whether the current user may use FACTURACIÓN MASIVA, and the fixed
	choices (issuers, payment methods, quick due days)."""
	allowed = service.can_use()
	return {
		"allowed": allowed,
		"issuers": [{"value": i, "label": service.issuer_label(i)} for i in INVOICE_ISSUERS],
		"payment_methods": list(INVOICE_PAYMENT_METHODS),
		"payment_suggested_days": dict(INVOICE_PAYMENT_SUGGESTED_DAYS),
		"due_quick_days": list(INVOICE_DUE_QUICK_DAYS),
		"max_due_days": MAX_INVOICE_DUE_DAYS,
		"states": [{"value": k, "label": _(v)} for k, v in service.STATES.items()],
		"issuer_none": service.ISSUER_NONE,
		"confirmation_text": service.CONFIRMATION_TEXT,
		"today": str(frappe.utils.getdate(frappe.utils.nowdate())),
		"active": _active_batches() if allowed else [],
	}


@frappe.whitelist()
def get_orders(filters=None, options=None, page=1, page_length=PAGE_LENGTH):
	"""Read-only. One page (server-side) of the orders pending invoicing that
	match the filters, each validated automatically with the general/
	individual options applied, plus every matching name (to keep the
	selection across pages)."""
	company = service.require_access()
	filters = service.parse_filters(filters)
	options = service.parse_options(options)
	page = max(cint(page), 1)
	page_length = min(max(cint(page_length) or PAGE_LENGTH, 1), MAX_PAGE_LENGTH)
	candidates = service.candidate_rows(company, filters)
	start = (page - 1) * page_length
	rows = [service.evaluate_candidate(c, options, company) for c in candidates[start : start + page_length]]
	return {
		"rows": rows,
		"page": page,
		"page_length": page_length,
		"total": len(candidates),
		"all_names": [c.pick_list for c in candidates],
	}


def _evaluate_selection(company, filters, options, select_all, pick_lists, excluded):
	candidates = service.candidate_rows(company, filters)
	chosen = service.select(candidates, select_all, pick_lists, excluded)
	rows = [service.evaluate_candidate(c, options, company) for c in chosen]
	# A name the browser sent that is no longer pending/matching: reported.
	missing = []
	if not select_all:
		present = {c.pick_list for c in chosen}
		missing = [
			{"pick_list": n, "reason": _("Ya no está pendiente de facturación o no coincide con los filtros.")}
			for n in pick_lists
			if n not in present
		]
	return rows, missing


@frappe.whitelist(methods=["POST"])
def get_summary(filters=None, options=None, select_all=None, pick_lists=None, excluded_pick_lists=None):
	"""Read-only confirmation screen: selected / eligible / excluded (with the
	exact reason), total, totals per issuer, payment conditions, due dates,
	warnings, and the fingerprint the confirmation must echo. Reserves no
	invoice number. POST only because the selection can be large."""
	company = service.require_access()
	filters = service.parse_filters(filters)
	options = service.parse_options(options)
	select_all = service.strict_bool(select_all)
	names = _parse_names(pick_lists, _("Pedidos"))
	excluded = set(_parse_names(excluded_pick_lists, _("Pedidos excluidos")))
	if not select_all and not names:
		frappe.throw(_("Selecciona al menos un pedido."), service.FacturacionMasivaError)
	rows, missing = _evaluate_selection(company, filters, options, select_all, names, excluded)
	summary = service.summarize(rows)
	summary["selected"] += len(missing)
	summary["excluded"] += len(missing)
	return {
		"summary": summary,
		"fingerprint": service.fingerprint(rows),
		"eligible_rows": [_summary_row(r) for r in rows if r["eligible"]],
		"excluded_rows": [
			{"pick_list": r["pick_list"], "commercial_name": r["commercial_name"], "customer_name": r["customer_name"], "reason": r["reason"]}
			for r in rows
			if not r["eligible"]
		]
		+ missing,
		"confirmation_text": service.CONFIRMATION_TEXT,
	}


def _summary_row(r):
	return {
		k: r[k]
		for k in (
			"pick_list",
			"commercial_name",
			"customer_name",
			"issuer",
			"issuer_label",
			"issuer_changed",
			"payment_method",
			"due_date",
			"total",
			"warnings",
		)
	}


@frappe.whitelist(methods=["POST"])
def confirm(
	filters=None,
	options=None,
	select_all=None,
	pick_lists=None,
	excluded_pick_lists=None,
	values_confirmed=None,
	issuer_confirmed=None,
	fingerprint=None,
	client_request_id=None,
):
	"""FACTURAR PEDIDOS SELECCIONADOS. Requires both explicit confirmations
	and the fingerprint of the summary the user reviewed; recomputes the
	selection from the database and refuses if anything changed. Creates the
	audited batch and queues it. Idempotent per client_request_id."""
	company = service.require_access()
	client_request_id = (client_request_id or "").strip()
	if not _REQUEST_ID.match(client_request_id):
		frappe.throw(_("Solicitud inválida (falta la clave de idempotencia)."), service.FacturacionMasivaError)
	existing = frappe.db.get_value(service.BATCH, {"client_request_id": client_request_id}, ["name", "company"], as_dict=True)
	if existing:
		if existing.company != company:
			frappe.throw(_("No tienes acceso a documentos de otra empresa."), frappe.PermissionError)
		return {**get_status(existing.name), "already_submitted": True, "not_inserted": []}

	if not service.strict_bool(values_confirmed):
		frappe.throw(_("Confirma los valores a facturar."), service.FacturacionMasivaError)
	if not service.strict_bool(issuer_confirmed):
		frappe.throw(_("Confirma la empresa emisora de cada factura."), service.FacturacionMasivaError)
	filters = service.parse_filters(filters)
	options = service.parse_options(options)
	select_all = service.strict_bool(select_all)
	names = _parse_names(pick_lists, _("Pedidos"))
	excluded = set(_parse_names(excluded_pick_lists, _("Pedidos excluidos")))
	if not select_all and not names:
		frappe.throw(_("Selecciona al menos un pedido."), service.FacturacionMasivaError)

	rows, _missing = _evaluate_selection(company, filters, options, select_all, names, excluded)
	if not any(r["eligible"] for r in rows):
		frappe.throw(_("Ninguno de los pedidos seleccionados se puede facturar."), service.FacturacionMasivaError)
	if sum(1 for r in rows if r["eligible"]) > service.MAX_BATCH_ORDERS:
		frappe.throw(
			_("Una facturación masiva admite como máximo {0} pedidos; divide la selección.").format(service.MAX_BATCH_ORDERS),
			service.FacturacionMasivaError,
		)
	if fingerprint != service.fingerprint(rows):
		frappe.throw(
			_("Los pedidos, valores o condiciones cambiaron desde que revisaste el resumen. Revísalo de nuevo antes de facturar."),
			service.FacturacionMasivaError,
		)
	batch, _created, not_inserted = service.create_batch(company, dict(filters), options, rows, client_request_id)
	return {**get_status(batch.name), "already_submitted": False, "not_inserted": not_inserted}


def _load_batch(batch_name, company):
	if not batch_name or not isinstance(batch_name, str) or not frappe.db.exists(service.BATCH, batch_name):
		frappe.throw(_("La facturación masiva no existe."), frappe.DoesNotExistError)
	batch = frappe.get_doc(service.BATCH, batch_name)
	batch.check_permission("read")
	if batch.company != company:
		frappe.throw(_("No tienes acceso a documentos de otra empresa."), frappe.PermissionError)
	return batch


def _active_batches():
	from erpnext import get_default_company

	company = get_default_company()
	rows = frappe.get_list(
		service.BATCH,
		filters={"company": company, "status": ["in", (service.STATUS_QUEUED, service.STATUS_RUNNING, service.STATUS_INTERRUPTED)]},
		fields=["name", "status", "requested_by"],
		order_by="creation desc",
		limit=5,
	)
	for row in rows:
		row["requested_by_name"] = frappe.utils.get_fullname(row.requested_by)
	return rows


@frappe.whitelist()
def get_status(batch_name, result=None, page=1, page_length=50):
	"""Progress + counters + one page of per-order results."""
	company = service.require_access()
	batch = _load_batch(batch_name, company)
	if result and result not in service.RESULTS:
		frappe.throw(_("Resultado inválido."), service.FacturacionMasivaError)
	page = max(cint(page), 1)
	page_length = min(max(cint(page_length) or 50, 1), MAX_PAGE_LENGTH)
	counts, invoiced_total = service.counts_for(batch.name)
	filters = {"facturacion_masiva": batch.name}
	if result:
		filters["result"] = result
	items = frappe.get_list(
		service.ITEM,
		filters=filters,
		fields=[
			"name",
			"pick_list",
			"commercial_name",
			"sales_order",
			"customer_name",
			"issuer",
			"payment_method",
			"due_date",
			"expected_total",
			"invoiced_total",
			"result",
			"message",
			"invoice_number",
			"invoice_number_display",
			"processed_on",
			"attempts",
			"pdf_status",
			"pdf_error",
		],
		order_by="name asc",
		offset=(page - 1) * page_length,
		limit=page_length,
	)
	for row in items:
		row["issuer_label"] = service.issuer_label(row.issuer)
		row["due_date"] = str(row.due_date) if row.due_date else None
		row["processed_on"] = str(row.processed_on) if row.processed_on else None
	total = cint(batch.total_selected)
	processed = counts[service.RESULT_INVOICED] + counts[service.RESULT_SKIPPED] + counts[service.RESULT_ERROR]
	finished = batch.status in service.FINISHED_STATUSES
	return {
		"name": batch.name,
		"status": batch.status,
		"finished": finished,
		"stale": service.is_stale(batch),
		"can_resume": batch.status == service.STATUS_INTERRUPTED or service.is_stale(batch),
		"can_retry": batch.status in (service.STATUS_DONE, service.STATUS_DONE_WITH_ERRORS) and counts[service.RESULT_ERROR] > 0,
		"total_selected": total,
		"processed": processed,
		"invoiced": counts[service.RESULT_INVOICED],
		"skipped": counts[service.RESULT_SKIPPED],
		"failed": counts[service.RESULT_ERROR],
		"pending": counts[service.RESULT_PENDING],
		"progress_percent": flt(processed * 100.0 / total, 1) if total else 0,
		"expected_total": flt(batch.expected_total, 2),
		"invoiced_total": invoiced_total,
		"requested_by": batch.requested_by,
		"requested_by_name": frappe.utils.get_fullname(batch.requested_by),
		"queued_on": str(batch.queued_on) if batch.queued_on else None,
		"started_on": str(batch.started_on) if batch.started_on else None,
		"finished_on": str(batch.finished_on) if batch.finished_on else None,
		"last_error": batch.last_error if batch.status == service.STATUS_INTERRUPTED else None,
		"pdf_status": batch.pdf_status or None,
		"pdf_error": batch.pdf_error,
		"pdf_ready": bool(batch.pdf_file),
		"zip_ready": bool(batch.zip_file),
		"pdf_generated_on": str(batch.pdf_generated_on) if batch.pdf_generated_on else None,
		"result_filter": result,
		"items": items,
		"items_page": page,
		"items_total": counts[result] if result else sum(counts.values()),
	}


@frappe.whitelist()
def get_history(page=1, page_length=20):
	"""Every bulk invoicing of the company, newest first: who, when, counters."""
	company = service.require_access()
	page = max(cint(page), 1)
	page_length = min(max(cint(page_length) or 20, 1), 100)
	rows = frappe.get_list(
		service.BATCH,
		filters={"company": company},
		fields=[
			"name",
			"status",
			"requested_by",
			"queued_on",
			"started_on",
			"finished_on",
			"total_selected",
			"invoiced_count",
			"skipped_count",
			"failed_count",
			"invoiced_total",
			"pdf_status",
		],
		order_by="creation desc",
		offset=(page - 1) * page_length,
		limit=page_length,
	)
	for row in rows:
		row["requested_by_name"] = frappe.utils.get_fullname(row.requested_by)
		for key in ("queued_on", "started_on", "finished_on"):
			row[key] = str(row[key]) if row[key] else None
	total = frappe.db.count(service.BATCH, {"company": company})
	return {"rows": rows, "page": page, "page_length": page_length, "total": total}


@frappe.whitelist(methods=["POST"])
def resume(batch_name):
	company = service.require_access()
	_load_batch(batch_name, company)
	service.resume(batch_name)
	return get_status(batch_name)


@frappe.whitelist(methods=["POST"])
def retry_failed(batch_name):
	company = service.require_access()
	_load_batch(batch_name, company)
	service.retry_failed(batch_name)
	return get_status(batch_name)


@frappe.whitelist(methods=["POST"])
def close(batch_name):
	company = service.require_access()
	_load_batch(batch_name, company)
	service.close(batch_name)
	return get_status(batch_name)


@frappe.whitelist(methods=["POST"])
def regenerate_pdf(batch_name):
	"""Generates the consolidated PDF + ZIP again. Never invoices again."""
	company = service.require_access()
	_load_batch(batch_name, company)
	service.enqueue_pdf(batch_name)
	return get_status(batch_name)


def _send_batch_file(batch_name, fieldname, content_type, inline=False):
	company = service.require_access()
	batch = _load_batch(batch_name, company)
	file_name = batch.get(fieldname)
	if not file_name:
		frappe.throw(_("El archivo todavía no está disponible. Genera los PDF primero."), service.FacturacionMasivaError)
	name, content = service.file_content(file_name)
	frappe.local.response.filename = name
	frappe.local.response.filecontent = content
	frappe.local.response.type = "pdf" if content_type == "pdf" and inline else "download"


@frappe.whitelist()
def download_pdf(batch_name):
	"""DESCARGAR FACTURAS EN PDF: one consolidated PDF, each invoice on its own pages."""
	_send_batch_file(batch_name, "pdf_file", "pdf")


@frappe.whitelist()
def print_pdf(batch_name):
	"""IMPRIMIR TODAS: the same consolidated PDF, opened inline for printing."""
	_send_batch_file(batch_name, "pdf_file", "pdf", inline=True)


@frappe.whitelist()
def download_zip(batch_name):
	"""DESCARGAR ZIP: one PDF file per invoice."""
	_send_batch_file(batch_name, "zip_file", "zip")

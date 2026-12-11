# -*- coding: utf-8 -*-
"""api/completado_masivo.py -- Bodega: "COMPLETAR PEDIDOS EN ALISTAMIENTO".

Whitelisted layer over fabergray_erp.completado_masivo_service (see its
docstring for the completion rules). Every endpoint: logged in, Jefe de
Bodega or System Manager, read permission on Pick List, the site's company
resolved server-side. The preview never writes; confirm revalidates every
order from the database (never trusts the preview or the browser), creates
the audited batch and queues the background job; the worker revalidates
each order once more under its own locks.
"""

import json
import re

import frappe
from frappe import _
from frappe.utils import cint, flt

from fabergray_erp import completado_masivo_service as service

PREVIEW_PAGE_LENGTH = 50
MAX_PAGE_LENGTH = 200
VIEWS = ("eligible", "excluded", "all")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def _strict_bool(value, label):
	if value in (None, "", 0, "0", False, "false", "False"):
		return False
	if value in (1, "1", True, "true", "True"):
		return True
	frappe.throw(_("{0}: valor inválido.").format(label), service.CompletadoMasivoError)


def _parse_names(value, label):
	if value in (None, ""):
		return []
	if isinstance(value, str):
		try:
			value = json.loads(value)
		except ValueError:
			frappe.throw(_("{0}: lista inválida.").format(label), service.CompletadoMasivoError)
	if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
		frappe.throw(_("{0}: lista inválida.").format(label), service.CompletadoMasivoError)
	if len(value) > service.MAX_BATCH_ORDERS:
		frappe.throw(_("{0}: demasiados pedidos.").format(label), service.CompletadoMasivoError)
	return list(dict.fromkeys(value))


def _cache_key(company, params):
	date_from, date_to, search = params
	return f"fg_completado_masivo_preview::{frappe.session.user}::{company}::{date_from}::{date_to}::{search}"


@frappe.whitelist()
def get_preview(date_from=None, date_to=None, search=None, view="eligible", page=1, page_length=PREVIEW_PAGE_LENGTH, refresh=0):
	"""Read-only. Classifies every started draft order of the filters and
	returns the summary for ALL of them plus one page of the requested view
	(each row with the lines and quantities that would be recorded
	administratively). Cached 5 minutes per user and filters so paging is
	instant; refresh=1 recomputes. Writes nothing."""
	company = service.require_access()
	params = service.validate_params(date_from, date_to, search)
	if view not in VIEWS:
		frappe.throw(_("Vista inválida."), service.CompletadoMasivoError)
	page = max(cint(page), 1)
	page_length = min(max(cint(page_length) or PREVIEW_PAGE_LENGTH, 1), MAX_PAGE_LENGTH)

	key = _cache_key(company, params)
	rows = None if cint(refresh) else frappe.cache.get_value(key)
	if rows is None:
		rows = service.build_preview(company, *params)
		frappe.cache.set_value(key, rows, expires_in_sec=service.PREVIEW_CACHE_SECONDS)

	if view == "all":
		selected_view = rows
	else:
		selected_view = [r for r in rows if r["eligible"] == (view == "eligible")]
	start = (page - 1) * page_length
	date_from, date_to, search = params
	return {
		"date_from": str(date_from) if date_from else None,
		"date_to": str(date_to) if date_to else None,
		"search": search,
		"summary": service.summarize(rows),
		"view": view,
		"rows": selected_view[start : start + page_length],
		"page": page,
		"page_length": page_length,
		"total_in_view": len(selected_view),
		"has_more": start + page_length < len(selected_view),
		"eligible_names": [r["pick_list"] for r in rows if r["eligible"]],
		"valuation_required": service.valuation_required(
			company, [p for r in rows for p in (r.get("valuation_problems") or [])]
		),
		"can_register_costs": service.valuation_service.can_register(),
		"confirmation_text": service.CONFIRMATION_TEXT,
		"active_batch": _active_payload(company),
	}


@frappe.whitelist(methods=["POST"])
def confirm(
	date_from=None,
	date_to=None,
	search=None,
	physical_confirmed=None,
	select_all=None,
	pick_lists=None,
	excluded_pick_lists=None,
	client_request_id=None,
):
	"""Creates the audited batch and queues it. `select_all=1`: every order
	eligible NOW for the filters (all pages), minus `excluded_pick_lists`;
	otherwise exactly `pick_lists`. Everything is recomputed here from the
	database: an order that stopped being eligible is reported back, never
	completed. Idempotent per client_request_id. Two simultaneous
	confirmations race on the unique per-company lock; InnoDB may resolve
	that as a deadlock instead of a duplicate key, so the whole body is
	retried: the second attempt then sees the first batch (same request:
	already_submitted; another request: ActiveBatchError)."""
	return service._retrying_on_deadlock(_confirm)(
		date_from, date_to, search, physical_confirmed, select_all, pick_lists, excluded_pick_lists, client_request_id
	)


def _confirm(
	date_from, date_to, search, physical_confirmed, select_all, pick_lists, excluded_pick_lists, client_request_id
):
	company = service.require_access()
	params = service.validate_params(date_from, date_to, search)
	client_request_id = (client_request_id or "").strip()
	if not _REQUEST_ID.match(client_request_id):
		frappe.throw(_("Solicitud inválida (falta la clave de idempotencia)."), service.CompletadoMasivoError)
	existing = frappe.db.get_value(service.BATCH, {"client_request_id": client_request_id}, ["name", "company"], as_dict=True)
	if existing:
		if existing.company != company:
			frappe.throw(_("No tienes acceso a documentos de otra empresa."), frappe.PermissionError)
		return {**get_status(existing.name), "already_submitted": True}

	if not _strict_bool(physical_confirmed, _("Confirmación de alistamiento físico")):
		frappe.throw(
			_("Confirma que todos los productos de los pedidos seleccionados fueron recogidos y verificados físicamente."),
			service.CompletadoMasivoError,
		)
	select_all = _strict_bool(select_all, _("Seleccionar todos"))
	requested = _parse_names(pick_lists, _("Pedidos"))
	excluded = set(_parse_names(excluded_pick_lists, _("Pedidos excluidos")))

	rows = service.build_preview(company, *params)
	by_name = {r["pick_list"]: r for r in rows}
	if select_all:
		chosen = [r for r in rows if r["eligible"] and r["pick_list"] not in excluded]
		not_eligible = []
	else:
		if not requested:
			frappe.throw(_("Selecciona al menos un pedido."), service.CompletadoMasivoError)
		chosen = [by_name[n] for n in requested if n in by_name and by_name[n]["eligible"]]
		not_eligible = [
			{
				"pick_list": n,
				"reason": by_name[n]["reason"] if n in by_name else _("Fuera de los filtros o ya no está en alistamiento."),
			}
			for n in requested
			if n not in by_name or not by_name[n]["eligible"]
		]
	if not chosen:
		frappe.throw(_("Ninguno de los pedidos seleccionados se puede completar."), service.CompletadoMasivoError)
	if len(chosen) > service.MAX_BATCH_ORDERS:
		frappe.throw(
			_("Un completado masivo admite como máximo {0} pedidos; divide el rango.").format(service.MAX_BATCH_ORDERS),
			service.CompletadoMasivoError,
		)

	batch, _created = service.create_batch(company, params, chosen, client_request_id)
	frappe.cache.delete_value(_cache_key(company, params))
	return {**get_status(batch.name), "not_eligible": not_eligible, "already_submitted": False}


def _load_batch(batch_name, company):
	if not batch_name or not isinstance(batch_name, str) or not frappe.db.exists(service.BATCH, batch_name):
		frappe.throw(_("El completado masivo no existe."), frappe.DoesNotExistError)
	batch = frappe.get_doc(service.BATCH, batch_name)
	batch.check_permission("read")
	if batch.company != company:
		frappe.throw(_("No tienes acceso a documentos de otra empresa."), frappe.PermissionError)
	return batch


def _active_payload(company):
	batch = service.active_batch(company)
	if not batch:
		return None
	return {"name": batch.name, "status": batch.status, "stale": service.is_stale(batch)}


def _item_payload(row):
	return {
		"pick_list": row.pick_list,
		"commercial_name": row.commercial_name,
		"sales_order": row.sales_order,
		"customer_name": row.customer_name or row.customer,
		"result": row.result,
		"completed_without_stock": bool(cint(row.completed_without_stock)),
		"message": row.message,
		"stock_entry": row.stock_entry,
		"processed_on": str(row.processed_on) if row.processed_on else None,
		"filled_lines": json.loads(row.filled_lines) if row.filled_lines else [],
	}


@frappe.whitelist()
def get_status(batch_name, result=None, page=1, page_length=PREVIEW_PAGE_LENGTH):
	"""Progress + summary + one page of per-order results (optionally of one
	result)."""
	company = service.require_access()
	batch = _load_batch(batch_name, company)
	if result and result not in service.RESULTS:
		frappe.throw(_("Resultado inválido."), service.CompletadoMasivoError)
	page = max(cint(page), 1)
	page_length = min(max(cint(page_length) or PREVIEW_PAGE_LENGTH, 1), MAX_PAGE_LENGTH)
	counts, without_stock = service.counts_for(batch.name)
	filters = {"completado_masivo": batch.name}
	if result:
		filters["result"] = result
	items = frappe.get_list(
		service.ITEM,
		filters=filters,
		fields=[
			"pick_list",
			"commercial_name",
			"sales_order",
			"customer",
			"customer_name",
			"result",
			"completed_without_stock",
			"message",
			"stock_entry",
			"processed_on",
			"filled_lines",
		],
		order_by="name asc",
		offset=(page - 1) * page_length,
		limit=page_length,
	)
	total = cint(batch.total_selected)
	processed = counts[service.RESULT_COMPLETED] + counts[service.RESULT_SKIPPED] + counts[service.RESULT_ERROR]
	return {
		"name": batch.name,
		"status": batch.status,
		"finished": batch.status in (service.STATUS_DONE, service.STATUS_DONE_WITH_ERRORS, service.STATUS_CLOSED),
		"stale": service.is_stale(batch),
		"can_resume": batch.status == service.STATUS_INTERRUPTED or service.is_stale(batch),
		"total_selected": total,
		"processed": processed,
		"completed": counts[service.RESULT_COMPLETED],
		"completed_without_stock": without_stock,
		"skipped": counts[service.RESULT_SKIPPED],
		"failed": counts[service.RESULT_ERROR],
		"pending": counts[service.RESULT_PENDING],
		"progress_percent": flt(processed * 100.0 / total, 1) if total else 0,
		"requested_by": batch.requested_by,
		"requested_by_name": frappe.utils.get_fullname(batch.requested_by),
		"confirmation_text": batch.confirmation_text,
		"force_policy_enabled": bool(cint(batch.force_policy_enabled)),
		"date_from": str(batch.date_from) if batch.date_from else None,
		"date_to": str(batch.date_to) if batch.date_to else None,
		"search": batch.search,
		"queued_on": str(batch.queued_on) if batch.queued_on else None,
		"started_on": str(batch.started_on) if batch.started_on else None,
		"finished_on": str(batch.finished_on) if batch.finished_on else None,
		"last_error": batch.last_error if batch.status == service.STATUS_INTERRUPTED else None,
		"result_filter": result,
		"items": [_item_payload(row) for row in items],
		"items_page": page,
		"items_total": counts[result] if result else total,
		**_valuation_payload(batch),
	}


def _valuation_payload(batch):
	"""Products that blocked orders of this batch for lack of valuation,
	grouped by product and re-resolved now; whether those orders can be
	retried (finished batch, recorded valuation failures)."""
	recorded = service.batch_valuation_problems(batch.name)
	if not recorded:
		return {"valuation_required": [], "valuation_failed_orders": 0, "can_retry_valuation": False}
	pending, _resolved = service.valuation_service.refresh_problems(batch.company, recorded)
	failed_orders = frappe.db.count(
		service.ITEM,
		{"completado_masivo": batch.name, "result": service.RESULT_ERROR, "valuation_problems": ["is", "set"]},
	)
	return {
		"valuation_required": service.valuation_required(batch.company, pending),
		"valuation_failed_orders": failed_orders,
		"can_retry_valuation": bool(failed_orders) and batch.status == service.STATUS_DONE_WITH_ERRORS,
		"can_register_costs": service.valuation_service.can_register(),
	}


@frappe.whitelist()
def get_history(page=1, page_length=20):
	"""Every bulk completion of the company, newest first: who ran it, when,
	and its counters."""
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
			"completed_count",
			"completed_without_stock_count",
			"skipped_count",
			"failed_count",
			"force_policy_enabled",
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


@frappe.whitelist()
def get_active():
	company = service.require_access()
	return _active_payload(company)


@frappe.whitelist(methods=["POST"])
def resume(batch_name):
	company = service.require_access()
	_load_batch(batch_name, company)
	service.resume(batch_name)
	return get_status(batch_name)


@frappe.whitelist(methods=["POST"])
def retry_valuation_failed(batch_name):
	"""Re-processes the orders of this batch that failed only for lack of
	valuation (after their costs were registered)."""
	company = service.require_access()
	_load_batch(batch_name, company)
	service.retry_valuation_failed(batch_name)
	return get_status(batch_name)


@frappe.whitelist(methods=["POST"])
def close(batch_name):
	company = service.require_access()
	_load_batch(batch_name, company)
	service.close(batch_name)
	return get_status(batch_name)

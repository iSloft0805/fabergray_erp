"""api/valoracion.py -- Bodega: productos sin tasa de valoración válida.

Read: who may complete or supervise the order (Pick List read). Write
(register_costs): Jefe de Bodega or System Manager only, through
fulfillment.valuation_service (validated, audited, never a selling price,
never 0, never over another user's cost without express confirmation)."""

import json

import frappe
from frappe import _
from frappe.utils import cint

from fabergray_erp.fulfillment import bodega_settings, valuation_service

MAX_ENTRIES = 200


def _require_login():
	if frappe.session.user == "Guest":
		frappe.throw(_("Inicia sesión."), frappe.PermissionError)


def _load_pick_list(pick_list):
	if not pick_list or not isinstance(pick_list, str) or not frappe.db.exists("Pick List", pick_list):
		frappe.throw(_("El pedido no existe."), frappe.DoesNotExistError)
	doc = frappe.get_doc("Pick List", pick_list)
	doc.check_permission("read")
	return doc


@frappe.whitelist()
def get_pick_list_valuation(pick_list):
	"""Products of this order a forced completion would need valued now,
	grouped by product, with suggestions (never applied)."""
	_require_login()
	doc = _load_pick_list(pick_list)
	problems = valuation_service.pick_list_problems(doc) if doc.docstatus == 0 else []
	for p in problems:
		p["orders"] = [pick_list]
	return {
		"pick_list": pick_list,
		"force_complete_enabled": bool(bodega_settings.force_complete_enabled()),
		"problems": problems,
		"groups": valuation_service.group_by_item(problems),
		"can_register": valuation_service.can_register(),
		"currency": valuation_service.company_currency(doc.company),
	}


@frappe.whitelist(methods=["POST"])
def register_costs(entries, pick_list=None, batch=None):
	"""entries (JSON): [{item_code, rate, reason, reference, warehouses,
	seen_rate, overwrite_confirmed, suggestion_source}]."""
	_require_login()
	if not valuation_service.can_register():
		frappe.throw(_("Solo Jefe de Bodega o System Manager pueden registrar costos."), frappe.PermissionError)
	if isinstance(entries, str):
		try:
			entries = json.loads(entries)
		except ValueError:
			frappe.throw(_("Registro inválido."), valuation_service.CostRegistrationError)
	if not isinstance(entries, list) or not entries or len(entries) > MAX_ENTRIES:
		frappe.throw(_("Registro inválido."), valuation_service.CostRegistrationError)
	company = None
	if pick_list:
		company = _load_pick_list(pick_list).company
	elif batch:
		if not isinstance(batch, str) or not frappe.db.exists("Completado Masivo Bodega", batch):
			frappe.throw(_("El completado masivo no existe."), frappe.DoesNotExistError)
		doc = frappe.get_doc("Completado Masivo Bodega", batch)
		doc.check_permission("read")
		company = doc.company
	if not company:
		from erpnext import get_default_company

		company = get_default_company()
	results = valuation_service.register_costs(company, entries, pick_list=pick_list, batch=batch)
	return {"registered": results, "count": len(results)}


@frappe.whitelist()
def get_audit(item_code=None, limit=50):
	"""Recent cost registrations (audit), newest first."""
	_require_login()
	if not valuation_service.can_register():
		frappe.throw(_("Solo Jefe de Bodega o System Manager."), frappe.PermissionError)
	filters = {"item_code": item_code} if item_code else {}
	return frappe.get_list(
		valuation_service.AUDIT_DOCTYPE,
		filters=filters,
		fields=["name", "item_code", "item_name", "previous_rate", "registered_rate", "currency", "reason", "purchase_reference", "registered_by", "registered_on", "pick_list"],
		order_by="creation desc",
		limit_page_length=min(max(cint(limit), 1), 200),
	)

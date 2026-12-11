"""api/control_operativo.py -- Centro de Control Operativo.

Read endpoints (GET): Coordinador de Operaciones / System Manager, scoped to
the caller's company (permission_conditions._allowed_companies()).
Write endpoints (POST): fecha comprometida, reprogramación, responsable,
prioridad -- every rule lives in operaciones.seguimiento_service."""

import frappe
from frappe import _
from frappe.utils import cint

from fabergray_erp.operaciones import control_service as cs
from fabergray_erp.operaciones import seguimiento_service as ss

VIEWS = ("kanban", "tabla")


def _require_center():
	if frappe.session.user == "Guest":
		frappe.throw(_("Inicia sesión."), frappe.PermissionError)
	if not ss.can_view_center():
		frappe.throw(_("El Centro de Control Operativo es para el Coordinador de Operaciones o System Manager."), frappe.PermissionError)


def _require_login():
	if frappe.session.user == "Guest":
		frappe.throw(_("Inicia sesión."), frappe.PermissionError)


@frappe.whitelist(methods=["GET"])
def get_dashboard(filters=None, view="kanban", page=1, page_length=50, company=None):
	_require_center()
	if view not in VIEWS:
		frappe.throw(_("Vista inválida."), cs.ControlOperativoError)
	company = cs.allowed_company(company)
	return cs.dashboard(company, filters, view="kanban" if view == "kanban" else "tabla", page=cint(page), page_length=cint(page_length))


@frappe.whitelist(methods=["GET"])
def get_order(commercial_name, company=None):
	_require_center()
	company = cs.allowed_company(company)
	return cs.order_detail(company, commercial_name)


@frappe.whitelist(methods=["GET"])
def search_users(txt=None):
	"""Active system users for the "responsable" selector (name + full name)."""
	_require_center()
	txt = (txt or "").strip()[:60]
	filters = {"enabled": 1, "user_type": "System User", "name": ["not in", ["Administrator", "Guest"]]}
	or_filters = [["name", "like", f"%{txt}%"], ["full_name", "like", f"%{txt}%"]] if txt else None
	return frappe.get_all("User", filters=filters, or_filters=or_filters, fields=["name", "full_name"], order_by="full_name asc", limit_page_length=20)


@frappe.whitelist(methods=["POST"])
def commit(commercial_name, fecha, motivo=None, expected_version=None, client_request_id=None, company=None):
	_require_login()
	company = cs.allowed_company(company)
	return ss.commit(company, commercial_name, fecha, motivo, expected_version, client_request_id)


@frappe.whitelist(methods=["POST"])
def reschedule(commercial_name, fecha, motivo, expected_version=None, client_request_id=None, company=None):
	_require_login()
	company = cs.allowed_company(company)
	return ss.reschedule(company, commercial_name, fecha, motivo, expected_version, client_request_id)


@frappe.whitelist(methods=["POST"])
def set_responsible(commercial_name, responsable=None, motivo=None, expected_version=None, client_request_id=None, company=None):
	_require_login()
	company = cs.allowed_company(company)
	return ss.set_responsible(company, commercial_name, responsable, motivo, expected_version, client_request_id)


@frappe.whitelist(methods=["POST"])
def set_priority(commercial_name, prioridad, motivo, expected_version=None, client_request_id=None, company=None):
	_require_login()
	company = cs.allowed_company(company)
	return ss.set_priority(company, commercial_name, prioridad, motivo, expected_version, client_request_id)

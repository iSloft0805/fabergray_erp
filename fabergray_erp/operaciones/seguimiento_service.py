# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt
"""Fecha comprometida de entrega, responsable y prioridad de un pedido
comercial (Seguimiento de Pedido). The only writer of that DocType.

Rules (validated here, never in the client):
- one Seguimiento per commercial order (the root of the amendment chain);
  it is created only when someone commits, assigns or prioritizes: orders
  without it are SIN PROGRAMAR -- no date is ever invented;
- the ORIGINAL commitment never changes; a reprogramming needs a reason,
  keeps the history and, when the current date had already passed, marks
  the order as `incumplido` permanently;
- initial commitment: Coordinador de Operaciones / System Manager, or the
  order's own Vendedora; reprogramming, responsible and priority:
  Coordinador / System Manager only (an urgent priority IS the
  coordinator's authorization, with its reason);
- a commitment is never in the past (planning day, America/Bogota) nor
  before the order was created; delivered orders are closed;
- concurrency: the row is locked (SELECT ... FOR UPDATE) and the client's
  `expected_version` must match, so nobody overwrites a change they did not
  see; `client_request_id` makes every action idempotent."""

from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import cint, getdate, now_datetime

from fabergray_erp.operaciones import control_service as cs

DOCTYPE = "Seguimiento de Pedido"
COORDINATOR_ROLES = ("Coordinador de Operaciones", "System Manager")
SELLER_ROLE = "Vendedora"
MIN_REASON = 10
MAX_TEXT = 280
MAX_HORIZON_DAYS = 120

EV_COMMIT = "Compromiso inicial"
EV_RESCHEDULE = "Reprogramación"
EV_RESPONSIBLE = "Cambio de responsable"
EV_URGENT = "Prioridad urgente"
EV_NORMAL = "Prioridad normal"

_TOKEN = object()


class SeguimientoError(frappe.ValidationError):
	pass


class ConcurrentTrackingError(SeguimientoError):
	pass


def _authorize(doc):
	doc.flags.fg_seguimiento_token = _TOKEN
	return doc


def is_authorized(doc):
	return doc.flags.get("fg_seguimiento_token") is _TOKEN


def is_coordinator(user=None):
	return bool(set(frappe.get_roles(user or frappe.session.user)).intersection(COORDINATOR_ROLES))


def can_view_center(user=None):
	return is_coordinator(user)


def _require_coordinator():
	if not is_coordinator():
		frappe.throw(_("Solo el Coordinador de Operaciones o System Manager."), frappe.PermissionError)


def _reason(value, required=True, minimum=MIN_REASON, label=None):
	text = (value or "").strip() if isinstance(value, str) else ""
	if required and len(text) < minimum:
		frappe.throw(
			_("{0}: obligatorio, mínimo {1} caracteres.").format(label or _("Motivo"), minimum), SeguimientoError
		)
	if len(text) > MAX_TEXT:
		frappe.throw(_("{0}: máximo {1} caracteres.").format(label or _("Motivo"), MAX_TEXT), SeguimientoError)
	return text or None


def _request_id(value):
	if value in (None, ""):
		return None
	if not isinstance(value, str) or len(value) > 64:
		frappe.throw(_("Solicitud inválida."), SeguimientoError)
	return value


def _order(company, commercial_name):
	if not commercial_name or not isinstance(commercial_name, str) or len(commercial_name) > 140:
		frappe.throw(_("Pedido inválido."), SeguimientoError)
	root = frappe.db.get_value("Sales Order", commercial_name, ["name", "amended_from", "company"], as_dict=True)
	if not root or root.amended_from:
		frappe.throw(_("{0} no es un pedido comercial.").format(commercial_name), frappe.DoesNotExistError)
	if root.company != company:
		frappe.throw(_("El pedido pertenece a otra empresa."), frappe.PermissionError)
	order = cs.one_order(company, commercial_name)
	if not order:
		frappe.throw(_("El pedido {0} no está vigente (cancelado o cerrado).").format(commercial_name), SeguimientoError)
	return order


def _planning_today():
	return cs.planning_now(cs.settings().zona_horaria).date()


def _commit_date(value, order, today):
	try:
		date = getdate(value)
	except Exception:
		date = None
	if not date:
		frappe.throw(_("Fecha comprometida inválida."), SeguimientoError)
	if date < today:
		frappe.throw(_("La fecha comprometida no puede ser anterior a hoy ({0}).").format(frappe.utils.formatdate(today)), SeguimientoError)
	if order["created_date"] and date < getdate(order["created_date"]):
		frappe.throw(_("La fecha comprometida no puede ser anterior a la creación del pedido."), SeguimientoError)
	if date > today + timedelta(days=MAX_HORIZON_DAYS):
		frappe.throw(_("La fecha comprometida no puede superar {0} días.").format(MAX_HORIZON_DAYS), SeguimientoError)
	return date


def _locked(company, order, expected_version):
	"""The Seguimiento row locked FOR UPDATE (created on first use); refuses
	when someone changed it after the caller loaded it."""
	name = order["commercial_name"]
	exists = frappe.db.get_value(DOCTYPE, name, "modified", for_update=True)
	if not exists:
		if expected_version:
			frappe.throw(_("El seguimiento del pedido cambió. Recarga e intenta de nuevo."), ConcurrentTrackingError)
		doc = frappe.get_doc(
			{
				"doctype": DOCTYPE,
				"commercial_name": name,
				"sales_order": order["sales_order"],
				"company": company,
				"customer": order["customer"],
				"customer_name": order["customer_name"],
				"vendedora": order["vendedora"],
				"prioridad": "Normal",
			}
		)
		frappe.db.savepoint("fg_seguimiento_insert")
		try:
			_authorize(doc).insert()
		except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
			frappe.db.rollback(save_point="fg_seguimiento_insert")
			frappe.throw(_("Otro usuario registró el seguimiento de este pedido al mismo tiempo. Recarga e intenta de nuevo."), ConcurrentTrackingError)
		frappe.db.get_value(DOCTYPE, name, "modified", for_update=True)
		return frappe.get_doc(DOCTYPE, name)
	if (expected_version or "") != str(exists):
		frappe.throw(_("Otro usuario modificó el seguimiento de este pedido. Recarga e intenta de nuevo."), ConcurrentTrackingError)
	return frappe.get_doc(DOCTYPE, name)


def _already_done(name, request_id):
	if not request_id or not frappe.db.exists(DOCTYPE, name):
		return False
	return bool(
		frappe.db.exists(
			"Seguimiento de Pedido Evento", {"parent": name, "parenttype": DOCTYPE, "client_request_id": request_id}
		)
	)


def _event(doc, tipo, order, request_id, **values):
	doc.append(
		"eventos",
		{
			"tipo": tipo,
			"usuario": frappe.session.user,
			"registrado_en": now_datetime(),
			"etapa": order["stage_label"],
			"client_request_id": request_id,
			**values,
		},
	)
	doc.sales_order = order["sales_order"]


def _save(doc):
	_authorize(doc).save()
	return doc


def _result(company, name):
	return cs.public_row(cs.one_order(company, name))


def _active(order):
	if order["stage"] == cs.STAGE_DELIVERED:
		frappe.throw(_("El pedido ya fue entregado."), SeguimientoError)


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def commit(company, commercial_name, fecha, motivo=None, expected_version=None, client_request_id=None):
	request_id = _request_id(client_request_id)
	if _already_done(commercial_name, request_id):
		return _result(company, commercial_name)
	order = _order(company, commercial_name)
	if not is_coordinator() and not (
		SELLER_ROLE in frappe.get_roles() and order["vendedora"] == frappe.session.user
	):
		frappe.throw(_("Solo la vendedora del pedido o el Coordinador de Operaciones pueden comprometer la fecha."), frappe.PermissionError)
	_active(order)
	today = _planning_today()
	date = _commit_date(fecha, order, today)
	note = _reason(motivo, required=False)
	doc = _locked(company, order, expected_version)
	if doc.fecha_comprometida_original:
		frappe.throw(_("El pedido ya tiene fecha comprometida. Usa «Reprogramar» con su motivo."), SeguimientoError)
	doc.fecha_comprometida_original = date
	doc.fecha_comprometida_vigente = date
	doc.comprometido_por = frappe.session.user
	doc.comprometido_en = now_datetime()
	_event(doc, EV_COMMIT, order, request_id, fecha_nueva=date, motivo=note)
	_save(doc)
	return _result(company, commercial_name)


def reschedule(company, commercial_name, fecha, motivo, expected_version=None, client_request_id=None):
	_require_coordinator()
	request_id = _request_id(client_request_id)
	if _already_done(commercial_name, request_id):
		return _result(company, commercial_name)
	order = _order(company, commercial_name)
	_active(order)
	reason = _reason(motivo, label=_("Motivo de reprogramación"))
	today = _planning_today()
	date = _commit_date(fecha, order, today)
	doc = _locked(company, order, expected_version)
	if not doc.fecha_comprometida_vigente:
		frappe.throw(_("El pedido no tiene fecha comprometida: usa «Comprometer fecha»."), SeguimientoError)
	previous = getdate(doc.fecha_comprometida_vigente)
	if date == previous:
		frappe.throw(_("La nueva fecha es igual a la vigente."), SeguimientoError)
	late = previous < today
	if late:
		doc.incumplido = 1
		if not doc.fecha_primer_incumplimiento:
			doc.fecha_primer_incumplimiento = previous
	doc.fecha_comprometida_vigente = date
	doc.reprogramaciones = cint(doc.reprogramaciones) + 1
	_event(doc, EV_RESCHEDULE, order, request_id, fecha_anterior=previous, fecha_nueva=date, motivo=reason, estaba_atrasado=1 if late else 0)
	_save(doc)
	return _result(company, commercial_name)


def set_responsible(company, commercial_name, responsable, motivo=None, expected_version=None, client_request_id=None):
	_require_coordinator()
	request_id = _request_id(client_request_id)
	if _already_done(commercial_name, request_id):
		return _result(company, commercial_name)
	order = _order(company, commercial_name)
	_active(order)
	user = responsable or None
	if user:
		row = frappe.db.get_value("User", user, ["enabled", "user_type"], as_dict=True)
		if not row or not cint(row.enabled) or row.user_type != "System User":
			frappe.throw(_("Responsable inválido: debe ser un usuario activo del sistema."), SeguimientoError)
	note = _reason(motivo, required=False)
	doc = _locked(company, order, expected_version)
	if (doc.responsable or None) == user:
		frappe.throw(_("Ese ya es el responsable del pedido."), SeguimientoError)
	_event(doc, EV_RESPONSIBLE, order, request_id, responsable_anterior=doc.responsable, responsable_nuevo=user, motivo=note)
	doc.responsable = user
	_save(doc)
	return _result(company, commercial_name)


def set_priority(company, commercial_name, prioridad, motivo, expected_version=None, client_request_id=None):
	_require_coordinator()
	request_id = _request_id(client_request_id)
	if _already_done(commercial_name, request_id):
		return _result(company, commercial_name)
	if prioridad not in ("Normal", "Urgente"):
		frappe.throw(_("Prioridad inválida."), SeguimientoError)
	order = _order(company, commercial_name)
	_active(order)
	reason = _reason(motivo, label=_("Motivo de la prioridad"))
	doc = _locked(company, order, expected_version)
	if (doc.prioridad or "Normal") == prioridad:
		frappe.throw(_("El pedido ya tiene prioridad {0}.").format(prioridad), SeguimientoError)
	doc.prioridad = prioridad
	if prioridad == "Urgente":
		doc.motivo_urgencia = reason
		doc.urgencia_autorizada_por = frappe.session.user
		doc.urgencia_autorizada_en = now_datetime()
	else:
		doc.motivo_urgencia = None
	_event(doc, EV_URGENT if prioridad == "Urgente" else EV_NORMAL, order, request_id, motivo=reason)
	_save(doc)
	return _result(company, commercial_name)

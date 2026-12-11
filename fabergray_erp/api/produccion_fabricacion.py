# -*- coding: utf-8 -*-
"""Producción -- REALIZAR FABRICACIÓN for the SOLICITUDES DE BODEGA.

Kept apart from api/produccion.py on purpose: that module is the read-only
(GET) dashboard. Same access rule: logged in, role Producción / Jefe de
Producción / System Manager, and the site's company resolved server-side
(never sent by the client). The write is POST-only and runs inside the
bounded deadlock retry the other modules use. Nothing here moves stock."""

import frappe

from fabergray_erp import produccion_fabricacion_service as svc
from fabergray_erp.api.produccion import _company, _require_production_access


def _tx(fn, *args, **kwargs):
	from fabergray_erp.api.recorridos import _retrying_on_deadlock

	return _retrying_on_deadlock(fn)(*args, **kwargs)


@frappe.whitelist(methods=["POST"])
def registrar_fabricacion(item_code, stock_uom=None, cantidad=None, lote=None, observaciones=None, client_request_id=None):
	_require_production_access()
	company = _company()
	return _tx(
		svc.register_fabrication,
		item_code,
		stock_uom,
		cantidad,
		lote,
		observaciones,
		client_request_id,
		company=company,
	)


@frappe.whitelist(methods=["GET"])
def get_historial_fabricacion(desde=None, hasta=None, txt=None):
	_require_production_access()
	return svc.history(_company(), desde, hasta, txt)


# -- SOBRE TÉCNICO -------------------------------------------------------------


@frappe.whitelist(methods=["GET"])
def get_sobre_tecnico(sobre):
	_require_production_access()
	return svc.envelope_result(sobre, _company())


@frappe.whitelist(methods=["POST"])
def aprobar_sobre_tecnico(sobre, tipo, decision, observaciones=None, motivo=None):
	"""Aprobado de materia prima (tipo=mp) / producto terminado (tipo=pt):
	Jefe de Producción / System Manager only (checked in the service). An
	approved one is only rectified with `motivo`."""
	_require_production_access()
	return _tx(svc.set_approval, sobre, tipo, decision, observaciones, _company(), motivo)


@frappe.whitelist(methods=["POST"])
def subir_documento_sobre(sobre, tipo, filename, content):
	_require_production_access()
	return _tx(svc.add_document, sobre, tipo, filename, content, _company())


@frappe.whitelist(methods=["GET"])
def descargar_documento_sobre(sobre, row):
	"""Private file, served only through this module (role + company)."""
	_require_production_access()
	filename, content = svc.document_content(sobre, row, _company())
	frappe.local.response.filename = filename
	frappe.local.response.filecontent = content
	frappe.local.response.type = "download"


@frappe.whitelist(methods=["GET"])
def ver_sobre_tecnico(sobre):
	_require_production_access()
	return {"html": svc.render_envelope_html(sobre, _company())}


@frappe.whitelist(methods=["GET"])
def descargar_sobre_tecnico(sobre):
	_require_production_access()
	filename, content = svc.envelope_zip(sobre, _company())
	frappe.local.response.filename = filename
	frappe.local.response.filecontent = content
	frappe.local.response.type = "download"


# -*- coding: utf-8 -*-
"""Centro de Faltantes y Compras -- Fase 1 endpoints (Jefe de Bodega).

Thin whitelisted wrappers over fabergray_erp.compras_faltantes_service:
role check first (frappe.only_for -- Jefe de Bodega / System Manager),
then the service. Write endpoints are POST-only and run inside the same
bounded deadlock retry Recorridos/Cartera already use. Nothing here moves
stock or closes a shortage (enviar_a_produccion may create the native Work
Order through production_service: projections only, never stock or GL).

Reading a sheet (VER / IMPRIMIR / PDF) is also open to the buyer assigned
to it (Comprador): frappe.get_doc + check_permission("read"), which applies
the Hoja de Compras has_permission hook (own sheets only).
"""

import json

import frappe
from frappe import _
from frappe.utils import cint

from fabergray_erp import compras_bodega_service as bsvc
from fabergray_erp import compras_faltantes_service as svc


def _filters(filters):
	if isinstance(filters, str):
		filters = json.loads(filters or "{}")
	return filters if isinstance(filters, dict) else {}


def _list_arg(value):
	if isinstance(value, str):
		value = json.loads(value or "[]")
	return value if isinstance(value, list) else []


def _tx(fn, *args):
	from fabergray_erp.api.recorridos import _retrying_on_deadlock

	return _retrying_on_deadlock(fn)(*args)


# -- Gestión de faltantes -----------------------------------------------------


@frappe.whitelist()
def get_resumen():
	svc._require_manager()
	return svc.summary()


@frappe.whitelist()
def get_gestiones(filters=None, start=0, page_length=20, agrupar=0):
	svc._require_manager()
	return svc.list_gestiones(_filters(filters), start, page_length, bool(cint(agrupar)))


@frappe.whitelist()
def get_seleccionables(filters=None):
	svc._require_manager()
	return svc.selectable_names(_filters(filters))


@frappe.whitelist()
def get_proveedores_sugeridos(txt=None):
	svc._require_manager()
	return svc.supplier_suggestions(txt or "")


@frappe.whitelist(methods=["POST"])
def guardar_plan(rows):
	svc._require_manager()
	return _tx(svc.save_plan, _list_arg(rows))


@frappe.whitelist(methods=["POST"])
def enviar_a_produccion(gestiones):
	"""LÍQUIDOS: send one or many shortages to Producción (existing routing:
	Work Order only for products set up to be manufactured; never moves stock)."""
	svc._require_manager()
	return _tx(svc.send_to_production, _list_arg(gestiones))


@frappe.whitelist(methods=["POST"])
def devolver_a_compra(gestiones, motivo=None):
	svc._require_manager()
	return _tx(svc.return_to_purchase, _list_arg(gestiones), motivo)


@frappe.whitelist()
def get_compradores():
	svc._require_manager()
	return svc.buyer_candidates()


# -- Gestión de Bodega (compras adicionales para el inventario) -------------------


@frappe.whitelist()
def get_compras_bodega(filters=None, start=0, page_length=50):
	svc._require_manager()
	return bsvc.list_rows(_filters(filters), start, page_length)


@frappe.whitelist()
def get_resumen_bodega():
	svc._require_manager()
	return bsvc.summary()


@frappe.whitelist()
def buscar_productos(txt=None):
	svc._require_manager()
	return bsvc.search_products(txt)


@frappe.whitelist(methods=["POST"])
def agregar_producto_bodega(item_code):
	svc._require_manager()
	return _tx(bsvc.add_product, item_code)


@frappe.whitelist(methods=["POST"])
def guardar_compras_bodega(rows):
	svc._require_manager()
	return _tx(bsvc.save_rows, _list_arg(rows))


@frappe.whitelist(methods=["POST"])
def eliminar_compra_bodega(compra):
	svc._require_manager()
	return _tx(bsvc.delete_row, compra)


# -- Hojas de compras ---------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def generar_hoja(gestiones=None, comprador=None, observaciones=None, client_request_id=None, compras_bodega=None):
	"""ONE sheet for shortages (gestiones) and/or Bodega replenishment."""
	svc._require_manager()
	return _tx(
		svc.generate_sheet, _list_arg(gestiones), comprador, observaciones, client_request_id, _list_arg(compras_bodega)
	)


@frappe.whitelist()
def get_hojas_editables():
	svc._require_manager()
	return svc.editable_sheets()


@frappe.whitelist(methods=["POST"])
def agregar_a_hoja(hoja, compras_bodega, observacion=None):
	"""Authorized + audited: Bodega replenishment added to a sheet still
	"Por comprar" (never one in purchase, closed or voided)."""
	svc._require_manager()
	return _tx(svc.add_to_sheet, hoja, _list_arg(compras_bodega), observacion)


@frappe.whitelist(methods=["POST"])
def anular_hoja(hoja, motivo=None):
	svc._require_manager()
	return _tx(svc.void_sheet, hoja, motivo)


@frappe.whitelist(methods=["POST"])
def asignar_comprador(hoja, comprador=None):
	svc._require_manager()
	return _tx(svc.assign_buyer, hoja, comprador)


@frappe.whitelist()
def get_hojas(filters=None, start=0, page_length=20):
	svc._require_manager()
	return svc.list_sheets(_filters(filters), start, page_length)


def _readable_sheet(hoja):
	if frappe.session.user == "Guest":
		raise frappe.PermissionError
	if not hoja or not isinstance(hoja, str) or not frappe.db.exists(svc.HOJA_DOCTYPE, hoja):
		frappe.throw(_("La hoja de compras no existe."), frappe.DoesNotExistError)
	doc = frappe.get_doc(svc.HOJA_DOCTYPE, hoja)
	doc.check_permission("read")
	return doc


@frappe.whitelist()
def get_hoja_html(hoja, anexo=0):
	"""VER HOJA / IMPRIMIR: the same HTML the PDF is built from (anexo=1
	adds the clients / orders annex)."""
	doc = _readable_sheet(hoja)
	return {"name": doc.name, "html": svc.render_sheet_html(doc, anexo=bool(cint(anexo))), "resultado": svc.sheet_result(doc.name)}


@frappe.whitelist()
def download_hoja_pdf(hoja, preview=0, anexo=0):
	"""DESCARGAR PDF (attachment) / preview=1 inline. Reprinting never
	creates a new sheet: it renders the frozen lines again."""
	from frappe.utils.pdf import get_pdf

	doc = _readable_sheet(hoja)
	html = svc.render_sheet_html(doc, anexo=bool(cint(anexo)))
	pdf = get_pdf(html, dict(svc.PDF_OPTIONS))
	frappe.local.response.filename = f"Hoja-de-Compras-{doc.name}.pdf"
	frappe.local.response.filecontent = pdf
	frappe.local.response.content_type = "application/pdf"
	frappe.local.response.type = "pdf" if cint(preview) else "download"

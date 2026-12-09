import frappe


def execute():
	"""Centro de Faltantes y Compras: create the Gestion Faltante of every
	Abierto/En Proceso Reporte de Faltante (idempotent; Resuelto and
	historic reports are never touched)."""
	from fabergray_erp import compras_faltantes_service

	frappe.reload_doc("fabrigray_erp", "doctype", "gestion_faltante")
	frappe.reload_doc("fabrigray_erp", "doctype", "hoja_de_compras_linea")
	frappe.reload_doc("fabrigray_erp", "doctype", "hoja_de_compras")
	compras_faltantes_service.backfill_open_reports()

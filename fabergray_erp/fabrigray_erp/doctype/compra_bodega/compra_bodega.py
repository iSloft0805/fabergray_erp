# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class CompraBodega(Document):
	"""Additional purchase for Bodega's own inventory (no customer, order or
	Reporte de Faltante). Every insert/change/delete carries the private
	token of the Compras de faltantes service (Desk, frappe.client and REST
	can never write it, System Manager and Administrator included)."""

	def validate(self):
		from fabergray_erp import compras_faltantes_service

		if not compras_faltantes_service.is_authorized(self):
			frappe.throw(_("Este registro solo lo escribe el servicio de Compras de Bodega."), frappe.PermissionError)

	def on_trash(self):
		from fabergray_erp import compras_faltantes_service

		if not compras_faltantes_service.is_authorized(self):
			frappe.throw(_("Esta compra de Bodega no se puede eliminar desde aquí."), frappe.ValidationError)

# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class FacturacionMasivaPedido(Document):
	"""Per-order result of a bulk invoicing batch. Written only by
	fabergray_erp.facturacion_masiva_service (private token); never deleted."""

	def validate(self):
		from fabergray_erp import facturacion_masiva_service

		if not facturacion_masiva_service.is_authorized(self):
			frappe.throw(
				_("Los resultados de una facturación masiva solo los registra su servicio."),
				frappe.PermissionError,
			)

	def on_trash(self):
		frappe.throw(_("Un resultado de facturación masiva no se puede eliminar."), frappe.ValidationError)

# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class FacturacionMasiva(Document):
	"""Audit record of one bulk invoicing batch (Facturación).

	Every insert and change must carry the private token of
	fabergray_erp.facturacion_masiva_service (a Python object: JSON from Desk,
	frappe.client or REST can never produce it), so who invoiced what and when
	can never be fabricated or edited by hand, System Manager included. It is
	never deleted."""

	def validate(self):
		from fabergray_erp import facturacion_masiva_service

		if not facturacion_masiva_service.is_authorized(self):
			frappe.throw(
				_("Las facturaciones masivas solo las registra el servicio de facturación masiva."),
				frappe.PermissionError,
			)

	def on_trash(self):
		frappe.throw(_("Un registro de facturación masiva no se puede eliminar."), frappe.ValidationError)

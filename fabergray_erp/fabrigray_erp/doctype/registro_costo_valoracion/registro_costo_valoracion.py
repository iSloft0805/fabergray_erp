# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class RegistroCostoValoracion(Document):
	"""Audit of a real unit cost registered by Jefe de Bodega / System
	Manager for a product without a valid valuation rate.

	Every insert carries the private token of
	fabergray_erp.fulfillment.valuation_service (a Python object: Desk,
	frappe.client or REST can never produce it); a record is never edited
	or deleted."""

	def validate(self):
		from fabergray_erp.fulfillment import valuation_service

		if not self.is_new():
			frappe.throw(_("Un registro de costo no se puede modificar."), frappe.PermissionError)
		if not valuation_service.is_authorized(self):
			frappe.throw(
				_("Los costos solo se registran desde Bodega (servicio de valoración)."), frappe.PermissionError
			)

	def on_trash(self):
		frappe.throw(_("Un registro de costo no se puede eliminar."), frappe.ValidationError)

# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class HojadeCompras(Document):
	"""One purchase sheet: a frozen selection of Gestion Faltante rows handed to
	a buyer. Generating it never closes a shortage and never moves stock.

	Every insert and change must carry the private token of
	fabergray_erp.compras_faltantes_service (a Python object: Desk,
	frappe.client or REST can never produce it), System Manager and
	Administrator included. It is never deleted."""

	def validate(self):
		from fabergray_erp import compras_faltantes_service

		if not compras_faltantes_service.is_authorized(self):
			frappe.throw(
				_("Este registro solo lo escribe el servicio de Compras de faltantes."),
				frappe.PermissionError,
			)

	def on_trash(self):
		from fabergray_erp import compras_faltantes_service

		if not compras_faltantes_service.is_authorized(self):
			frappe.throw(_("Este registro de Compras de faltantes no se puede eliminar."), frappe.ValidationError)

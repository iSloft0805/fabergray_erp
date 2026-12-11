# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class RegistrodeFabricacion(Document):
	"""Fabricación registrada por Producción (SOLICITUDES DE BODEGA). Every
	insert/change carries the private token of
	fabergray_erp.produccion_fabricacion_service: Desk, frappe.client or
	REST can never write it (System Manager and Administrator included),
	and it is never deleted. It never moves stock."""

	def validate(self):
		from fabergray_erp import produccion_fabricacion_service

		if not produccion_fabricacion_service.is_authorized(self):
			frappe.throw(_("Este registro solo lo escribe el servicio de Producción."), frappe.PermissionError)

	def on_trash(self):
		from fabergray_erp import produccion_fabricacion_service

		if not produccion_fabricacion_service.is_authorized(self):
			frappe.throw(_("Un registro de fabricación no se puede eliminar."), frappe.ValidationError)

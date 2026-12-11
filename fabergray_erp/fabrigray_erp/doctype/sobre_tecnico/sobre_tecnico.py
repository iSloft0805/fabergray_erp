# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class SobreTecnico(Document):
	"""Sobre técnico digital of one fabricated lot. Every write carries the
	private token of fabergray_erp.produccion_fabricacion_service (Desk,
	frappe.client and REST can never write it); never deleted."""

	def validate(self):
		from fabergray_erp import produccion_fabricacion_service

		if not produccion_fabricacion_service.is_authorized(self):
			frappe.throw(_("El sobre técnico solo lo escribe el servicio de Producción."), frappe.PermissionError)

	def on_trash(self):
		from fabergray_erp import produccion_fabricacion_service

		if not produccion_fabricacion_service.is_authorized(self):
			frappe.throw(_("Un sobre técnico no se puede eliminar."), frappe.ValidationError)

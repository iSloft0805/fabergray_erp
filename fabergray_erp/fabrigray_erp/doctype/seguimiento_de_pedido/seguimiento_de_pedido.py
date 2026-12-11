# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class SeguimientodePedido(Document):
	"""Commitment, responsible, priority and immutable history of one
	commercial order. Every insert/change carries the private token of
	fabergray_erp.operaciones.seguimiento_service (a Python object: Desk,
	frappe.client or REST can never produce it). Never deleted."""

	def validate(self):
		from fabergray_erp.operaciones import seguimiento_service

		if not seguimiento_service.is_authorized(self):
			frappe.throw(
				_("El seguimiento de pedidos solo se registra desde el Centro de Control Operativo."),
				frappe.PermissionError,
			)

	def on_trash(self):
		frappe.throw(_("El seguimiento de un pedido no se puede eliminar."), frappe.ValidationError)

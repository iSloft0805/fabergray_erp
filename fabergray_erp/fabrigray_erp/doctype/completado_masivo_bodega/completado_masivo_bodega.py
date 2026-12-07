# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class CompletadoMasivoBodega(Document):
	"""Audit record of one «Completar pedidos en alistamiento» batch (Bodega).

	Every insert and change must carry the private token of
	fabergray_erp.completado_masivo_service (a Python object: JSON from Desk,
	frappe.client or REST can never produce it), so who completed what and
	when can never be fabricated or edited by hand, System Manager included.
	It is never deleted."""

	def validate(self):
		from fabergray_erp import completado_masivo_service

		if not completado_masivo_service.is_authorized(self):
			frappe.throw(
				_("Los completados masivos solo los registra el servicio de completado masivo de Bodega."),
				frappe.PermissionError,
			)

	def on_trash(self):
		frappe.throw(_("Un registro de completado masivo no se puede eliminar."), frappe.ValidationError)

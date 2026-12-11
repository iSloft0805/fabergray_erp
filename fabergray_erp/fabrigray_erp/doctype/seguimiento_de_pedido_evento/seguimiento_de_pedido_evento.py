# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class SeguimientodePedidoEvento(Document):
	"""Immutable history row of a Seguimiento de Pedido (written only by
	fabergray_erp.operaciones.seguimiento_service)."""

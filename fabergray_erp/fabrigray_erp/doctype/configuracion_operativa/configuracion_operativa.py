# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


class ConfiguracionOperativa(Document):
	def validate(self):
		for field in (
			"dias_entregados_visibles",
			"capacidad_bodega_pedidos",
			"capacidad_facturacion_pedidos",
			"capacidad_recorridos_entregas",
			"capacidad_produccion_ordenes",
		):
			if cint(self.get(field)) < 0:
				frappe.throw(_("{0} no puede ser negativo.").format(self.meta.get_label(field)))
		if cint(self.dias_entregados_visibles) > 90:
			frappe.throw(_("Los días de entregados visibles no pueden superar 90."))

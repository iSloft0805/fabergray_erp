# Copyright (c) 2026, Fabrigray SAS and contributors
# For license information, please see license.txt
"""Artículos sin valoración -- detects, BEFORE completing orders, the
products a forced completion ("Completar pedidos sin importar inventario")
could not value under ERPNext's own conditions
(fulfillment.valuation_service).

1. BLOQUEA PEDIDOS: item/warehouse pairs of open Pick Lists whose units
   exceed the stock and have no valid rate (or require an inventory
   adjustment). Every open Pick List is read: no limit.
2. SIN COSTO DE RESPALDO: active stock items without any item-level
   fallback (valuation rate, standard rate, buying price in the company
   currency): any warehouse where they never moved cannot be valued.
Read-only."""

import frappe
from frappe import _
from frappe.utils import cint, flt

from fabergray_erp.fulfillment import valuation_service


def execute(filters=None):
	filters = frappe._dict(filters or {})
	if not valuation_service.can_register():
		frappe.throw(_("Solo Jefe de Bodega o System Manager."), frappe.PermissionError)
	from erpnext import get_default_company

	company = filters.get("company") or get_default_company()
	currency = valuation_service.company_currency(company)
	data = []
	for p in valuation_service.open_order_problems(company):
		data.append(
			{
				"priority": 1,
				"category": _("BLOQUEA PEDIDOS"),
				"item_code": p["item_code"],
				"item_name": p["item_name"],
				"stock_uom": p["stock_uom"],
				"warehouse": p["warehouse"],
				"required_qty": p["required_qty"],
				"available_qty": p["available_qty"],
				"qty": p["qty"],
				"orders_count": len(p["orders"]),
				"orders": ", ".join(p["orders"]),
				"problem": _("REQUIERE AJUSTE DE INVENTARIO") if p["requires_adjustment"] else _("Sin costo válido"),
				"current_item_rate": p["current_item_rate"],
				"currency": currency,
			}
		)
	data.sort(key=lambda r: (-r["orders_count"], r["item_code"], r["warehouse"]))
	if not cint(filters.get("only_blocking")):
		for r in valuation_service.catalog_without_fallback(company):
			data.append(
				{
					"priority": 2,
					"category": _("SIN COSTO DE RESPALDO"),
					"item_code": r.item_code,
					"item_name": r.item_name,
					"stock_uom": r.stock_uom,
					"warehouse": None,
					"required_qty": None,
					"available_qty": flt(r.stock_qty),
					"qty": None,
					"orders_count": 0,
					"orders": None,
					"problem": _("Sin tasa de valoración, tasa estándar ni precio de compra en {0}; valorado en {1} almacén(es)").format(
						currency, cint(r.valued_warehouses)
					),
					"current_item_rate": 0,
					"currency": currency,
				}
			)
	return columns(), data


def columns():
	return [
		{"fieldname": "priority", "label": _("Prioridad"), "fieldtype": "Int", "width": 80},
		{"fieldname": "category", "label": _("Categoría"), "fieldtype": "Data", "width": 170},
		{"fieldname": "item_code", "label": _("Código"), "fieldtype": "Link", "options": "Item", "width": 110},
		{"fieldname": "item_name", "label": _("Producto"), "fieldtype": "Data", "width": 260},
		{"fieldname": "stock_uom", "label": _("Unidad"), "fieldtype": "Data", "width": 80},
		{"fieldname": "warehouse", "label": _("Almacén"), "fieldtype": "Link", "options": "Warehouse", "width": 170},
		{"fieldname": "required_qty", "label": _("Cantidad en pedidos"), "fieldtype": "Float", "width": 120},
		{"fieldname": "available_qty", "label": _("Existencias"), "fieldtype": "Float", "width": 100},
		{"fieldname": "qty", "label": _("Faltante sin valoración"), "fieldtype": "Float", "width": 130},
		{"fieldname": "orders_count", "label": _("Pedidos bloqueados"), "fieldtype": "Int", "width": 110},
		{"fieldname": "orders", "label": _("Pick Lists"), "fieldtype": "Data", "width": 220},
		{"fieldname": "problem", "label": _("Problema"), "fieldtype": "Data", "width": 320},
		{"fieldname": "current_item_rate", "label": _("Tasa actual del artículo"), "fieldtype": "Currency", "options": "currency", "width": 130},
		{"fieldname": "currency", "label": _("Moneda"), "fieldtype": "Link", "options": "Currency", "hidden": 1},
	]

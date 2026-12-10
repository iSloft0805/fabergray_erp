# -*- coding: utf-8 -*-
"""fabergray_erp/compras_bodega_service.py -- GESTIÓN DE BODEGA: additional
purchases for Bodega's own inventory (replenishment), planned by the Jefe de
Bodega in the same table format as Gestión de faltantes.

A Compra Bodega is ONE catalog product to buy for stock: no customer, no
order, no Reporte de Faltante (never a fictitious product or an artificial
shortage). Quantity, free-text supplier and estimated unit cost are typed
inline (Tab / Enter) and saved at once, so the plan survives a reload or a
new session. It goes on the SAME Hoja de Compras as the shortages
(compras_faltantes_service.generate_sheet / add_to_sheet) as lines of origin
"Compra para inventario"; the sheet's unique bloqueo_activo index keeps it on
at most one active sheet. Nothing here moves stock or touches accounting.

States: Pendiente de gestionar (missing quantity / supplier / price) ->
Preparado para comprar -> Por comprar (on an active sheet) ; Descartada
(removed after having been on a sheet: kept for the sheet's history; a row
that never reached a sheet is simply deleted)."""

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, now_datetime

from fabergray_erp import compras_faltantes_service as svc

DOCTYPE = "Compra Bodega"
ESTADO_PENDIENTE = svc.ESTADO_PENDIENTE
ESTADO_PREPARADO = svc.ESTADO_PREPARADO
ESTADO_POR_COMPRAR = svc.ESTADO_POR_COMPRAR
ESTADO_DESCARTADA = "Descartada"
ESTADOS_EDITABLES = (ESTADO_PENDIENTE, ESTADO_PREPARADO)
ORIGEN_FALTANTE = "Faltante de pedido"
ORIGEN_BODEGA = "Compra para inventario"

VIEW_POR_GESTIONAR = "por_gestionar"
VIEW_EN_HOJA = "en_hoja"
VIEW_TODOS = "todos"
VIEWS = (VIEW_POR_GESTIONAR, VIEW_EN_HOJA, VIEW_TODOS)

MAX_CANTIDAD = 1_000_000
MAX_ROWS = 500


def _plan_state(doc):
	if flt(doc.cantidad) > 0 and doc.proveedor_texto and flt(doc.valor_unitario_estimado) > 0:
		return ESTADO_PREPARADO
	return ESTADO_PENDIENTE


def _parse_cantidad(value):
	if value in (None, ""):
		return 0.0
	text = str(value).strip().replace(" ", "")
	if "," in text:
		text = text.replace(".", "").replace(",", ".")
	try:
		qty = flt(float(text), 6)
	except ValueError:
		frappe.throw(_("La cantidad no es un número válido."))
	if qty < 0 or qty != qty:
		frappe.throw(_("La cantidad no puede ser negativa."))
	if qty > MAX_CANTIDAD:
		frappe.throw(_("La cantidad es demasiado alta."))
	return qty


def _available_by_item(item_codes, company):
	"""Inventory reference: Bin.actual_qty summed over the company's
	warehouses, ONE grouped query for the whole page."""
	item_codes = sorted({c for c in item_codes if c})
	if not item_codes:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT b.item_code, SUM(b.actual_qty)
		FROM `tabBin` b INNER JOIN `tabWarehouse` w ON w.name = b.warehouse
		WHERE b.item_code IN %(items)s AND w.company = %(company)s
		GROUP BY b.item_code
		""",
		{"items": tuple(item_codes), "company": company},
	)
	return {code: flt(qty) for code, qty in rows}


def _decorate(rows, company):
	available = _available_by_item([r.item_code for r in rows], company)
	out = []
	for r in rows:
		editable = r.estado in ESTADOS_EDITABLES and not r.hoja_activa
		valor = flt(r.valor_unitario_estimado)
		qty = flt(r.cantidad)
		selectable = editable and qty > 0 and bool(r.proveedor_texto) and valor > 0
		motivo = ""
		if r.hoja_activa:
			motivo = _("En la hoja {0}").format(r.hoja_activa)
		elif r.estado == ESTADO_DESCARTADA:
			motivo = _("Descartada")
		elif editable and not selectable:
			motivo = _("Falta cantidad, proveedor o valor unitario")
		out.append(
			{
				"name": r.name,
				"origen": ORIGEN_BODEGA,
				"item_code": r.item_code,
				"item_name": r.item_name,
				"stock_uom": r.stock_uom,
				"cantidad": qty,
				"disponible": available.get(r.item_code, 0.0),
				"proveedor_texto": r.proveedor_texto or "",
				"valor_unitario_estimado": valor,
				"valor_total_estimado": flt(qty * valor, 2),
				"estado": r.estado,
				"hoja_activa": r.hoja_activa,
				"editable": editable,
				"seleccionable": selectable,
				"eliminable": editable,
				"motivo": motivo,
				"creado_por_nombre": svc._user_fullname(r.creado_por) if r.creado_por else "",
				"creado_en_label": svc.fmt_bogota(r.creado_en) if r.creado_en else "",
				"modified": str(r.modified),
			}
		)
	return out


_FIELDS = """
	name, item_code, item_name, stock_uom, cantidad, proveedor_texto, proveedor_clave,
	valor_unitario_estimado, estado, hoja_activa, creado_por, creado_en, modified
"""


def list_rows(filters=None, start=0, page_length=50):
	filters = filters or {}
	company = svc._company()
	conds = ["company = %(company)s"]
	params = {"company": company}
	view = filters.get("view") if filters.get("view") in VIEWS else VIEW_POR_GESTIONAR
	if view == VIEW_POR_GESTIONAR:
		conds.append("estado IN %(editables)s AND IFNULL(hoja_activa, '') = ''")
		params["editables"] = ESTADOS_EDITABLES
	elif view == VIEW_EN_HOJA:
		conds.append("IFNULL(hoja_activa, '') != ''")
	else:
		conds.append("estado != %(descartada)s")
		params["descartada"] = ESTADO_DESCARTADA
	txt = str(filters.get("txt") or "").strip()[:140]
	if txt:
		conds.append("(item_name LIKE %(txt)s OR item_code LIKE %(txt)s OR proveedor_texto LIKE %(txt)s)")
		params["txt"] = f"%{txt}%"
	proveedor = str(filters.get("proveedor") or "").strip()
	if proveedor:
		conds.append("proveedor_clave LIKE %(prov)s")
		params["prov"] = f"%{svc.normalize_supplier(proveedor)}%"
	where = " AND ".join(conds)
	start = max(cint(start), 0)
	page_length = min(max(cint(page_length) or 50, 1), 200)
	total = frappe.db.sql(f"SELECT COUNT(*) FROM `tab{DOCTYPE}` WHERE {where}", params)[0][0]
	rows = frappe.db.sql(
		f"SELECT {_FIELDS} FROM `tab{DOCTYPE}` WHERE {where} ORDER BY creado_en DESC, name DESC LIMIT %(start)s, %(len)s",
		dict(params, start=start, len=page_length),
		as_dict=True,
	)
	return {"total": total, "rows": _decorate(rows, company)}


def summary():
	company = svc._company()
	rows = frappe.db.sql(
		f"""
		SELECT estado, IFNULL(hoja_activa, '') != '' AS en_hoja, COUNT(*) AS n,
			SUM(CASE WHEN estado = %(prep)s THEN cantidad * valor_unitario_estimado ELSE 0 END) AS presupuesto
		FROM `tab{DOCTYPE}` WHERE company = %(company)s GROUP BY estado, en_hoja
		""",
		{"company": company, "prep": ESTADO_PREPARADO},
		as_dict=True,
	)
	out = {"por_gestionar": 0, "preparados": 0, "en_hoja": 0, "presupuesto_preparado": 0.0}
	for r in rows:
		if cint(r.en_hoja):
			out["en_hoja"] += r.n
		elif r.estado == ESTADO_PENDIENTE:
			out["por_gestionar"] += r.n
		elif r.estado == ESTADO_PREPARADO:
			out["preparados"] += r.n
			out["presupuesto_preparado"] += flt(r.presupuesto)
	out["presupuesto_preparado"] = flt(out["presupuesto_preparado"], 2)
	return out


def search_products(txt, limit=20):
	"""Catalog search by name or code (enabled, non-template stock items)
	-- read only, for AGREGAR PRODUCTO."""
	txt = str(txt or "").strip()[:140]
	if len(txt) < 2:
		return []
	like = f"%{txt}%"
	rows = frappe.db.sql(
		"""
		SELECT name AS item_code, item_name, stock_uom FROM `tabItem`
		WHERE disabled = 0 AND has_variants = 0 AND is_stock_item = 1
			AND (item_name LIKE %(like)s OR name LIKE %(like)s)
		ORDER BY (name = %(txt)s) DESC, (item_name LIKE %(prefix)s) DESC, item_name
		LIMIT %(limit)s
		""",
		{"like": like, "txt": txt, "prefix": f"{txt}%", "limit": min(max(cint(limit), 1), 50)},
		as_dict=True,
	)
	company = svc._company()
	available = _available_by_item([r.item_code for r in rows], company)
	for r in rows:
		r["disponible"] = available.get(r.item_code, 0.0)
	return rows


def add_product(item_code):
	"""AGREGAR PRODUCTO: one planning row per product. If the product
	already has an open row (not on a sheet, not discarded) that row is
	returned instead -- never two rows of the same product to plan."""
	item_code = str(item_code or "").strip()
	item = frappe.db.get_value(
		"Item", item_code, ["name", "item_name", "stock_uom", "disabled", "has_variants", "is_stock_item"], as_dict=True
	)
	if not item or item.disabled or item.has_variants or not item.is_stock_item:
		frappe.throw(_("Selecciona un producto activo del catálogo."))
	company = svc._company()
	frappe.db.get_value("Item", item.name, "name", for_update=True)  # two adds of the same product serialize
	existing = frappe.db.sql(
		f"""SELECT name FROM `tab{DOCTYPE}` WHERE company = %(company)s AND item_code = %(item)s
			AND estado IN %(editables)s AND IFNULL(hoja_activa, '') = '' LIMIT 1""",
		{"company": company, "item": item.name, "editables": ESTADOS_EDITABLES},
	)
	if existing:
		return dict(row_result(existing[0][0]), ya_existia=True)
	now = now_datetime()
	doc = frappe.new_doc(DOCTYPE)
	doc.update(
		{
			"estado": ESTADO_PENDIENTE,
			"item_code": item.name,
			"item_name": item.item_name or item.name,
			"stock_uom": item.stock_uom,
			"cantidad": 0,
			"company": company,
			"creado_por": frappe.session.user,
			"creado_en": now,
			"actualizado_por": frappe.session.user,
			"actualizado_en": now,
		}
	)
	svc._insert(doc)
	return dict(row_result(doc.name), ya_existia=False)


def row_result(name):
	company = svc._company()
	rows = frappe.db.sql(f"SELECT {_FIELDS} FROM `tab{DOCTYPE}` WHERE name = %s", name, as_dict=True)
	return _decorate(rows, company)[0] if rows else None


def lock_rows(names):
	"""Lock the Compra Bodega rows in sorted order (after the shortages:
	reports -> Gestion -> Compra Bodega -> Hoja)."""
	names = sorted({str(n) for n in names if n})
	if not names:
		return set()
	return set(
		frappe.db.sql(
			f"SELECT name FROM `tab{DOCTYPE}` WHERE name IN %(names)s ORDER BY name FOR UPDATE",
			{"names": tuple(names)},
			pluck=True,
		)
	)


def locked_rows(names):
	if not names:
		return {}
	company = svc._company()
	rows = frappe.db.sql(
		f"SELECT {_FIELDS} FROM `tab{DOCTYPE}` WHERE name IN %(names)s AND company = %(company)s",
		{"names": tuple(names), "company": company},
		as_dict=True,
	)
	return {r["name"]: r for r in _decorate(rows, company)}


def save_rows(rows):
	"""rows: [{name, cantidad, proveedor_texto, valor_unitario_estimado,
	modified}] -- inline edit (Tab / Enter). Same rules as the shortages'
	save_plan: a row changed meanwhile by someone else (stale `modified`) or
	no longer editable is reported, not saved."""
	if not isinstance(rows, list) or not rows:
		frappe.throw(_("No hay filas para guardar."))
	if len(rows) > MAX_ROWS:
		frappe.throw(_("Máximo {0} filas por guardado.").format(MAX_ROWS))
	parsed = {}
	for raw in rows:
		if not isinstance(raw, dict) or not raw.get("name"):
			frappe.throw(_("Fila inválida."))
		proveedor = svc.clean_supplier(raw.get("proveedor_texto"))
		if len(proveedor) > svc.MAX_PROVEEDOR_LEN:
			frappe.throw(_("El proveedor admite máximo {0} caracteres.").format(svc.MAX_PROVEEDOR_LEN))
		parsed[str(raw["name"])] = {
			"cantidad": _parse_cantidad(raw.get("cantidad")),
			"proveedor": proveedor,
			"valor": svc._parse_valor(raw.get("valor_unitario_estimado")),
			"modified": raw.get("modified"),
		}
	fresh = locked_rows(lock_rows(parsed))
	saved, errors = [], []
	now = now_datetime()
	for name, value in parsed.items():
		row = fresh.get(name)
		if not row:
			errors.append({"name": name, "message": _("La compra de Bodega no existe.")})
			continue
		if not row["editable"]:
			errors.append({"name": name, "message": row["motivo"] or _("Esta compra ya no se puede editar.")})
			continue
		if value["modified"] and str(get_datetime(value["modified"])) != str(get_datetime(row["modified"])):
			errors.append({"name": name, "message": _("Otro usuario modificó esta fila. Se recargó."), "conflict": 1})
			continue
		doc = frappe.get_doc(DOCTYPE, name)
		doc.cantidad = value["cantidad"]
		doc.proveedor_texto = value["proveedor"] or None
		doc.proveedor_clave = svc.normalize_supplier(value["proveedor"]) or None
		doc.valor_unitario_estimado = value["valor"]
		doc.valor_total_estimado = flt(value["cantidad"] * value["valor"], 2)
		doc.estado = _plan_state(doc)
		doc.actualizado_por = frappe.session.user
		doc.actualizado_en = now
		svc._save(doc)
		saved.append(name)
	result = locked_rows(saved) if saved else {}
	return {"saved": [result[n] for n in saved if n in result], "errors": errors}


def delete_row(name):
	"""Remove a row that is NOT on an active sheet. One that never reached a
	sheet is deleted; one that was on a (voided) sheet is kept as Descartada
	so that sheet's history stays readable."""
	fresh = locked_rows(lock_rows([name]))
	row = fresh.get(str(name or ""))
	if not row:
		frappe.throw(_("La compra de Bodega no existe."), frappe.DoesNotExistError)
	if not row["eliminable"]:
		frappe.throw(row["motivo"] or _("Esta compra ya no se puede eliminar."))
	was_on_a_sheet = frappe.db.exists(svc.HOJA_LINEA_DOCTYPE, {"compra_bodega": row["name"]})
	doc = frappe.get_doc(DOCTYPE, row["name"])
	if was_on_a_sheet:
		doc.estado = ESTADO_DESCARTADA
		doc.descartada_por = frappe.session.user
		doc.descartada_en = now_datetime()
		svc._save(doc)
		return {"name": doc.name, "descartada": True}
	svc._authorize(doc)
	doc.flags.ignore_permissions = True
	doc.delete()
	return {"name": row["name"], "eliminada": True}

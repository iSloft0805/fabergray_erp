# -*- coding: utf-8 -*-
"""Centro de Faltantes y Compras -- Fase 1 (gestión + hoja de compras).

Purchase-planning layer ON TOP of Reporte de Faltante. The report keeps its
three operational states (Abierto / En Proceso / Resuelto) and every service
that depends on them (Bodega queue, resolved_shortage_service, remainder
Pick Lists, Completado masivo, shortage invoicing) is untouched: nothing in
this module ever writes a Reporte de Faltante, a Pick List, a Sales Order,
Bin, Stock Ledger Entry, GL Entry, Item Price or any invoice/Cartera record.

Documents (all written ONLY here, through the private token below -- Desk,
frappe.client and REST can never produce it, System Manager included):

- Gestion Faltante: 1:1 with each Reporte de Faltante (created/synced by the
  report's own on_update hook). Holds the two values the Jefe de Bodega types
  (free-text supplier, estimated unit cost) and the purchase-flow state.
- Hoja de Compras (+ Hoja de Compras Linea): a frozen selection handed to a
  buyer. Generating it NEVER closes a shortage and NEVER moves stock.

References to Reporte de Faltante / Sales Order / Pick List / Customer are
plain Data snapshots, never Link fields: a Link would make those documents
undeletable (frappe's link check) and change existing flows that delete a
draft Pick List.

Concurrency: lock order is always Reporte de Faltante rows first, then
Gestion Faltante rows (the report hook runs while the report row is already
locked by its own save, then locks the Gestion row) -- the same order in
every writer, so two writers never deadlock on each other. A shortage is in
at most ONE active sheet: checked under those locks AND enforced by the
unique index on Hoja de Compras Linea.bloqueo_activo.
"""

import re
import unicodedata
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, getdate, now_datetime

from erpnext import get_default_company

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

REPORT_DOCTYPE = "Reporte de Faltante"
GESTION_DOCTYPE = "Gestion Faltante"
HOJA_DOCTYPE = "Hoja de Compras"
HOJA_LINEA_DOCTYPE = "Hoja de Compras Linea"

REPORT_RESOLVED = "Resuelto"

ESTADO_PENDIENTE = "Pendiente de gestionar"
ESTADO_PREPARADO = "Preparado para comprar"
ESTADO_POR_COMPRAR = "Por comprar"
ESTADO_COMPRA_PARCIAL = "Compra parcial"
ESTADO_COMPRADO = "Comprado"
ESTADO_NO_CONSEGUIDO = "No conseguido"
ESTADO_PRODUCCION = "Enviado a producción"
ESTADO_PEND_RECEPCION = "Pendiente de recepción"
ESTADO_RECIBIDO_PARCIAL = "Recibido parcialmente"
ESTADO_SOLUCIONADO = "Solucionado"
ESTADOS_COMPRA = (
	ESTADO_PENDIENTE,
	ESTADO_PREPARADO,
	ESTADO_POR_COMPRAR,
	ESTADO_COMPRA_PARCIAL,
	ESTADO_COMPRADO,
	ESTADO_NO_CONSEGUIDO,
	ESTADO_PRODUCCION,
	ESTADO_PEND_RECEPCION,
	ESTADO_RECIBIDO_PARCIAL,
	ESTADO_SOLUCIONADO,
)
#: States in which the Jefe de Bodega may still edit supplier/cost.
ESTADOS_EDITABLES = (ESTADO_PENDIENTE, ESTADO_PREPARADO, ESTADO_NO_CONSEGUIDO)

# ---------------------------------------------------------------------------
# Areas: LÍQUIDOS / VARIOS. No Item Group / UOM marks a liquid on this site
# (2.756 products share "Fabrigray" + "Unidad"), so the rule is the FIRST
# word of the product name (approved): cuñete, galón, litro, botella,
# envase, muestra, esencia (singular or plural; "PROMO GALÓN ..." too).
# The SQL (filter) and Python (row label) patterns are the same rule --
# test_compras_faltantes_areas checks they agree on every real product.
# ---------------------------------------------------------------------------
AREA_LIQUIDOS = "liquidos"
AREA_VARIOS = "varios"
AREAS = (AREA_LIQUIDOS, AREA_VARIOS)
AREA_LIQUIDOS_SQL = (
	r"^(PROMO[[:space:]]+)?(CU.ETES?|GAL.N(ES)?|LITROS?|BOTELLAS?|ENVASES?|MUESTRAS?|ESENCIAS?)([^[:alnum:]]|$)"
)
_AREA_LIQUIDOS_RE = re.compile(
	r"^(PROMO\s+)?(CU.ETES?|GAL.N(ES)?|LITROS?|BOTELLAS?|ENVASES?|MUESTRAS?|ESENCIAS?)(\W|$)"
)


def area_of(item_name):
	return AREA_LIQUIDOS if _AREA_LIQUIDOS_RE.search((item_name or "").strip().upper()) else AREA_VARIOS

SOLUCION_OTRA_VIA = "Otra vía"

HOJA_POR_COMPRAR = "Por comprar"
HOJA_EN_COMPRA = "En compra"
HOJA_CERRADA = "Cerrada"
HOJA_ANULADA = "Anulada"

LINEA_PENDIENTE = "Pendiente"
LINEA_SOLUCIONADA = "Faltante solucionado"
LINEA_RETIRADA = "Retirada"

MANAGER_ROLES = ("Jefe de Bodega", "System Manager")
BUYER_ROLES = ("Comprador", "Jefe de Bodega")

MAX_PROVEEDOR_LEN = 140
MAX_VALOR_UNITARIO = 1_000_000_000
MAX_ROWS_PER_SAVE = 200
MAX_LINES_PER_SHEET = 500
MAX_OBSERVACIONES_LEN = 1000
MIN_MOTIVO_LEN = 5

BOGOTA = ZoneInfo("America/Bogota")


class GestionConflictError(frappe.ValidationError):
	pass


class SheetSelectionError(frappe.ValidationError):
	pass


class SheetStateError(frappe.ValidationError):
	pass


# ---------------------------------------------------------------------------
# Private write token
# ---------------------------------------------------------------------------

_SERVICE_TOKEN = object()


def _authorize(doc):
	doc.flags.compras_faltantes_token = _SERVICE_TOKEN
	for row in doc.get("lineas") or []:
		row.flags.compras_faltantes_token = _SERVICE_TOKEN
	return doc


def is_authorized(doc):
	return doc.flags.get("compras_faltantes_token") is _SERVICE_TOKEN


def _save(doc):
	_authorize(doc)
	doc.flags.ignore_permissions = True
	doc.save()
	return doc


def _insert(doc):
	_authorize(doc)
	doc.flags.ignore_permissions = True
	doc.insert()
	return doc


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def normalize_supplier(text):
	"""Grouping/autocomplete key for a free-text supplier: lower case, no
	accents, single spaces. Never creates or matches a Supplier record."""
	text = clean_supplier(text).lower()
	text = unicodedata.normalize("NFKD", text)
	text = "".join(c for c in text if not unicodedata.combining(c))
	return re.sub(r"\s+", " ", text).strip()


def clean_supplier(text):
	text = re.sub(r"\s+", " ", str(text or "")).strip()
	return text


def to_bogota(value):
	"""A naive datetime stored by Frappe (system time zone) as an aware
	America/Bogota datetime. The site's own time zone is never changed."""
	if not value:
		return None
	dt = get_datetime(value)
	system_tz = ZoneInfo(frappe.utils.get_system_timezone() or "America/Bogota")
	return dt.replace(tzinfo=system_tz).astimezone(BOGOTA)


def fmt_bogota(value):
	"""dd/mm/yyyy hh:mm a. m. -- America/Bogota."""
	dt = to_bogota(value)
	if not dt:
		return "—"
	suffix = "a. m." if dt.hour < 12 else "p. m."
	hour = dt.hour % 12 or 12
	return f"{dt.strftime('%d/%m/%Y')} {hour:02d}:{dt.minute:02d} {suffix}"


def fmt_money(value):
	"""$ 14.500 / $ 14.500,50 (Colombian grouping)."""
	value = flt(value, 2)
	negative = value < 0
	value = abs(value)
	whole = int(value)
	cents = int(round((value - whole) * 100))
	text = f"{whole:,}".replace(",", ".")
	if cents:
		text += f",{cents:02d}"
	return f"{'-' if negative else ''}$ {text}"


def fmt_qty(value):
	value = flt(value, 3)
	if value == int(value):
		return str(int(value))
	return f"{value:.3f}".rstrip("0").rstrip(".").replace(".", ",")


def _require_manager():
	if frappe.session.user == "Guest":
		raise frappe.PermissionError
	frappe.only_for(MANAGER_ROLES)


def _company():
	company = get_default_company()
	if not company:
		frappe.throw(_("No hay una empresa por defecto configurada."))
	return company


def _user_fullname(user):
	return frappe.utils.get_fullname(user) if user else ""


def _received_qty_by_report(report_names):
	"""Quantity already received for each report through the EXISTING
	Material Receipt flow (Stock Entry.fg_shortage_report, submitted only)
	-- the same relation api.jefe_bodega._bulk_received_qty() reads. Used
	only to know how much is still pending to buy."""
	if not report_names:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT se.fg_shortage_report AS reporte, SUM(sed.qty) AS qty
		FROM `tabStock Entry` se
		INNER JOIN `tabStock Entry Detail` sed ON sed.parent = se.name AND sed.parenttype = 'Stock Entry'
		WHERE se.docstatus = 1 AND se.purpose = 'Material Receipt'
			AND se.fg_shortage_report IN %(names)s
		GROUP BY se.fg_shortage_report
		""",
		{"names": tuple(report_names)},
		as_dict=True,
	)
	return {r.reporte: flt(r.qty) for r in rows}


def _active_work_orders(work_orders):
	"""Work Orders (of the given set) that still route their shortage to
	Producción -- such a shortage is never bought (production_service)."""
	from fabergray_erp import production_service

	return {wo for wo in set(filter(None, work_orders)) if production_service.is_active_work_order(wo)}


# ---------------------------------------------------------------------------
# Reporte de Faltante hooks (create/sync the 1:1 Gestion Faltante)
# ---------------------------------------------------------------------------


def _report_snapshot(report):
	customer, customer_name = None, None
	commercial_name = None
	if report.sales_order:
		customer, customer_name = frappe.db.get_value(
			"Sales Order", report.sales_order, ["customer", "customer_name"]
		) or (None, None)
		from fabergray_erp.sales_order_naming import root_commercial_name

		commercial_name = root_commercial_name(report.sales_order)
	item_name, stock_uom = frappe.db.get_value("Item", report.item_code, ["item_name", "stock_uom"]) or (
		report.item_code,
		None,
	)
	return {
		"reporte": report.name,
		"item_code": report.item_code,
		"item_name": item_name or report.item_code,
		"stock_uom": stock_uom,
		"qty_faltante": flt(report.qty_faltante),
		"warehouse": report.warehouse,
		"sales_order": report.sales_order,
		"commercial_name": commercial_name,
		"customer": customer,
		"customer_name": customer_name,
		"pick_list": report.pick_list,
		"reported_on": report.reported_on or report.creation,
		"reported_by": report.reported_by or report.owner,
	}


def _plan_state(gestion):
	"""Pendiente / Preparado from the two typed values."""
	if gestion.proveedor_texto and flt(gestion.valor_unitario_estimado) > 0:
		return ESTADO_PREPARADO
	return ESTADO_PENDIENTE


def on_report_update(doc, method=None):
	"""Reporte de Faltante on_update (also fires on insert): ensure its
	Gestion Faltante exists and mirror the report's state. Runs inside the
	report's own transaction, while the report row is already locked by its
	save -- then locks the Gestion row (documented lock order)."""
	name = frappe.db.get_value(GESTION_DOCTYPE, {"reporte": doc.name}, "name", for_update=True)
	if not name:
		gestion = frappe.new_doc(GESTION_DOCTYPE)
		gestion.update(_report_snapshot(doc))
		gestion.estado_reporte = doc.status
		gestion.estado_compra = ESTADO_SOLUCIONADO if doc.status == REPORT_RESOLVED else ESTADO_PENDIENTE
		if doc.status == REPORT_RESOLVED:
			gestion.solucion_via = SOLUCION_OTRA_VIA
		_insert(gestion)
		return

	gestion = frappe.get_doc(GESTION_DOCTYPE, name)
	changed = False
	if gestion.estado_reporte != doc.status:
		gestion.estado_reporte = doc.status
		changed = True
	if flt(gestion.qty_faltante) != flt(doc.qty_faltante):
		gestion.qty_faltante = flt(doc.qty_faltante)
		changed = True

	if doc.status == REPORT_RESOLVED and gestion.estado_compra != ESTADO_SOLUCIONADO:
		if gestion.hoja_activa:
			_release_line(gestion.hoja_activa, gestion.name, LINEA_SOLUCIONADA)
			gestion.hoja_activa = None
		gestion.estado_compra = ESTADO_SOLUCIONADO
		if not gestion.solucion_via:
			gestion.solucion_via = SOLUCION_OTRA_VIA
		changed = True
	elif doc.status != REPORT_RESOLVED and gestion.estado_compra == ESTADO_SOLUCIONADO:
		# Reopened (e.g. a receipt cancelled): back to planning.
		gestion.estado_compra = _plan_state(gestion)
		gestion.solucion_via = None
		changed = True

	if changed:
		_save(gestion)


def on_report_delete(doc, method=None):
	"""Reporte de Faltante after_delete (runs even with ignore_on_trash):
	drop its Gestion Faltante when it was never on a sheet. One that is on a
	sheet stays -- the sheet's frozen lines are history."""
	name = frappe.db.get_value(GESTION_DOCTYPE, {"reporte": doc.name}, "name")
	if not name:
		return
	if frappe.db.exists(HOJA_LINEA_DOCTYPE, {"gestion_faltante": name}):
		return
	frappe.db.delete(GESTION_DOCTYPE, {"name": name})


def _release_line(hoja_name, gestion_name, new_state):
	hoja = frappe.get_doc(HOJA_DOCTYPE, hoja_name, for_update=True)
	for line in hoja.lineas:
		if line.bloqueo_activo == gestion_name:
			line.bloqueo_activo = None
			line.estado_linea = new_state
	_save(hoja)


def backfill_open_reports(limit=None):
	"""Idempotent: creates the Gestion Faltante of every Abierto/En Proceso
	report that has none (Resuelto/historic reports are never touched).
	Returns how many were created."""
	names = frappe.db.sql(
		"""
		SELECT r.name FROM `tabReporte de Faltante` r
		LEFT JOIN `tabGestion Faltante` g ON g.reporte = r.name
		WHERE r.status IN ('Abierto', 'En Proceso') AND g.name IS NULL
		ORDER BY r.creation
		""" + (" LIMIT %d" % cint(limit) if limit else ""),
		pluck=True,
	)
	for name in names:
		report = frappe.get_doc(REPORT_DOCTYPE, name)
		on_report_update(report)
	return len(names)


# ---------------------------------------------------------------------------
# Gestión de faltantes -- list (server-side filters, search, pagination)
# ---------------------------------------------------------------------------

VIEW_POR_GESTIONAR = "por_gestionar"
VIEW_EN_HOJA = "en_hoja"
VIEW_ACTIVOS = "activos"
VIEW_SOLUCIONADOS = "solucionados"
VIEW_PRODUCCION = "produccion"
VIEWS = (VIEW_POR_GESTIONAR, VIEW_EN_HOJA, VIEW_ACTIVOS, VIEW_SOLUCIONADOS, VIEW_PRODUCCION)


def _where(filters, params):
	"""WHERE clause over g (Gestion Faltante) + r (Reporte de Faltante) + w
	(Warehouse). Every value is a bound parameter."""
	clauses = ["w.company = %(company)s"]
	params["company"] = _company()
	view = filters.get("view") if filters.get("view") in VIEWS else VIEW_POR_GESTIONAR
	if view == VIEW_POR_GESTIONAR:
		clauses.append("r.status != 'Resuelto'")
		clauses.append("g.estado_compra IN %(editables)s")
		params["editables"] = ESTADOS_EDITABLES
	elif view == VIEW_EN_HOJA:
		clauses.append("r.status != 'Resuelto'")
		clauses.append("IFNULL(g.hoja_activa, '') != ''")
	elif view == VIEW_ACTIVOS:
		clauses.append("r.status != 'Resuelto'")
	elif view == VIEW_SOLUCIONADOS:
		clauses.append("r.status = 'Resuelto'")
	elif view == VIEW_PRODUCCION:
		clauses.append("r.status != 'Resuelto'")
		clauses.append("g.estado_compra = %(en_produccion)s")
		params["en_produccion"] = ESTADO_PRODUCCION

	area = filters.get("area")
	if area in AREAS:
		clauses.append(
			"UPPER(TRIM(g.item_name)) " + ("REGEXP" if area == AREA_LIQUIDOS else "NOT REGEXP") + " %(area_re)s"
		)
		params["area_re"] = AREA_LIQUIDOS_SQL

	estado = filters.get("estado")
	if estado in ESTADOS_COMPRA:
		clauses.append("g.estado_compra = %(estado)s")
		params["estado"] = estado

	if filters.get("desde"):
		clauses.append("g.reported_on >= %(desde)s")
		params["desde"] = f"{getdate(filters['desde'])} 00:00:00"
	if filters.get("hasta"):
		clauses.append("g.reported_on <= %(hasta)s")
		params["hasta"] = f"{getdate(filters['hasta'])} 23:59:59"

	proveedor = (filters.get("proveedor") or "").strip()
	if proveedor:
		clauses.append("g.proveedor_clave LIKE %(proveedor)s")
		params["proveedor"] = f"%{normalize_supplier(proveedor)}%"

	txt = (filters.get("txt") or "").strip()[:140]
	if txt:
		like = f"%{txt}%"
		params["txt"] = like
		parts = [
			"g.item_name LIKE %(txt)s",
			"g.item_code LIKE %(txt)s",
			"g.customer_name LIKE %(txt)s",
			"g.commercial_name LIKE %(txt)s",
			"g.sales_order LIKE %(txt)s",
			"g.proveedor_texto LIKE %(txt)s",
			"g.reporte LIKE %(txt)s",
		]
		from fabergray_erp.search_utils import normalize_search_date

		date_query = normalize_search_date(txt)
		if date_query:
			parts.append("DATE(g.reported_on) = %(txt_date)s")
			params["txt_date"] = date_query
		clauses.append("(" + " OR ".join(parts) + ")")
	return " AND ".join(clauses)


_FROM = """
	FROM `tabGestion Faltante` g
	INNER JOIN `tabReporte de Faltante` r ON r.name = g.reporte
	INNER JOIN `tabWarehouse` w ON w.name = r.warehouse
"""

_ROW_FIELDS = """
	g.name, g.reporte, g.item_code, g.item_name, g.stock_uom, g.qty_faltante,
	g.sales_order, g.commercial_name, g.customer_name, g.reported_on,
	g.proveedor_texto, g.proveedor_clave, g.valor_unitario_estimado, g.estado_compra,
	g.hoja_activa, g.modified, r.status AS report_status, r.work_order,
	g.enviado_produccion_por, g.enviado_produccion_en, g.resultado_produccion, g.qty_fabricada
"""


def _decorate(rows):
	"""Pending quantity, totals, editability and the selectable flag."""
	received = _received_qty_by_report([r.reporte for r in rows])
	active_wo = _active_work_orders([r.work_order for r in rows])
	out = []
	for r in rows:
		pending = max(flt(r.qty_faltante) - received.get(r.reporte, 0.0), 0.0)
		en_produccion = bool(r.work_order and r.work_order in active_wo)
		resolved = r.report_status == REPORT_RESOLVED
		editable = (
			not resolved and not en_produccion and not r.hoja_activa and r.estado_compra in ESTADOS_EDITABLES
		)
		motivo = ""
		if resolved:
			motivo = _("Faltante solucionado")
		elif en_produccion:
			motivo = _("En producción ({0})").format(r.work_order)
		elif r.estado_compra == ESTADO_PRODUCCION:
			motivo = r.resultado_produccion or _("Enviado a producción")
		elif r.hoja_activa:
			motivo = _("En la hoja {0}").format(r.hoja_activa)
		elif pending <= 0:
			motivo = _("Sin cantidad pendiente")
		valor = flt(r.valor_unitario_estimado)
		selectable = editable and pending > 0 and bool(r.proveedor_texto) and valor > 0
		area = area_of(r.item_name)
		if editable and not selectable and not motivo:
			motivo = _("Falta proveedor o valor unitario")
		out.append(
			{
				"name": r.name,
				"reporte": r.reporte,
				"item_code": r.item_code,
				"item_name": r.item_name,
				"stock_uom": r.stock_uom,
				"customer_name": r.customer_name,
				"commercial_name": r.commercial_name or r.sales_order,
				"sales_order": r.sales_order,
				"reported_on": str(r.reported_on) if r.reported_on else None,
				"reported_on_label": fmt_bogota(r.reported_on),
				"qty_pendiente": pending,
				"proveedor_texto": r.proveedor_texto or "",
				"valor_unitario_estimado": valor,
				"valor_total_estimado": flt(pending * valor, 2),
				"estado_compra": r.estado_compra,
				"report_status": r.report_status,
				"hoja_activa": r.hoja_activa,
				"editable": editable,
				"seleccionable": selectable,
				"area": area,
				# LÍQUIDOS: may be sent to Producción (no supplier / price needed)
				"produccion": bool(editable and pending > 0 and area == AREA_LIQUIDOS),
				# back from "Enviado a producción" to the purchase plan
				# never once Producción registered fabrication for it
				"devolver_compra": bool(
					not resolved
					and not en_produccion
					and r.estado_compra == ESTADO_PRODUCCION
					and flt(r.qty_fabricada) <= 0
				),
				"qty_fabricada": flt(r.qty_fabricada),
				"qty_por_fabricar": max(flt(pending - flt(r.qty_fabricada), 6), 0.0),
				"enviado_produccion_label": (
					_("{0} · {1}").format(_user_fullname(r.enviado_produccion_por), fmt_bogota(r.enviado_produccion_en))
					if r.enviado_produccion_en and r.estado_compra == ESTADO_PRODUCCION
					else ""
				),
				"motivo": motivo,
				"modified": str(r.modified),
			}
		)
	return out


def list_gestiones(filters, start=0, page_length=20, agrupar=False):
	params = {}
	where = _where(filters, params)
	start = max(cint(start), 0)
	page_length = min(max(cint(page_length) or 20, 1), 100)
	params.update({"start": start, "page_length": page_length})

	if not agrupar:
		total = frappe.db.sql(f"SELECT COUNT(*) {_FROM} WHERE {where}", params)[0][0]
		rows = frappe.db.sql(
			f"SELECT {_ROW_FIELDS} {_FROM} WHERE {where} "
			"ORDER BY g.reported_on DESC, g.name DESC LIMIT %(start)s, %(page_length)s",
			params,
			as_dict=True,
		)
		return {"total": total, "rows": _decorate(rows), "groups": None}

	# Consolidated view: one group per (product, stock UOM) -- never two
	# units in the same group -- paginated over groups.
	total = frappe.db.sql(
		f"SELECT COUNT(*) FROM (SELECT 1 {_FROM} WHERE {where} GROUP BY g.item_code, g.stock_uom) t", params
	)[0][0]
	keys = frappe.db.sql(
		f"SELECT g.item_code, IFNULL(g.stock_uom, '') AS stock_uom, MAX(g.reported_on) AS last_on {_FROM} "
		f"WHERE {where} GROUP BY g.item_code, g.stock_uom "
		"ORDER BY last_on DESC, g.item_code LIMIT %(start)s, %(page_length)s",
		params,
		as_dict=True,
	)
	if not keys:
		return {"total": total, "rows": [], "groups": []}
	params["group_items"] = tuple({k.item_code for k in keys})
	members = frappe.db.sql(
		f"SELECT {_ROW_FIELDS} {_FROM} WHERE {where} AND g.item_code IN %(group_items)s "
		"ORDER BY g.reported_on ASC, g.name ASC",
		params,
		as_dict=True,
	)
	decorated = _decorate(members)
	by_key = {}
	for row in decorated:
		by_key.setdefault((row["item_code"], row["stock_uom"] or ""), []).append(row)
	groups = []
	for k in keys:
		children = by_key.get((k.item_code, k.stock_uom), [])
		if not children:
			continue
		suppliers = {c["proveedor_texto"] for c in children}
		values = {c["valor_unitario_estimado"] for c in children}
		groups.append(
			{
				"key": f"{k.item_code}|{k.stock_uom}",
				"item_code": k.item_code,
				"item_name": children[0]["item_name"],
				"stock_uom": k.stock_uom,
				"qty_pendiente": sum(c["qty_pendiente"] for c in children),
				"valor_total_estimado": flt(sum(c["valor_total_estimado"] for c in children), 2),
				"proveedor_texto": children[0]["proveedor_texto"] if len(suppliers) == 1 else None,
				"valor_unitario_estimado": children[0]["valor_unitario_estimado"] if len(values) == 1 else None,
				"clientes": len({c["customer_name"] for c in children}),
				"rows": children,
			}
		)
	return {"total": total, "rows": [], "groups": groups}


def selectable_names(filters, cap=MAX_LINES_PER_SHEET):
	"""Every SELECTABLE Gestion Faltante matching the filters (not only the
	visible page) -- "Seleccionar todos los preparados"."""
	params = {}
	where = _where(filters, params)
	params["cap"] = cint(cap) * 2
	rows = frappe.db.sql(
		f"SELECT {_ROW_FIELDS} {_FROM} WHERE {where} AND g.estado_compra = %(preparado)s "
		"ORDER BY g.reported_on ASC LIMIT %(cap)s",
		dict(params, preparado=ESTADO_PREPARADO),
		as_dict=True,
	)
	selected = [r for r in _decorate(rows) if r["seleccionable"]][: cint(cap)]
	return {
		"items": [
			{
				"name": r["name"],
				"total": r["valor_total_estimado"],
				"item_code": r["item_code"],
				"prov": (r["proveedor_texto"] or "").strip().lower(),
			}
			for r in selected
		],
		"presupuesto": flt(sum(r["valor_total_estimado"] for r in selected), 2),
		"limite": cint(cap),
	}


def summary():
	company = _company()
	rows = frappe.db.sql(
		f"""
		SELECT g.estado_compra, r.status AS report_status, COUNT(*) AS n,
			SUM(CASE WHEN g.estado_compra = %(preparado)s THEN g.valor_total_estimado ELSE 0 END) AS presupuesto
		{_FROM}
		WHERE w.company = %(company)s
		GROUP BY g.estado_compra, r.status
		""",
		{"company": company, "preparado": ESTADO_PREPARADO},
		as_dict=True,
	)
	out = {"abiertos": 0, "por_gestionar": 0, "preparados": 0, "por_comprar": 0, "en_produccion": 0, "presupuesto_preparado": 0.0}
	for r in rows:
		if r.report_status == REPORT_RESOLVED:
			continue
		out["abiertos"] += r.n
		if r.estado_compra == ESTADO_PRODUCCION:
			out["en_produccion"] += r.n
		if r.estado_compra in (ESTADO_PENDIENTE, ESTADO_NO_CONSEGUIDO):
			out["por_gestionar"] += r.n
		elif r.estado_compra == ESTADO_PREPARADO:
			out["preparados"] += r.n
			out["presupuesto_preparado"] += flt(r.presupuesto)
		elif r.estado_compra == ESTADO_POR_COMPRAR:
			out["por_comprar"] += r.n
	today = getdate(now_datetime())
	out["solucionados_hoy"] = frappe.db.sql(
		f"""
		SELECT COUNT(*) {_FROM}
		WHERE w.company = %(company)s AND r.status = 'Resuelto'
			AND r.modified >= %(start)s
		""",
		{"company": company, "start": f"{today} 00:00:00"},
	)[0][0]
	out["presupuesto_preparado"] = flt(out["presupuesto_preparado"], 2)
	# Tab counters: shortages still to manage (editable, open) per area.
	areas = frappe.db.sql(
		f"""
		SELECT (UPPER(TRIM(g.item_name)) REGEXP %(area_re)s) AS liquido, COUNT(*) AS n
		{_FROM}
		WHERE w.company = %(company)s AND r.status != 'Resuelto' AND g.estado_compra IN %(editables)s
		GROUP BY liquido
		""",
		{"company": company, "area_re": AREA_LIQUIDOS_SQL, "editables": ESTADOS_EDITABLES},
		as_dict=True,
	)
	out["por_area"] = {AREA_LIQUIDOS: 0, AREA_VARIOS: 0}
	for a in areas:
		out["por_area"][AREA_LIQUIDOS if cint(a.liquido) else AREA_VARIOS] += a.n
	return out


def supplier_suggestions(txt, limit=10):
	"""Distinct suppliers already typed (by normalized key), most used
	first -- autocomplete only, never a Supplier master."""
	key = normalize_supplier(txt)
	rows = frappe.db.sql(
		"""
		SELECT proveedor_clave, MAX(proveedor_texto) AS proveedor_texto, COUNT(*) AS n
		FROM `tabGestion Faltante`
		WHERE IFNULL(proveedor_clave, '') != '' AND proveedor_clave LIKE %(like)s
		GROUP BY proveedor_clave ORDER BY n DESC, proveedor_clave LIMIT %(limit)s
		""",
		{"like": f"%{key}%", "limit": min(max(cint(limit), 1), 20)},
		as_dict=True,
	)
	return [r.proveedor_texto for r in rows]


# ---------------------------------------------------------------------------
# Locks
# ---------------------------------------------------------------------------


def _lock_gestiones(names):
	"""Lock the reports (first) and then the Gestion rows, both in sorted
	order. Returns {gestion_name: gestion_row_dict} for the ones that exist."""
	names = sorted(set(names))
	if not names:
		return {}
	reportes = frappe.db.sql(
		"SELECT name, reporte FROM `tabGestion Faltante` WHERE name IN %(names)s", {"names": tuple(names)}, as_dict=True
	)
	report_names = sorted({r.reporte for r in reportes})
	if report_names:
		frappe.db.sql(
			"SELECT name FROM `tabReporte de Faltante` WHERE name IN %(names)s ORDER BY name FOR UPDATE",
			{"names": tuple(report_names)},
		)
	rows = frappe.db.sql(
		"SELECT name FROM `tabGestion Faltante` WHERE name IN %(names)s ORDER BY name FOR UPDATE",
		{"names": tuple(names)},
		pluck=True,
	)
	return set(rows)


def _locked_rows(names):
	"""Fresh (post-lock) view of the given Gestion rows, decorated."""
	if not names:
		return {}
	rows = frappe.db.sql(
		f"SELECT {_ROW_FIELDS}, w.company {_FROM} WHERE g.name IN %(names)s",
		{"names": tuple(names)},
		as_dict=True,
	)
	company = _company()
	rows = [r for r in rows if r.company == company]
	return {r["name"]: r for r in _decorate(rows)}


# ---------------------------------------------------------------------------
# Save the typed plan (supplier + estimated cost)
# ---------------------------------------------------------------------------


def _parse_valor(value):
	"""Numbers as-is; text in Colombian format too: "14.500", "$ 14.500",
	"14.500,50", "14500,5" (same rules as the Page's parse_money)."""
	if value in (None, ""):
		return 0.0
	if isinstance(value, (int, float)) and not isinstance(value, bool):
		number = float(value)
	else:
		text = re.sub(r"[$\s]", "", str(value))
		if not text:
			return 0.0
		if "," in text:
			text = text.replace(".", "").replace(",", ".")
		elif re.fullmatch(r"\d{1,3}(\.\d{3})+", text):
			text = text.replace(".", "")
		if not re.fullmatch(r"-?\d+(\.\d+)?", text):
			frappe.throw(_("El valor unitario no es un número válido."))
		number = float(text)
	if number != number or number < 0:  # NaN / negative
		frappe.throw(_("El valor unitario no puede ser negativo."))
	if number > MAX_VALOR_UNITARIO:
		frappe.throw(_("El valor unitario es demasiado alto."))
	return flt(number, 2)


def save_plan(rows):
	"""rows: [{name, proveedor_texto, valor_unitario_estimado, modified}].
	Each row is validated independently; a row edited meanwhile by someone
	else (stale `modified`) or no longer editable is reported, not saved.
	Never touches quantities."""
	if not isinstance(rows, list) or not rows:
		frappe.throw(_("No hay filas para guardar."))
	if len(rows) > MAX_ROWS_PER_SAVE:
		frappe.throw(_("Máximo {0} filas por guardado.").format(MAX_ROWS_PER_SAVE))
	parsed = {}
	for raw in rows:
		if not isinstance(raw, dict) or not raw.get("name"):
			frappe.throw(_("Fila inválida."))
		proveedor = clean_supplier(raw.get("proveedor_texto"))
		if len(proveedor) > MAX_PROVEEDOR_LEN:
			frappe.throw(_("El proveedor admite máximo {0} caracteres.").format(MAX_PROVEEDOR_LEN))
		parsed[str(raw["name"])] = {
			"proveedor": proveedor,
			"valor": _parse_valor(raw.get("valor_unitario_estimado")),
			"modified": raw.get("modified"),
		}

	existing = _lock_gestiones(parsed)
	fresh = _locked_rows(existing)
	saved, errors = [], []
	now = now_datetime()
	for name, value in parsed.items():
		row = fresh.get(name)
		if not row:
			errors.append({"name": name, "message": _("El faltante no existe.")})
			continue
		if not row["editable"]:
			errors.append({"name": name, "message": row["motivo"] or _("Este faltante ya no se puede editar.")})
			continue
		if value["modified"] and str(get_datetime(value["modified"])) != str(get_datetime(row["modified"])):
			errors.append(
				{"name": name, "message": _("Otro usuario modificó este faltante. Se recargó la fila."), "conflict": 1}
			)
			continue
		gestion = frappe.get_doc(GESTION_DOCTYPE, name)
		gestion.proveedor_texto = value["proveedor"] or None
		gestion.proveedor_clave = normalize_supplier(value["proveedor"]) or None
		gestion.valor_unitario_estimado = value["valor"]
		gestion.valor_total_estimado = flt(row["qty_pendiente"] * value["valor"], 2)
		gestion.estado_compra = _plan_state(gestion)
		gestion.actualizado_por = frappe.session.user
		gestion.actualizado_en = now
		_save(gestion)
		saved.append(name)

	result_rows = _locked_rows(saved) if saved else {}
	return {"saved": [result_rows[n] for n in saved if n in result_rows], "errors": errors}


# ---------------------------------------------------------------------------
# LÍQUIDOS -> Producción (reuses production_service.route_shortage, Fase 28.2)
# ---------------------------------------------------------------------------

MAX_PRODUCCION_POR_ENVIO = 200


def _administrative_state(report_names):
	"""{report: label}: the ADMINISTRATIVE side of the order (its Pick List
	completed / invoiced / still open in Bodega) -- never physical stock."""
	names = [n for n in report_names if n]
	if not names:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT r.name, pl.name AS pick_list, pl.docstatus, pl.fg_invoicing_status
		FROM `tabReporte de Faltante` r LEFT JOIN `tabPick List` pl ON pl.name = r.pick_list
		WHERE r.name IN %(names)s
		""",
		{"names": tuple(names)},
		as_dict=True,
	)
	out = {}
	for r in rows:
		if not r.pick_list:
			continue
		if r.fg_invoicing_status == "Facturado":
			out[r.name] = _("Pedido facturado ({0})").format(r.pick_list)
		elif r.docstatus == 1:
			out[r.name] = _("Completado administrativamente ({0})").format(r.pick_list)
		elif r.docstatus == 2:
			out[r.name] = _("Lista de alistamiento cancelada ({0})").format(r.pick_list)
		else:
			out[r.name] = _("Pendiente de completar en Bodega ({0})").format(r.pick_list)
	return out


def production_managed_reports(report_names):
	"""Open shortage reports whose management was handed to Producción
	("Enviado a producción"): administratively managed. With Bodega's
	"Completar pedidos sin importar inventario" ON, their line (0 picked) no
	longer blocks COMPLETAR PEDIDO -- the order closes with what was really
	picked; the product stays pending in Producción (never invented)."""
	names = sorted({n for n in (report_names or ()) if n})
	if not names:
		return set()
	return set(
		frappe.db.sql(
			"SELECT reporte FROM `tabGestion Faltante` WHERE reporte IN %(names)s AND estado_compra = %(prod)s",
			{"names": tuple(names), "prod": ESTADO_PRODUCCION},
			pluck=True,
		)
	)


def send_to_production(names):
	"""ENVIAR A PRODUCCIÓN, one or many LÍQUIDOS shortages, no supplier or
	price needed. For each one the EXISTING routing decides (never this
	module, never the client): production_service.route_shortage() --
	product with policy Manufacture + a valid BOM -> creates or reuses the
	native Work Order (submitted, skip_transfer: projections only, NO stock
	or GL movement) and the report goes En Proceso; anything else -> the
	reason is stored and NOTHING is created. Either way the shortage leaves
	the purchase list as "Enviado a producción" (approved "marcar y
	avisar") until Producción takes it or it is returned to purchase.
	Each shortage is independent (savepoint): one that fails is reported
	and the rest go on."""
	from fabergray_erp import production_service

	names = [str(n) for n in (names or []) if n]
	if not names:
		frappe.throw(_("Selecciona al menos un faltante."))
	if len(set(names)) > MAX_PRODUCCION_POR_ENVIO:
		frappe.throw(_("Máximo {0} faltantes por envío.").format(MAX_PRODUCCION_POR_ENVIO))
	existing = _lock_gestiones(names)
	fresh = _locked_rows(existing)
	company = _company()
	now = now_datetime()
	results = []
	for name in sorted(set(names)):
		row = fresh.get(name)
		if not row:
			results.append({"name": name, "ok": False, "message": _("El faltante no existe.")})
			continue
		base = {"name": name, "item_name": row["item_name"], "customer_name": row["customer_name"], "commercial_name": row["commercial_name"]}
		if not row["produccion"]:
			reason = row["motivo"] if not row["editable"] or row["qty_pendiente"] <= 0 else _("No es un producto de LÍQUIDOS.")
			results.append(dict(base, ok=False, message=reason or _("Este faltante no se puede enviar a producción.")))
			continue
		frappe.get_doc(REPORT_DOCTYPE, row["reporte"]).check_permission("write")
		savepoint = f"fg_prod_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(savepoint)
		try:
			routed = production_service.route_shortage(row["reporte"], company)
		except frappe.ValidationError as exc:
			frappe.db.rollback(save_point=savepoint)
			frappe.clear_last_message()
			results.append(dict(base, ok=False, message=str(exc) or _("No se pudo enviar a producción.")))
			continue
		if routed.get("work_order"):
			resultado = _("Orden de trabajo {0} ({1} {2})").format(
				routed["work_order"], fmt_qty(routed.get("allocated_qty")), row["stock_uom"] or ""
			).strip()
		elif routed.get("route") == "Blocked":
			resultado = _("Pendiente de configurar en Producción: {0}").format(routed.get("reason") or "")
		else:
			resultado = _("Pendiente de Producción: el producto no está configurado para fabricarse (sin lista de materiales).")
		gestion = frappe.get_doc(GESTION_DOCTYPE, name)  # fresh: the report hook may have saved it
		gestion.estado_compra = ESTADO_PRODUCCION
		gestion.enviado_produccion_por = frappe.session.user
		gestion.enviado_produccion_en = now
		gestion.resultado_produccion = resultado[:1000]
		gestion.actualizado_por = frappe.session.user
		gestion.actualizado_en = now
		_save(gestion)
		results.append(
			dict(base, ok=True, work_order=routed.get("work_order"), created_work_order=bool(routed.get("created_work_order")), message=resultado)
		)
	return {
		"results": results,
		"enviados": sum(1 for r in results if r["ok"]),
		"con_orden": sum(1 for r in results if r.get("work_order")),
		"errores": sum(1 for r in results if not r["ok"]),
	}


MAX_SOLICITUDES_PRODUCCION = 2000


def production_requests(company):
	"""SOLICITUDES DE BODEGA for the Producción Page (read only): every open
	shortage sent to production (with or without BOM / Work Order), ONE row
	per product + stock UOM -- never one per order -- with its orders,
	clients and Work Orders for traceability. Quantities are the pending
	quantity of each shortage (one report = one Gestion = counted once);
	Work Orders are only listed, never merged or edited."""
	rows = frappe.db.sql(
		f"""
		SELECT {_ROW_FIELDS} {_FROM}
		WHERE w.company = %(company)s AND r.status != 'Resuelto' AND g.estado_compra = %(prod)s
		ORDER BY g.reported_on ASC, g.name ASC
		LIMIT %(cap)s
		""",
		{"company": company, "prod": ESTADO_PRODUCCION, "cap": MAX_SOLICITUDES_PRODUCCION},
		as_dict=True,
	)
	work_order_of = {r.name: r.work_order for r in rows}
	admin = _administrative_state([r.reporte for r in rows])
	active = _active_work_orders(work_order_of.values())
	groups = {}
	for row in _decorate(rows):
		if row["qty_por_fabricar"] <= 0:
			continue  # fully fabricated: it left the list (see Completadas)
		key = (row["item_code"], row["stock_uom"] or "")
		g = groups.setdefault(
			key,
			{
				"key": "|".join(key),
				"item_code": row["item_code"],
				"item_name": row["item_name"],
				"stock_uom": row["stock_uom"],
				"qty": 0.0,
				"fabricado": 0.0,
				"pedidos": set(),
				"clientes": set(),
				"work_orders": set(),
				"sin_orden": 0,
				"desde": row["reported_on"],
				"rows": [],
			},
		)
		wo = work_order_of.get(row["name"]) if work_order_of.get(row["name"]) in active else None
		g["qty"] += flt(row["qty_por_fabricar"])
		g["fabricado"] += flt(row["qty_fabricada"])
		g["pedidos"].add(row["sales_order"] or row["reporte"])
		g["clientes"].add(row["customer_name"] or "")
		if wo:
			g["work_orders"].add(wo)
		else:
			g["sin_orden"] += 1
		g["rows"].append(
			{
				"reporte": row["reporte"],
				"commercial_name": row["commercial_name"],
				"customer_name": row["customer_name"],
				"qty": row["qty_por_fabricar"],
				"qty_fabricada": row["qty_fabricada"],
				"reported_on_label": row["reported_on_label"],
				"work_order": wo,
				"enviado": row["enviado_produccion_label"],
				# administrative progress (invoicing) vs physical availability
				"administrativo": admin.get(row["reporte"], _("Sin lista de alistamiento")),
				# physical side: made (or not), never "available": nothing
				# fabricated here is registered in inventory
				"fisico": _("Fabricado {0} · no registrado en inventario").format(fmt_qty(row["qty_fabricada"]))
				if flt(row["qty_fabricada"]) > 0
				else _("Pendiente de fabricar"),
			}
		)
	out = []
	for g in groups.values():
		out.append(
			dict(
				g,
				qty=flt(g["qty"], 6),
				fabricado=flt(g["fabricado"], 6),
				pedidos=len(g["pedidos"]),
				clientes=len({c for c in g["clientes"] if c}),
				work_orders=sorted(g["work_orders"]),
				estado=_("Pendiente de planificación") if g["sin_orden"] else _("Con orden de trabajo"),
			)
		)
	out.sort(key=lambda g: (g["sin_orden"] == 0, str(g["desde"] or ""), g["item_name"] or ""))
	return {
		"groups": out,
		"total_productos": len(out),
		"total_solicitudes": sum(len(g["rows"]) for g in out),
		"pendientes_planificacion": sum(1 for g in out if g["sin_orden"]),
	}


def return_to_purchase(names, motivo=None):
	"""Undo ENVIAR A PRODUCCIÓN when the product will not be made in-house
	(external purchase): back to the purchase plan (Pendiente / Preparado
	from its own supplier and price). Never when a Work Order is active --
	that one is cancelled in Producción first (its own native flow)."""
	names = [str(n) for n in (names or []) if n]
	if not names:
		frappe.throw(_("Selecciona al menos un faltante."))
	motivo = str(motivo or "").strip()[:MAX_OBSERVACIONES_LEN]
	existing = _lock_gestiones(names)
	fresh = _locked_rows(existing)
	now = now_datetime()
	returned, errors = [], []
	for name in sorted(set(names)):
		row = fresh.get(name)
		if not row:
			errors.append({"name": name, "message": _("El faltante no existe.")})
			continue
		if not row["devolver_compra"]:
			errors.append({"name": name, "message": row["motivo"] or _("Este faltante no está en producción.")})
			continue
		gestion = frappe.get_doc(GESTION_DOCTYPE, name)
		gestion.estado_compra = _plan_state(gestion)
		previous = gestion.resultado_produccion or ""
		gestion.resultado_produccion = (
			_("Devuelto a compra por {0} el {1}{2}. Antes: {3}").format(
				_user_fullname(frappe.session.user), fmt_bogota(now), f" ({motivo})" if motivo else "", previous
			)
		)[:1000]
		gestion.actualizado_por = frappe.session.user
		gestion.actualizado_en = now
		_save(gestion)
		returned.append(name)
	result_rows = _locked_rows(returned) if returned else {}
	return {"returned": [result_rows[n] for n in returned if n in result_rows], "errors": errors}


# ---------------------------------------------------------------------------
# Buyers
# ---------------------------------------------------------------------------


def buyer_candidates():
	rows = frappe.db.sql(
		"""
		SELECT DISTINCT u.name, u.full_name
		FROM `tabUser` u INNER JOIN `tabHas Role` hr ON hr.parent = u.name AND hr.parenttype = 'User'
		WHERE u.enabled = 1 AND u.user_type = 'System User' AND hr.role IN %(roles)s
			AND u.name NOT IN ('Administrator', 'Guest')
		ORDER BY u.full_name
		""",
		{"roles": BUYER_ROLES},
		as_dict=True,
	)
	out = []
	for r in rows:
		roles = set(frappe.get_roles(r.name))
		out.append(
			{
				"user": r.name,
				"full_name": r.full_name or r.name,
				"rol": "Comprador" if "Comprador" in roles else "Jefe de Bodega",
			}
		)
	return out


def _validate_buyer(user):
	if not user:
		return None
	if not frappe.db.get_value("User", {"name": user, "enabled": 1, "user_type": "System User"}):
		frappe.throw(_("El comprador seleccionado no existe o está inactivo."))
	if not set(frappe.get_roles(user)) & set(BUYER_ROLES):
		frappe.throw(_("El usuario seleccionado no tiene el rol Comprador."))
	return user


# ---------------------------------------------------------------------------
# Generate / void / reassign a purchase sheet
# ---------------------------------------------------------------------------


ORIGEN_FALTANTE = "Faltante de pedido"
ORIGEN_BODEGA = "Compra para inventario"


def _is_bodega(line):
	return (line.get("origen") or ORIGEN_FALTANTE) == ORIGEN_BODEGA


def _set_sheet_totals(hoja):
	lines = [line for line in hoja.lineas if line.estado_linea != LINEA_RETIRADA]
	hoja.presupuesto_total, hoja.resumen_unidades, hoja.total_referencias, hoja.total_proveedores = _sheet_totals(lines)
	hoja.total_bodega = flt(sum(flt(line.valor_total) for line in lines if _is_bodega(line)), 2)
	hoja.total_faltantes = flt(flt(hoja.presupuesto_total) - flt(hoja.total_bodega), 2)
	hoja.total_lineas = len(lines)


def _sheet_totals(lines):
	presupuesto = flt(sum(flt(line.valor_total) for line in lines), 2)
	por_unidad = {}
	for line in lines:
		uom = line.stock_uom or "UND"
		por_unidad[uom] = por_unidad.get(uom, 0.0) + flt(line.cantidad)
	resumen = " · ".join(f"{fmt_qty(q)} {u}" for u, q in sorted(por_unidad.items(), key=lambda x: -x[1]))
	referencias = len(_consolidate(lines))
	proveedores = len({line.proveedor_clave for line in lines})
	return presupuesto, resumen, referencias, proveedores


def _consolidate(lines):
	"""Printed rows: same product + unit + supplier + unit cost become one
	row (never two different units, suppliers or prices) -- shortage lines
	and Bodega replenishment lines alike: 25 for orders + 50 for stock = one
	row of 75. The lines themselves stay separate (the distribution per
	origin / order is kept for the buyer and reception phases)."""
	rows = {}
	for line in lines:
		key = (line.proveedor_clave, line.item_code, line.stock_uom or "", flt(line.valor_unitario, 2))
		rows.setdefault(key, []).append(line)
	return rows


def generate_sheet(gestiones, comprador=None, observaciones=None, client_request_id=None, compras_bodega=None):
	"""ONE sheet for shortages of orders (gestiones) and/or Bodega
	replenishment (compras_bodega). Never closes a shortage, never moves
	stock or accounting."""
	from fabergray_erp import compras_bodega_service as bsvc

	gestiones = sorted({str(g) for g in (gestiones or []) if g}) if isinstance(gestiones, list) else []
	compras_bodega = sorted({str(c) for c in (compras_bodega or []) if c}) if isinstance(compras_bodega, list) else []
	if not gestiones and not compras_bodega:
		frappe.throw(_("Selecciona al menos un faltante o una compra para Bodega."), SheetSelectionError)
	if len(gestiones) + len(compras_bodega) > MAX_LINES_PER_SHEET:
		frappe.throw(_("Una hoja admite máximo {0} líneas.").format(MAX_LINES_PER_SHEET), SheetSelectionError)
	client_request_id = (str(client_request_id or "").strip() or None)
	if client_request_id and len(client_request_id) > 140:
		frappe.throw(_("Id de solicitud inválido."))
	observaciones = (str(observaciones or "").strip())[:MAX_OBSERVACIONES_LEN] or None
	comprador = _validate_buyer((comprador or "").strip() or None)

	# Idempotency: a repeated request (double click, retry) returns the sheet
	# the first one created.
	if client_request_id:
		existing = frappe.db.get_value(
			HOJA_DOCTYPE, {"client_request_id": client_request_id}, ["name", "generada_por"], as_dict=True
		)
		if existing:
			if existing.generada_por != frappe.session.user:
				frappe.throw(_("Id de solicitud inválido."), frappe.PermissionError)
			return sheet_result(existing.name, repeated=True)

	locked = _lock_gestiones(gestiones)
	fresh = _locked_rows(locked)
	fresh_bodega = bsvc.locked_rows(bsvc.lock_rows(compras_bodega))
	problems = []
	for name in gestiones:
		row = fresh.get(name)
		if not row:
			problems.append(_("{0}: el faltante no existe.").format(name))
		elif not row["seleccionable"]:
			problems.append(f"{row['item_name']} ({row['customer_name'] or '—'}): {row['motivo']}")
	for name in compras_bodega:
		row = fresh_bodega.get(name)
		if not row:
			problems.append(_("{0}: la compra para Bodega no existe.").format(name))
		elif not row["seleccionable"]:
			problems.append(f"{row['item_name']} ({_('Bodega')}): {row['motivo']}")
	if problems:
		shown = problems[:10]
		more = len(problems) - len(shown)
		message = _("No se generó la hoja. Revisa estos faltantes:") + "<br>• " + "<br>• ".join(
			frappe.utils.escape_html(p) for p in shown
		)
		if more:
			message += "<br>" + _("…y {0} más.").format(more)
		frappe.throw(message, SheetSelectionError)

	ordered = sorted(
		(fresh[n] for n in gestiones),
		key=lambda r: (normalize_supplier(r["proveedor_texto"]), r["item_name"] or "", r["customer_name"] or "", r["name"]),
	)
	now = now_datetime()
	hoja = frappe.new_doc(HOJA_DOCTYPE)
	hoja.estado = HOJA_POR_COMPRAR
	hoja.generada_por = frappe.session.user
	hoja.generada_por_nombre = _user_fullname(frappe.session.user)
	hoja.generada_en = now
	hoja.observaciones = observaciones
	hoja.client_request_id = client_request_id
	if comprador:
		hoja.comprador = comprador
		hoja.comprador_nombre = _user_fullname(comprador)
		hoja.comprador_asignado_por = frappe.session.user
		hoja.comprador_asignado_en = now
	snapshot = {
		r.name: r
		for r in frappe.get_all(
			GESTION_DOCTYPE,
			filters={"name": ["in", gestiones or [""]]},
			fields=["name", "customer", "reported_on"],
		)
	}
	_append_bodega_lines(hoja, [fresh_bodega[n] for n in compras_bodega])
	for row in ordered:
		valor = flt(row["valor_unitario_estimado"], 2)
		hoja.append(
			"lineas",
			{
				"gestion_faltante": row["name"],
				"reporte": row["reporte"],
				"bloqueo_activo": row["name"],
				"estado_linea": LINEA_PENDIENTE,
				"item_code": row["item_code"],
				"item_name": row["item_name"],
				"stock_uom": row["stock_uom"],
				"cantidad": row["qty_pendiente"],
				"proveedor_texto": row["proveedor_texto"],
				"proveedor_clave": normalize_supplier(row["proveedor_texto"]),
				"valor_unitario": valor,
				"valor_total": flt(row["qty_pendiente"] * valor, 2),
				"sales_order": row["sales_order"],
				"commercial_name": row["commercial_name"],
				"customer": snapshot[row["name"]].customer,
				"customer_name": row["customer_name"],
				"reported_on": snapshot[row["name"]].reported_on,
				"origen": ORIGEN_FALTANTE,
			},
		)
	hoja.lineas.sort(key=lambda line: (line.proveedor_clave or "", line.item_name or "", 0 if not _is_bodega(line) else 1, line.customer_name or ""))
	for idx, line in enumerate(hoja.lineas, start=1):
		line.idx = idx
	_set_sheet_totals(hoja)
	try:
		_insert(hoja)
	except frappe.UniqueValidationError:
		frappe.throw(
			_("Uno de los productos ya está en otra hoja activa. Actualiza la lista e inténtalo de nuevo."),
			SheetSelectionError,
		)
	_mark_bodega_on_sheet(hoja.name, compras_bodega)

	for row in ordered:
		gestion = frappe.get_doc(GESTION_DOCTYPE, row["name"])
		gestion.hoja_activa = hoja.name
		gestion.estado_compra = ESTADO_POR_COMPRAR
		gestion.valor_total_estimado = flt(row["qty_pendiente"] * flt(row["valor_unitario_estimado"]), 2)
		_save(gestion)
	return sheet_result(hoja.name)


def _append_bodega_lines(hoja, rows, added_by=None, added_on=None):
	for row in rows:
		valor = flt(row["valor_unitario_estimado"], 2)
		hoja.append(
			"lineas",
			{
				"origen": ORIGEN_BODEGA,
				"compra_bodega": row["name"],
				"bloqueo_activo": row["name"],  # unique: never on two active sheets
				"estado_linea": LINEA_PENDIENTE,
				"item_code": row["item_code"],
				"item_name": row["item_name"],
				"stock_uom": row["stock_uom"],
				"cantidad": row["cantidad"],
				"proveedor_texto": row["proveedor_texto"],
				"proveedor_clave": normalize_supplier(row["proveedor_texto"]),
				"valor_unitario": valor,
				"valor_total": flt(flt(row["cantidad"]) * valor, 2),
				"agregada_por": added_by,
				"agregada_en": added_on,
			},
		)


def _mark_bodega_on_sheet(hoja_name, names):
	from fabergray_erp import compras_bodega_service as bsvc

	for name in names:
		doc = frappe.get_doc(bsvc.DOCTYPE, name)
		doc.hoja_activa = hoja_name
		doc.estado = bsvc.ESTADO_POR_COMPRAR
		doc.valor_total_estimado = flt(flt(doc.cantidad) * flt(doc.valor_unitario_estimado), 2)
		_save(doc)


def editable_sheets():
	"""Sheets that may still receive Bodega replenishment: "Por comprar"
	(nothing bought on them yet), newest first."""
	rows = frappe.get_all(
		HOJA_DOCTYPE,
		filters={"estado": HOJA_POR_COMPRAR},
		fields=["name", "generada_en", "comprador_nombre", "presupuesto_total", "total_lineas"],
		order_by="generada_en desc",
		limit_page_length=50,
	)
	return [
		{
			"name": r.name,
			"generada_en_label": fmt_bogota(r.generada_en),
			"comprador_nombre": r.comprador_nombre or "",
			"presupuesto_total": flt(r.presupuesto_total),
			"total_lineas": cint(r.total_lineas),
		}
		for r in rows
	]


def add_to_sheet(name, compras_bodega, observacion=None):
	"""Authorized, audited addition of Bodega replenishment to a sheet that
	is still "Por comprar" (never one in purchase, closed or voided). The new
	lines record who / when; the sheet gets a comment; totals recomputed."""
	from fabergray_erp import compras_bodega_service as bsvc

	compras_bodega = sorted({str(c) for c in (compras_bodega or []) if c})
	if not compras_bodega:
		frappe.throw(_("Selecciona al menos una compra para Bodega."), SheetSelectionError)
	if not frappe.db.exists(HOJA_DOCTYPE, name):
		frappe.throw(_("La hoja {0} no existe.").format(name), frappe.DoesNotExistError)
	fresh = bsvc.locked_rows(bsvc.lock_rows(compras_bodega))
	hoja = frappe.get_doc(HOJA_DOCTYPE, name, for_update=True)
	if hoja.estado != HOJA_POR_COMPRAR:
		frappe.throw(
			_("Solo se puede agregar a una hoja «Por comprar». La hoja {0} está «{1}».").format(hoja.name, hoja.estado),
			SheetStateError,
		)
	problems = []
	for n in compras_bodega:
		row = fresh.get(n)
		if not row:
			problems.append(_("{0}: la compra para Bodega no existe.").format(n))
		elif not row["seleccionable"]:
			problems.append(f"{row['item_name']}: {row['motivo']}")
	if problems:
		frappe.throw(_("No se agregó nada a la hoja:") + "<br>• " + "<br>• ".join(frappe.utils.escape_html(p) for p in problems[:10]), SheetSelectionError)
	if len(hoja.lineas) + len(compras_bodega) > MAX_LINES_PER_SHEET:
		frappe.throw(_("Una hoja admite máximo {0} líneas.").format(MAX_LINES_PER_SHEET), SheetSelectionError)
	now = now_datetime()
	_append_bodega_lines(hoja, [fresh[n] for n in compras_bodega], frappe.session.user, now)
	_set_sheet_totals(hoja)
	try:
		_save(hoja)
	except frappe.UniqueValidationError:
		frappe.throw(_("Una de las compras ya está en otra hoja activa. Actualiza la lista."), SheetSelectionError)
	_mark_bodega_on_sheet(hoja.name, compras_bodega)
	hoja.add_comment(
		"Info",
		_("{0} agregó {1} compra(s) para el inventario de Bodega ({2}){3}.").format(
			_user_fullname(frappe.session.user),
			len(compras_bodega),
			", ".join(fresh[n]["item_name"] for n in compras_bodega)[:500],
			f" — {str(observacion).strip()[:300]}" if observacion and str(observacion).strip() else "",
		),
	)
	return sheet_result(hoja.name)


def sheet_result(name, repeated=False):
	hoja = frappe.get_doc(HOJA_DOCTYPE, name)
	return {
		"name": hoja.name,
		"estado": hoja.estado,
		"comprador": hoja.comprador,
		"comprador_nombre": hoja.comprador_nombre,
		"generada_en_label": fmt_bogota(hoja.generada_en),
		"total_lineas": hoja.total_lineas,
		"total_referencias": hoja.total_referencias,
		"total_proveedores": hoja.total_proveedores,
		"presupuesto_total": flt(hoja.presupuesto_total),
		"total_faltantes": flt(hoja.total_faltantes),
		"total_bodega": flt(hoja.total_bodega),
		"resumen_unidades": hoja.resumen_unidades,
		"repeated": bool(repeated),
	}


def void_sheet(name, motivo):
	motivo = (str(motivo or "").strip())[:MAX_OBSERVACIONES_LEN]
	if len(motivo) < MIN_MOTIVO_LEN:
		frappe.throw(_("Escribe el motivo de la anulación (mínimo {0} caracteres).").format(MIN_MOTIVO_LEN))
	if not frappe.db.exists(HOJA_DOCTYPE, name):
		frappe.throw(_("La hoja {0} no existe.").format(name), frappe.DoesNotExistError)
	from fabergray_erp import compras_bodega_service as bsvc

	active = frappe.get_all(
		HOJA_LINEA_DOCTYPE,
		filters={"parent": name, "parenttype": HOJA_DOCTYPE, "bloqueo_activo": ["is", "set"]},
		fields=["gestion_faltante", "compra_bodega"],
	)
	_lock_gestiones([x.gestion_faltante for x in active if x.gestion_faltante])
	bsvc.lock_rows([x.compra_bodega for x in active if x.compra_bodega])
	hoja = frappe.get_doc(HOJA_DOCTYPE, name, for_update=True)
	if hoja.estado != HOJA_POR_COMPRAR:
		frappe.throw(
			_("Solo se puede anular una hoja «Por comprar» (sin compras registradas). Estado actual: {0}.").format(
				hoja.estado
			),
			SheetStateError,
		)
	released, released_bodega = [], []
	for line in hoja.lineas:
		if line.bloqueo_activo:
			(released_bodega if _is_bodega(line) else released).append(line.bloqueo_activo)
			line.bloqueo_activo = None
			line.estado_linea = LINEA_RETIRADA
	hoja.estado = HOJA_ANULADA
	hoja.anulada_por = frappe.session.user
	hoja.anulada_en = now_datetime()
	hoja.motivo_anulacion = motivo
	_save(hoja)
	for gestion_name in released:
		gestion = frappe.get_doc(GESTION_DOCTYPE, gestion_name)
		if gestion.hoja_activa == hoja.name:
			gestion.hoja_activa = None
			if gestion.estado_compra == ESTADO_POR_COMPRAR:
				gestion.estado_compra = _plan_state(gestion)
			_save(gestion)
	# Bodega replenishment goes back to its own planning (same quantity,
	# supplier and price), ready to be put on another sheet.
	for compra_name in released_bodega:
		compra = frappe.get_doc(bsvc.DOCTYPE, compra_name)
		if compra.hoja_activa == hoja.name:
			compra.hoja_activa = None
			if compra.estado == bsvc.ESTADO_POR_COMPRAR:
				compra.estado = bsvc._plan_state(compra)
			_save(compra)
	return sheet_result(hoja.name)


def assign_buyer(name, comprador):
	comprador = _validate_buyer((comprador or "").strip() or None)
	if not comprador:
		frappe.throw(_("Selecciona un comprador."))
	if not frappe.db.exists(HOJA_DOCTYPE, name):
		frappe.throw(_("La hoja {0} no existe.").format(name), frappe.DoesNotExistError)
	hoja = frappe.get_doc(HOJA_DOCTYPE, name, for_update=True)
	if hoja.estado not in (HOJA_POR_COMPRAR, HOJA_EN_COMPRA):
		frappe.throw(_("No se puede cambiar el comprador de una hoja {0}.").format(hoja.estado.lower()), SheetStateError)
	hoja.comprador = comprador
	hoja.comprador_nombre = _user_fullname(comprador)
	hoja.comprador_asignado_por = frappe.session.user
	hoja.comprador_asignado_en = now_datetime()
	_save(hoja)
	return sheet_result(hoja.name)


def list_sheets(filters, start=0, page_length=20):
	params = {"start": max(cint(start), 0), "page_length": min(max(cint(page_length) or 20, 1), 100)}
	clauses = ["1=1"]
	estado = filters.get("estado")
	if estado in (HOJA_POR_COMPRAR, HOJA_EN_COMPRA, HOJA_CERRADA, HOJA_ANULADA):
		clauses.append("h.estado = %(estado)s")
		params["estado"] = estado
	txt = (filters.get("txt") or "").strip()[:140]
	if txt:
		params["txt"] = f"%{txt}%"
		clauses.append(
			"(h.name LIKE %(txt)s OR h.comprador_nombre LIKE %(txt)s OR EXISTS (SELECT 1 FROM `tabHoja de Compras Linea` l "
			"WHERE l.parent = h.name AND (l.item_name LIKE %(txt)s OR l.customer_name LIKE %(txt)s "
			"OR l.proveedor_texto LIKE %(txt)s OR l.commercial_name LIKE %(txt)s)))"
		)
	if filters.get("desde"):
		clauses.append("h.generada_en >= %(desde)s")
		params["desde"] = f"{getdate(filters['desde'])} 00:00:00"
	if filters.get("hasta"):
		clauses.append("h.generada_en <= %(hasta)s")
		params["hasta"] = f"{getdate(filters['hasta'])} 23:59:59"
	where = " AND ".join(clauses)
	total = frappe.db.sql(f"SELECT COUNT(*) FROM `tabHoja de Compras` h WHERE {where}", params)[0][0]
	rows = frappe.db.sql(
		f"""
		SELECT h.name, h.estado, h.comprador, h.comprador_nombre, h.generada_por_nombre, h.generada_en,
			h.total_lineas, h.total_referencias, h.total_proveedores, h.presupuesto_total, h.resumen_unidades
		FROM `tabHoja de Compras` h WHERE {where}
		ORDER BY h.generada_en DESC, h.name DESC LIMIT %(start)s, %(page_length)s
		""",
		params,
		as_dict=True,
	)
	for r in rows:
		r["generada_en_label"] = fmt_bogota(r.generada_en)
		r["presupuesto_total"] = flt(r.presupuesto_total)
		r["generada_en"] = str(r.generada_en)
	return {"total": total, "rows": rows}


# ---------------------------------------------------------------------------
# Print (HTML/PDF) -- pure presentation over the frozen lines
# ---------------------------------------------------------------------------

PDF_TEMPLATE = "fabergray_erp/templates/hoja_compras_pdf.html"
PDF_OPTIONS = {"page-size": "Letter", "orientation": "Portrait", "margin-top": "8mm", "margin-bottom": "9mm", "margin-left": "8mm", "margin-right": "8mm"}


def print_context(hoja, anexo=False):
	"""Compact sheet: suppliers in order, ONE row per product + unit + price
	of each supplier with the quantity for orders (faltantes), for Bodega and
	the total; subtotal per supplier and per origin, grand total. The
	per-customer detail is only printed as the optional annex."""
	lines = [line for line in hoja.lineas if line.estado_linea != LINEA_RETIRADA]
	consolidated = _consolidate(lines)
	suppliers = {}
	for key, group in consolidated.items():
		suppliers.setdefault(key[0], []).append(group)
	blocks, annex = [], []
	number = 0
	for supplier_key in sorted(suppliers, key=lambda k: (k or "")):
		groups = sorted(suppliers[supplier_key], key=lambda g: (g[0].item_name or "", g[0].item_code))
		rows = []
		subtotal = 0.0
		for group in groups:
			number += 1
			first = group[0]
			qty_f = sum(flt(line.cantidad) for line in group if not _is_bodega(line))
			qty_b = sum(flt(line.cantidad) for line in group if _is_bodega(line))
			total = flt(sum(flt(line.valor_total) for line in group), 2)
			subtotal += total
			solved = [line for line in group if not _is_bodega(line)]
			row = {
				"n": number,
				"item_name": first.item_name or first.item_code,
				"item_code": first.item_code,
				"uom": first.stock_uom or "",
				"qty_faltantes": fmt_qty(qty_f) if qty_f else "",
				"qty_bodega": fmt_qty(qty_b) if qty_b else "",
				"qty": fmt_qty(qty_f + qty_b),
				"valor_unitario": fmt_money(first.valor_unitario),
				"total": fmt_money(total),
				"solucionado": bool(solved) and not qty_b and all(line.estado_linea == LINEA_SOLUCIONADA for line in solved),
			}
			rows.append(row)
			if anexo and solved:
				annex.append(dict(row, proveedor=first.proveedor_texto, clientes=_customer_breakdown(solved)))
		blocks.append(
			{
				"proveedor": groups[0][0].proveedor_texto,
				"referencias": len(rows),
				"subtotal": fmt_money(subtotal),
				"rows": rows,
			}
		)
	total_bodega = flt(sum(flt(line.valor_total) for line in lines if _is_bodega(line)), 2)
	total_faltantes = flt(sum(flt(line.valor_total) for line in lines if not _is_bodega(line)), 2)
	return {
		"hoja": hoja,
		"blocks": blocks,
		"annex": annex,
		"anexo": bool(anexo),
		"generada_en": fmt_bogota(hoja.generada_en),
		"generada_por": hoja.generada_por_nombre or hoja.generada_por,
		"comprador": hoja.comprador_nombre or "",
		"presupuesto": fmt_money(hoja.presupuesto_total),
		"total_faltantes": fmt_money(total_faltantes),
		"total_bodega": fmt_money(total_bodega),
		"referencias": hoja.total_referencias,
		"proveedores": hoja.total_proveedores,
		"unidades": hoja.resumen_unidades,
		"anulada": hoja.estado == HOJA_ANULADA,
		"anulada_en": fmt_bogota(hoja.anulada_en) if hoja.anulada_en else "",
		"impreso_en": fmt_bogota(now_datetime()),
	}


def _customer_breakdown(group):
	"""One entry per (customer, order) inside a printed row -- two shortages
	of the same order line are summed, never listed twice."""
	out = {}
	for line in group:
		key = (line.customer_name or "—", line.commercial_name or line.sales_order or "")
		entry = out.setdefault(key, {"customer_name": key[0], "pedido": key[1], "qty_value": 0.0, "solucionado": True})
		entry["qty_value"] += flt(line.cantidad)
		entry["solucionado"] = entry["solucionado"] and line.estado_linea == LINEA_SOLUCIONADA
	for entry in out.values():
		entry["qty"] = fmt_qty(entry.pop("qty_value"))
	return list(out.values())


def render_sheet_html(hoja, anexo=False):
	return frappe.render_template(PDF_TEMPLATE, print_context(hoja, anexo=anexo))


# ---------------------------------------------------------------------------
# Permissions (Hoja de Compras): Comprador sees only the sheets assigned to it
# ---------------------------------------------------------------------------


def _is_manager(user):
	return bool(set(frappe.get_roles(user)) & set(MANAGER_ROLES))


def hoja_permission_query_conditions(user=None):
	user = user or frappe.session.user
	if user == "Administrator" or _is_manager(user):
		return ""
	return "`tabHoja de Compras`.comprador = {0}".format(frappe.db.escape(user))


def hoja_has_permission(doc, ptype=None, user=None):
	user = user or frappe.session.user
	if user == "Administrator" or _is_manager(user):
		return True
	return doc.comprador == user

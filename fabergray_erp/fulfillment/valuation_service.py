# -*- coding: utf-8 -*-
"""Bodega -- valuation of a forced Material Issue ("Completar pedidos sin
importar inventario") and the controlled registration of a real unit cost.

ONE resolver, the same conditions ERPNext uses when it posts the stock
movement (erpnext.stock.stock_ledger.update_entries_after.get_fallback_rate():
get_valuation_rate(item, warehouse, ..., currency=<company currency>,
company=...)):

1. the last non-cancelled Stock Ledger Entry of that item IN THAT warehouse
   (valuation_rate >= 0) -- if it exists ERPNext takes its rate, even 0;
2. otherwise Item.valuation_rate;
3. otherwise Item.standard_rate;
4. otherwise a BUYING Item Price in the company currency.

Selling prices never take part. Before this module the Bodega pre-check
called ERPNext without the company currency, so step 4 never matched
(Item Price.currency is mandatory) and an order ERPNext would have valued
was refused.

Outcomes per item/warehouse:
- "ok": a rate > 0 ERPNext will use;
- "sin_costo": no source at all -> Jefe de Bodega / System Manager may
  register the real unit cost (stored in Item.valuation_rate, step 2, which
  ERPNext only uses where that item has no movement in the warehouse: no
  historical valuation changes);
- "ajuste": the last movement in that warehouse has rate 0 -> ERPNext would
  post 0. Stays blocked: REQUIERE AJUSTE DE INVENTARIO (never fixed by
  touching history or the item master).

Suggestions (shown, never applied): the last real purchase cost, the
valuation in other warehouses and buying Item Prices not usable as is
(other currency / unit), each with its source, date, currency and unit.

Nothing here writes Bin, Stock Ledger Entry or GL Entry."""

import json

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, now_datetime, nowdate

ROLES = ("Jefe de Bodega", "System Manager")
AUDIT_DOCTYPE = "Registro Costo Valoracion"

STATUS_OK = "ok"
STATUS_NO_COST = "sin_costo"
STATUS_ADJUSTMENT = "ajuste"

SOURCE_LABELS = {
	"movimiento": "Último movimiento de inventario en el almacén",
	"articulo": "Tasa de valoración del artículo",
	"estandar": "Tasa estándar del artículo",
	"lista_compra": "Precio de la lista de compra",
}

STATUS_MESSAGES = {
	STATUS_NO_COST: "Sin costo válido: no tiene movimientos en el almacén, ni tasa de valoración, ni tasa estándar, ni precio de compra en {0}.",
	STATUS_ADJUSTMENT: "REQUIERE AJUSTE DE INVENTARIO: el último movimiento en el almacén tiene valoración cero y ERPNext lo usaría.",
}

#: Rate comparison tolerance (currency precision of the rates involved).
RATE_TOLERANCE = 0.005
MIN_REASON_LENGTH = 5
MAX_TEXT = 140

_SERVICE_TOKEN = object()


class MissingValuationRateForForcedIssueError(frappe.ValidationError):
	"""Some item/warehouse of a forced issue has no valid rate. `problems`:
	the full structured list (all of them, never only the first)."""

	problems = ()


class ValuationRateMismatchError(frappe.ValidationError):
	pass


class CostRegistrationError(frappe.ValidationError):
	pass


class ConcurrentCostRegistrationError(CostRegistrationError):
	pass


def authorize(doc):
	doc.flags.fg_valuation_token = _SERVICE_TOKEN
	return doc


def is_authorized(doc):
	return doc.flags.get("fg_valuation_token") is _SERVICE_TOKEN


def can_register(user=None):
	roles = set(frappe.get_roles(user or frappe.session.user))
	return bool(roles.intersection(ROLES))


def company_currency(company):
	import erpnext

	return erpnext.get_company_currency(company)


# ---------------------------------------------------------------------------
# Resolution (ERPNext's own conditions)
# ---------------------------------------------------------------------------


def erpnext_rate(item_code, warehouse, company):
	"""The rate ERPNext's ledger falls back to for this item/warehouse."""
	from erpnext.stock.stock_ledger import get_valuation_rate

	return flt(
		get_valuation_rate(
			item_code,
			warehouse,
			"Stock Entry",
			"",
			allow_zero_rate=False,
			currency=company_currency(company),
			company=company,
			raise_error_if_no_rate=False,
		)
	)


def _last_movement(item_code, warehouse):
	"""The SLE ERPNext's get_valuation_rate() reads first (same filter)."""
	rows = frappe.db.sql(
		"""SELECT valuation_rate, posting_date, voucher_type, voucher_no
		FROM `tabStock Ledger Entry`
		WHERE item_code = %s AND warehouse = %s AND valuation_rate >= 0 AND is_cancelled = 0
		ORDER BY posting_datetime DESC, creation DESC LIMIT 1""",
		(item_code, warehouse),
		as_dict=True,
	)
	return rows[0] if rows else None


def _buying_price(item_code, currency):
	return flt(
		frappe.db.get_value("Item Price", {"item_code": item_code, "buying": 1, "currency": currency}, "price_list_rate")
	)


def resolve(item_code, warehouse, company):
	"""{item_code, warehouse, rate, status, source, source_label}. The rate
	is ERPNext's own answer; the source says where it comes from."""
	rate = erpnext_rate(item_code, warehouse, company)
	last = _last_movement(item_code, warehouse)
	out = frappe._dict(item_code=item_code, warehouse=warehouse, rate=rate, source=None, last_movement=None)
	if last:
		out.source = "movimiento"
		out.last_movement = {
			"rate": flt(last.valuation_rate),
			"date": str(last.posting_date),
			"voucher_type": last.voucher_type,
			"voucher_no": last.voucher_no,
		}
		out.status = STATUS_OK if rate > 0 else STATUS_ADJUSTMENT
	else:
		item = frappe.db.get_value("Item", item_code, ["valuation_rate", "standard_rate"], as_dict=True) or {}
		if flt(item.get("valuation_rate")) > 0:
			out.source = "articulo"
		elif flt(item.get("standard_rate")) > 0:
			out.source = "estandar"
		elif _buying_price(item_code, company_currency(company)) > 0:
			out.source = "lista_compra"
		out.status = STATUS_OK if rate > 0 else STATUS_NO_COST
	out.source_label = _(SOURCE_LABELS[out.source]) if out.source else None
	return out


def item_info(item_code):
	return frappe.db.get_value(
		"Item", item_code, ["item_name", "stock_uom", "valuation_rate", "valuation_method"], as_dict=True
	) or frappe._dict()


def problems_for(company, pairs, with_suggestions=True, memo=None):
	"""pairs: [{item_code, warehouse, qty}] (qty in stock UOM; repeated
	item/warehouse pairs are added). Returns every pair without a valid rate
	(never only the first) and the validated {(item, warehouse): rate}."""
	memo = {} if memo is None else memo
	needed = {}
	for p in pairs:
		key = (p["item_code"], p["warehouse"])
		needed[key] = flt(needed.get(key)) + flt(p.get("qty"))
	problems, validated = [], {}
	currency = company_currency(company)
	for (item_code, warehouse), qty in sorted(needed.items()):
		key = (company, item_code, warehouse)
		if key not in memo:
			memo[key] = resolve(item_code, warehouse, company)
		r = memo[key]
		if r.status == STATUS_OK:
			validated[(item_code, warehouse)] = r.rate
			continue
		info = item_info(item_code)
		problem = {
			"item_code": item_code,
			"item_name": info.get("item_name") or item_code,
			"stock_uom": info.get("stock_uom"),
			"warehouse": warehouse,
			"qty": flt(qty, 6),
			"status": r.status,
			"requires_adjustment": r.status == STATUS_ADJUSTMENT,
			"message": _(STATUS_MESSAGES[r.status]).format(currency),
			"current_item_rate": flt(info.get("valuation_rate")),
			"currency": currency,
			"last_movement": r.last_movement,
		}
		if with_suggestions:
			problem["suggestions"] = suggestions(item_code, warehouse, company)
		problems.append(problem)
	return problems, validated


def group_by_item(problems):
	"""One entry per product (so a cost is registered once): warehouses,
	total quantity, orders, statuses."""
	groups = {}
	for p in problems:
		g = groups.get(p["item_code"])
		if not g:
			g = groups[p["item_code"]] = {
				"item_code": p["item_code"],
				"item_name": p["item_name"],
				"stock_uom": p["stock_uom"],
				"currency": p["currency"],
				"current_item_rate": p["current_item_rate"],
				"qty": 0,
				"warehouses": [],
				"orders": [],
				"requires_adjustment": False,
				"can_register": False,
				"suggestions": p.get("suggestions") or [],
			}
		g["qty"] = flt(g["qty"] + flt(p["qty"]), 6)
		existing = next((w for w in g["warehouses"] if w["warehouse"] == p["warehouse"]), None)
		if existing:
			existing["qty"] = flt(existing["qty"] + flt(p["qty"]), 6)
		else:
			g["warehouses"].append(
				{"warehouse": p["warehouse"], "qty": p["qty"], "status": p["status"], "message": p["message"], "last_movement": p.get("last_movement")}
			)
		for order in p.get("orders") or []:
			if order not in g["orders"]:
				g["orders"].append(order)
		if p["status"] == STATUS_ADJUSTMENT:
			g["requires_adjustment"] = True
		else:
			g["can_register"] = True
		if not g["suggestions"] and p.get("suggestions"):
			g["suggestions"] = p["suggestions"]
	return sorted(groups.values(), key=lambda g: (-len(g["orders"]), g["item_code"]))


# ---------------------------------------------------------------------------
# Suggestions -- shown with source, date, currency and unit; never applied
# ---------------------------------------------------------------------------


def suggestions(item_code, warehouse, company, limit=5):
	out = []
	out.extend(_purchase_costs(item_code, company, limit))
	out.extend(_other_warehouses(item_code, warehouse, company, limit))
	out.extend(_buying_prices(item_code, limit))
	return out


def _suggestion(kind, label, rate, date, currency, uom, reference=None, warehouse=None):
	return {
		"kind": kind,
		"source": label,
		"rate": flt(rate, 6),
		"date": str(getdate(date)) if date else None,
		"currency": currency,
		"uom": uom,
		"reference": reference,
		"warehouse": warehouse,
	}


def _has_table(doctype, *columns):
	if not frappe.db.table_exists(doctype):
		return False
	return all(frappe.db.has_column(doctype, c) for c in columns)


def _purchase_costs(item_code, company, limit):
	"""Last real purchase costs: ERPNext purchases (submitted, company
	currency, per stock UOM) and Compras' own registered purchases."""
	currency = company_currency(company)
	rows = []
	for doctype, child, date_field in (
		("Purchase Receipt", "Purchase Receipt Item", "posting_date"),
		("Purchase Invoice", "Purchase Invoice Item", "posting_date"),
	):
		for r in frappe.db.sql(
			f"""SELECT p.name, p.{date_field} AS date, c.base_net_rate, c.conversion_factor, c.stock_uom
			FROM `tab{child}` c JOIN `tab{doctype}` p ON p.name = c.parent
			WHERE c.item_code = %s AND p.docstatus = 1 AND p.company = %s AND c.base_net_rate > 0
			ORDER BY p.{date_field} DESC, p.creation DESC LIMIT %s""",
			(item_code, company, limit),
			as_dict=True,
		):
			factor = flt(r.conversion_factor) or 1
			rows.append(
				_suggestion(
					"ultima_compra",
					_("Último costo real de compra ({0})").format(_(doctype)),
					flt(r.base_net_rate) / factor,
					r.date,
					currency,
					r.stock_uom,
					reference=r.name,
				)
			)
	# Compras (Hoja de Compras): purchased lines with their real unit value.
	if _has_table("Hoja de Compras Linea", "valor_unitario", "estado_linea"):
		for r in frappe.db.sql(
			"""SELECT parent, modified, valor_unitario, stock_uom FROM `tabHoja de Compras Linea`
			WHERE item_code = %s AND valor_unitario > 0 AND estado_linea IN ('Comprada', 'Parcial')
			ORDER BY modified DESC LIMIT %s""",
			(item_code, limit),
			as_dict=True,
		):
			rows.append(
				_suggestion("ultima_compra", _("Último costo real de compra (Hoja de Compras)"), r.valor_unitario, r.modified, currency, r.stock_uom, reference=r.parent)
			)
	# Compras receptions/purchases, when that module is installed on the site.
	if _has_table("Recepcion de Compra Linea", "valor_unitario", "item_code") and _has_table("Recepcion de Compra", "estado", "recibido_en"):
		for r in frappe.db.sql(
			"""SELECT r.name, r.recibido_en, l.valor_unitario, l.stock_uom
			FROM `tabRecepcion de Compra Linea` l JOIN `tabRecepcion de Compra` r ON r.name = l.parent
			WHERE l.item_code = %s AND l.valor_unitario > 0 AND r.estado = 'Confirmada'
			ORDER BY r.recibido_en DESC LIMIT %s""",
			(item_code, limit),
			as_dict=True,
		):
			rows.append(
				_suggestion("ultima_compra", _("Último costo real de compra (Recepción de compra)"), r.valor_unitario, r.recibido_en, currency, r.stock_uom, reference=r.name)
			)
	if _has_table("Compra Faltante", "valor_unitario", "item_code", "estado"):
		for r in frappe.db.sql(
			"""SELECT name, modified, valor_unitario, stock_uom FROM `tabCompra Faltante`
			WHERE item_code = %s AND valor_unitario > 0 AND estado NOT IN ('No conseguido', 'Anulada')
			ORDER BY modified DESC LIMIT %s""",
			(item_code, limit),
			as_dict=True,
		):
			rows.append(
				_suggestion("ultima_compra", _("Último costo real de compra (Compra de faltante)"), r.valor_unitario, r.modified, currency, r.stock_uom, reference=r.name)
			)
	rows.sort(key=lambda s: s["date"] or "", reverse=True)
	return rows[:limit]


def _other_warehouses(item_code, warehouse, company, limit):
	"""Current valuation of the item in the company's OTHER warehouses (their
	last movement with a rate > 0)."""
	currency = company_currency(company)
	uom = frappe.db.get_value("Item", item_code, "stock_uom")
	out = []
	for r in frappe.db.sql(
		"""SELECT sle.warehouse, sle.valuation_rate, sle.posting_date
		FROM `tabStock Ledger Entry` sle
		JOIN (
			SELECT warehouse, MAX(posting_datetime) AS last_dt FROM `tabStock Ledger Entry`
			WHERE item_code = %(item)s AND company = %(company)s AND warehouse != %(warehouse)s
				AND is_cancelled = 0 AND valuation_rate >= 0
			GROUP BY warehouse
		) last ON last.warehouse = sle.warehouse AND last.last_dt = sle.posting_datetime
		WHERE sle.item_code = %(item)s AND sle.is_cancelled = 0 AND sle.valuation_rate > 0
		ORDER BY sle.posting_date DESC LIMIT %(limit)s""",
		{"item": item_code, "company": company, "warehouse": warehouse, "limit": limit},
		as_dict=True,
	):
		out.append(
			_suggestion(
				"otro_almacen",
				_("Valoración en otro almacén"),
				r.valuation_rate,
				r.posting_date,
				currency,
				uom,
				warehouse=r.warehouse,
			)
		)
	return out


def _buying_prices(item_code, limit):
	"""Valid BUYING Item Prices (any list, currency or unit). Selling prices
	are never read."""
	today = nowdate()
	out = []
	for r in frappe.db.sql(
		"""SELECT price_list, price_list_rate, currency, uom, valid_from, modified FROM `tabItem Price`
		WHERE item_code = %s AND buying = 1 AND selling = 0 AND price_list_rate > 0
			AND (valid_upto IS NULL OR valid_upto >= %s)
		ORDER BY modified DESC LIMIT %s""",
		(item_code, today, limit),
		as_dict=True,
	):
		out.append(
			_suggestion(
				"lista_compra",
				_("Precio de la lista de compra «{0}»").format(r.price_list),
				r.price_list_rate,
				r.valid_from or r.modified,
				r.currency,
				r.uom,
				reference=r.price_list,
			)
		)
	return out


# ---------------------------------------------------------------------------
# Forced issue: pre-check and post-check
# ---------------------------------------------------------------------------


def assert_forced_issue_valued(company, shortages, orders=None):
	"""Every short item/warehouse needs a valid rate under ERPNext's own
	conditions -- all or nothing. Raises with the FULL list (structured on
	the exception and on the HTTP error body as `fg_valuation_problems`).
	Returns {(item, warehouse): validated rate}."""
	pairs = [{"item_code": s["item_code"], "warehouse": s["warehouse"], "qty": s.get("shortage_qty")} for s in shortages]
	problems, validated = problems_for(company, pairs)
	if not problems:
		return validated
	for p in problems:
		p["orders"] = list(orders or [])
	frappe.local.response["fg_valuation_problems"] = problems
	exc = MissingValuationRateForForcedIssueError()
	exc.problems = problems
	lines = "<br>".join(
		_("{0} — {1} ({2} {3} en {4}): {5}").format(
			frappe.utils.escape_html(p["item_code"]),
			frappe.utils.escape_html(p["item_name"]),
			"{0:g}".format(p["qty"]),
			frappe.utils.escape_html(p["stock_uom"] or ""),
			frappe.utils.escape_html(p["warehouse"]),
			_("REQUIERE AJUSTE DE INVENTARIO") if p["requires_adjustment"] else _("sin costo válido"),
		)
		for p in problems
	)
	frappe.throw(
		_(
			"No se puede completar el pedido sin inventario porque {0} producto(s) no tienen una tasa de "
			"valoración válida. No se descontó nada y el alistamiento se conserva.<br>{1}"
		).format(len(problems), lines),
		title=_("Sin tasa de valoración"),
		exc=exc,
	)


def _valuation_method(item_code):
	method = frappe.db.get_value("Item", item_code, "valuation_method")
	return method or frappe.db.get_single_value("Stock Settings", "valuation_method") or "FIFO"


def assert_posted_rates(entry, shortages, validated):
	"""After the submit, the rate ERPNext really posted for each short
	item/warehouse (its own Stock Ledger Entries of this entry, read only)
	must be > 0 and equal the validated one. Exception: FIFO/LIFO with some
	stock on hand blends that stock's queue -- then only > 0 is required."""
	for s in shortages:
		key = (s["item_code"], s["warehouse"])
		row = frappe.db.sql(
			"""SELECT SUM(stock_value_difference) AS value, SUM(actual_qty) AS qty FROM `tabStock Ledger Entry`
			WHERE voucher_type = 'Stock Entry' AND voucher_no = %s AND item_code = %s AND warehouse = %s
				AND is_cancelled = 0""",
			(entry.name, s["item_code"], s["warehouse"]),
			as_dict=True,
		)[0]
		qty = flt(row.qty)
		posted = abs(flt(row.value) / qty) if qty else 0
		expected = flt(validated.get(key))
		blended = flt(s.get("available_qty")) > 0 and _valuation_method(s["item_code"]) in ("FIFO", "LIFO")
		if posted <= 0 or (not blended and abs(posted - expected) > max(RATE_TOLERANCE, expected * 1e-6)):
			frappe.throw(
				_(
					"La tasa usada por ERPNext para {0} en {1} ({2}) no coincide con la tasa validada ({3}). "
					"No se descontó nada; revisa la valoración del producto."
				).format(s["item_code"], s["warehouse"], flt(posted, 4), flt(expected, 4)),
				title=_("Valoración no coincide"),
				exc=ValuationRateMismatchError,
			)


# ---------------------------------------------------------------------------
# Registration of the real unit cost (Jefe de Bodega / System Manager)
# ---------------------------------------------------------------------------


def _clean_text(value, label, required=False, min_length=0):
	text = (value or "").strip() if isinstance(value, str) else ""
	if required and len(text) < max(min_length, 1):
		frappe.throw(
			_("{0}: obligatorio (mínimo {1} caracteres).").format(label, max(min_length, 1)), CostRegistrationError
		)
	if len(text) > MAX_TEXT:
		frappe.throw(_("{0}: máximo {1} caracteres.").format(label, MAX_TEXT), CostRegistrationError)
	return text or None


def _parse_rate(value, item_code):
	try:
		rate = float(value)
	except (TypeError, ValueError):
		rate = 0
	if rate != rate or rate in (float("inf"), float("-inf")) or rate <= 0:
		frappe.throw(
			_("{0}: el costo unitario debe ser un valor mayor que cero.").format(item_code), CostRegistrationError
		)
	return flt(rate, 6)


def register_costs(company, entries, pick_list=None, batch=None):
	"""entries: [{item_code, rate, reason, reference, warehouses: [...],
	seen_rate, overwrite_confirmed}]. One audit record per product.

	For each product, under the Item row lock:
	- it must still have, in at least one of its warehouses, NO valid cost
	  (status sin_costo); "ajuste" warehouses are never resolved here;
	- if another user registered a cost meanwhile (Item.valuation_rate is no
	  longer the value this user saw, or every warehouse is already valued),
	  it refuses unless overwrite_confirmed;
	- writes Item.valuation_rate through the Item document with the caller's
	  own permissions (Jefe de Bodega / System Manager hold Item write:
	  nothing is widened), then checks ERPNext now resolves exactly that
	  rate for those warehouses."""
	if not can_register():
		frappe.throw(_("Solo Jefe de Bodega o System Manager pueden registrar costos."), frappe.PermissionError)
	if not isinstance(entries, list) or not entries:
		frappe.throw(_("No hay costos para registrar."), CostRegistrationError)
	seen = set()
	results = []
	currency = company_currency(company)
	for entry in entries:
		if not isinstance(entry, dict):
			frappe.throw(_("Registro inválido."), CostRegistrationError)
		item_code = entry.get("item_code")
		if not item_code or not isinstance(item_code, str) or not frappe.db.exists("Item", item_code):
			frappe.throw(_("Producto inválido: {0}").format(item_code), CostRegistrationError)
		if item_code in seen:
			frappe.throw(_("{0} aparece dos veces.").format(item_code), CostRegistrationError)
		seen.add(item_code)
		rate = _parse_rate(entry.get("rate"), item_code)
		reason = _clean_text(entry.get("reason"), _("Motivo"), required=True, min_length=MIN_REASON_LENGTH)
		reference = _clean_text(entry.get("reference"), _("Referencia de compra"))
		warehouses = [w for w in (entry.get("warehouses") or []) if isinstance(w, str) and w]
		if not warehouses or not all(frappe.db.exists("Warehouse", w) for w in warehouses):
			frappe.throw(_("{0}: almacenes inválidos.").format(item_code), CostRegistrationError)

		try:
			locked = frappe.db.get_value(
				"Item", item_code, ["valuation_rate", "is_stock_item", "disabled"], as_dict=True, for_update=True
			)
		except frappe.QueryDeadlockError:
			# MariaDB snapshot isolation: the Item changed after this request
			# began (another user registered a cost at the same moment).
			# Nothing is overwritten; the caller reviews and retries.
			exc = ConcurrentCostRegistrationError()
			exc.item_code = item_code
			frappe.throw(
				_(
					"{0}: otro usuario modificó el producto en este mismo momento. No se sobrescribió; "
					"vuelve a cargar los costos y confirma."
				).format(item_code),
				exc=exc,
			)
		if not cint(locked.is_stock_item):
			frappe.throw(_("{0} no es un artículo de inventario.").format(item_code), CostRegistrationError)
		states = {w: resolve(item_code, w, company) for w in warehouses}
		pending = [w for w, s in states.items() if s.status == STATUS_NO_COST]
		adjustment = [w for w, s in states.items() if s.status == STATUS_ADJUSTMENT]
		overwrite = bool(entry.get("overwrite_confirmed")) and entry.get("overwrite_confirmed") not in ("0", "false")
		current = flt(locked.valuation_rate)
		seen_rate = flt(entry.get("seen_rate"))
		if not pending and adjustment and len(adjustment) == len(warehouses):
			frappe.throw(
				_(
					"{0}: REQUIERE AJUSTE DE INVENTARIO. El último movimiento en {1} tiene valoración cero; "
					"registrar un costo en el artículo no cambiaría lo que usa ERPNext."
				).format(item_code, ", ".join(adjustment)),
				CostRegistrationError,
			)
		if abs(current - seen_rate) > RATE_TOLERANCE and not overwrite:
			exc = ConcurrentCostRegistrationError()
			exc.item_code = item_code
			frappe.throw(
				_(
					"{0}: otro usuario registró una tasa de valoración ({1} {2}) mientras revisabas. "
					"No se sobrescribió; revisa el valor y confirma expresamente si quieres reemplazarlo."
				).format(item_code, flt(current, 4), currency),
				exc=exc,
			)
		if not pending and not overwrite:
			exc = ConcurrentCostRegistrationError()
			exc.item_code = item_code
			frappe.throw(
				_("{0}: ya tiene un costo válido en {1} (registrado por otro usuario). No se sobrescribió.").format(
					item_code, ", ".join(warehouses)
				),
				exc=exc,
			)

		item = frappe.get_doc("Item", item_code)
		item.check_permission("write")
		previous = flt(item.valuation_rate)
		item.valuation_rate = rate
		item.save()

		resolved = {w: resolve(item_code, w, company) for w in pending}
		wrong = [w for w, s in resolved.items() if s.status != STATUS_OK or abs(s.rate - rate) > RATE_TOLERANCE]
		if wrong:
			frappe.throw(
				_("{0}: ERPNext no usaría el costo registrado en {1}. No se guardó.").format(item_code, ", ".join(wrong)),
				CostRegistrationError,
			)

		audit = authorize(
			frappe.get_doc(
				{
					"doctype": AUDIT_DOCTYPE,
					"item_code": item_code,
					"item_name": item.item_name,
					"stock_uom": item.stock_uom,
					"company": company,
					"currency": currency,
					"previous_rate": previous,
					"registered_rate": rate,
					"reason": reason,
					"purchase_reference": reference,
					"suggestion_source": _clean_text(entry.get("suggestion_source"), _("Fuente sugerida")),
					"warehouses": "\n".join(warehouses),
					"overwrite_confirmed": 1 if overwrite and (current > 0 or not pending) else 0,
					"pick_list": pick_list if pick_list and frappe.db.exists("Pick List", pick_list) else None,
					"completado_masivo": batch if batch and frappe.db.exists("Completado Masivo Bodega", batch) else None,
					"registered_by": frappe.session.user,
					"registered_on": now_datetime(),
				}
			)
		)
		audit.insert()
		item.add_comment(
			"Comment",
			_("Costo unitario real registrado por Bodega ({0}): {1} {2} (antes {3}). Motivo: {4}.{5}").format(
				audit.name,
				rate,
				currency,
				previous,
				reason,
				(" " + _("Referencia de compra: {0}.").format(reference)) if reference else "",
			),
		)
		results.append({"item_code": item_code, "rate": rate, "previous_rate": previous, "audit": audit.name, "warehouses": pending})
	return results


# ---------------------------------------------------------------------------
# Administrative audit (report): no silent limits
# ---------------------------------------------------------------------------


def open_order_problems(company):
	"""Every item/warehouse of OPEN (draft) Pick Lists of the company whose
	units to issue exceed the stock and that have no valid rate -- i.e.
	orders a forced completion would block. Units: the requested quantity,
	except lines with an open shortage report (e.g. sent to Producción),
	which only issue what was really picked. No limit: every open Pick List
	is read."""
	rows = frappe.db.sql(
		"""SELECT pl.name AS pick_list, pli.item_code, pli.warehouse,
			CASE WHEN EXISTS (SELECT 1 FROM `tabReporte de Faltante` r
					WHERE r.pick_list_item = pli.name AND r.status IN ('Abierto', 'En Proceso'))
				THEN pli.picked_qty ELSE GREATEST(pli.picked_qty, pli.stock_qty) END
			- IFNULL(pli.delivered_qty, 0) - IFNULL(pli.transferred_qty, 0) AS qty,
			pli.sales_order
		FROM `tabPick List Item` pli JOIN `tabPick List` pl ON pl.name = pli.parent
		WHERE pl.docstatus = 0 AND pl.company = %s AND pli.parenttype = 'Pick List'
			AND pli.item_code IS NOT NULL AND pli.warehouse IS NOT NULL""",
		(company,),
		as_dict=True,
	)
	need, orders = {}, {}
	for r in rows:
		if flt(r.qty) <= 0:
			continue
		key = (r.item_code, r.warehouse)
		need[key] = flt(need.get(key)) + flt(r.qty)
		orders.setdefault(key, set()).add(r.pick_list)
	if not need:
		return []
	stock = {
		(b.item_code, b.warehouse): flt(b.actual_qty)
		for b in frappe.db.sql(
			"""SELECT item_code, warehouse, actual_qty FROM tabBin WHERE (item_code, warehouse) IN %s""",
			(tuple(need),),
			as_dict=True,
		)
	}
	short = [
		{"item_code": k[0], "warehouse": k[1], "qty": flt(q - stock.get(k, 0), 6), "required_qty": q, "available_qty": stock.get(k, 0)}
		for k, q in need.items()
		if q > stock.get(k, 0) + 1e-9
	]
	problems, _validated = problems_for(company, short, with_suggestions=False)
	by_key = {(s["item_code"], s["warehouse"]): s for s in short}
	for p in problems:
		key = (p["item_code"], p["warehouse"])
		p["orders"] = sorted(orders.get(key, ()))
		p["required_qty"] = by_key[key]["required_qty"]
		p["available_qty"] = by_key[key]["available_qty"]
	return problems


def catalog_without_fallback(company):
	"""Active stock items with NO item-level fallback (Item.valuation_rate,
	Item.standard_rate and a buying price in the company currency are all
	missing): any warehouse where they never moved cannot be valued.
	Set-based, no limit."""
	currency = company_currency(company)
	return frappe.db.sql(
		"""SELECT i.name AS item_code, i.item_name, i.stock_uom,
			(SELECT COUNT(DISTINCT sle.warehouse) FROM `tabStock Ledger Entry` sle
				WHERE sle.item_code = i.name AND sle.is_cancelled = 0 AND sle.valuation_rate > 0) AS valued_warehouses,
			(SELECT IFNULL(SUM(b.actual_qty), 0) FROM tabBin b WHERE b.item_code = i.name) AS stock_qty
		FROM tabItem i
		WHERE i.is_stock_item = 1 AND i.disabled = 0 AND IFNULL(i.has_variants, 0) = 0
			AND IFNULL(i.valuation_rate, 0) <= 0 AND IFNULL(i.standard_rate, 0) <= 0
			AND NOT EXISTS (SELECT 1 FROM `tabItem Price` ip WHERE ip.item_code = i.name AND ip.buying = 1
				AND ip.currency = %s AND ip.price_list_rate > 0)
		ORDER BY i.name""",
		(currency,),
		as_dict=True,
	)


def refresh_problems(company, problems):
	"""Recorded problems re-resolved NOW: (still unresolved problems with a
	fresh status/message, number of item/warehouses already resolved)."""
	pending, resolved = [], 0
	memo = {}
	currency = company_currency(company)
	for p in problems:
		key = (company, p["item_code"], p["warehouse"])
		if key not in memo:
			memo[key] = resolve(p["item_code"], p["warehouse"], company)
		r = memo[key]
		if r.status == STATUS_OK:
			resolved += 1
			continue
		info = item_info(p["item_code"])
		pending.append(
			{
				**p,
				"status": r.status,
				"requires_adjustment": r.status == STATUS_ADJUSTMENT,
				"message": _(STATUS_MESSAGES[r.status]).format(currency),
				"current_item_rate": flt(info.get("valuation_rate")),
				"currency": currency,
				"last_movement": r.last_movement,
			}
		)
	return pending, resolved


def pick_list_problems(pick_list_doc):
	"""What a forced COMPLETAR PEDIDO of this (draft) Pick List would need
	valued right now: the units Bodega picked that exceed the stock, per
	item/warehouse (rows sent to Producción with 0 picked issue nothing and
	never appear). Read-only."""
	need = {}
	for row in pick_list_doc.get("locations") or []:
		qty = flt(flt(row.picked_qty) - flt(row.delivered_qty) - flt(row.transferred_qty), 6)
		if qty > 0 and row.item_code and row.warehouse:
			key = (row.item_code, row.warehouse)
			need[key] = flt(need.get(key)) + qty
	short = []
	for (item_code, warehouse), qty in sorted(need.items()):
		available = flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"))
		if qty > available + 1e-9:
			short.append({"item_code": item_code, "warehouse": warehouse, "qty": flt(qty - available, 6)})
	problems, _validated = problems_for(pick_list_doc.company, short)
	return problems


def problems_json(problems):
	return json.dumps(problems, ensure_ascii=False, default=str)

# -*- coding: utf-8 -*-
"""Thin API layer for the future Bodega Page.

Every function here is a thin wrapper around standard Pick List / Reporte de
Faltante behaviour -- it does not reimplement ERPNext's picking, submission or
Sales Order status logic. Permissions (Role Permissions + User Permissions,
including the per-Warehouse scoping set up for the Bodega role) are always
checked through frappe's own mechanisms (`frappe.get_list`, `doc.check_permission`,
`frappe.has_permission`) -- nothing here uses `ignore_permissions`.
"""

import frappe
from frappe import _
from frappe.utils import flt, now_datetime

from erpnext.stock.doctype.pick_list.pick_list import get_actual_qty

from fabergray_erp import commercial_lines
from fabergray_erp.fulfillment import bodega_settings, pick_list_guard, shortage_invoice
from fabergray_erp.fulfillment.stock_issue_service import (
	IncompleteStockIssueError,
	controlled_pick_list_submit,
	create_stock_issue,
	get_stock_issue,
	issued_pending_delivery_qty,
	lock_stock_for_pick_list,
	pending_issue_rows,
	validate_stock_for_issue,
)
from fabergray_erp.sales_order_naming import root_commercial_name

OPEN_SHORTAGE_STATUSES = ["Abierto", "En Proceso"]
ALL_SHORTAGE_STATUSES = ["Abierto", "En Proceso", "Resuelto"]
FINISH_PICKING_SAVEPOINT = "fg_finish_picking"


def _require_login():
	if not frappe.session.user or frappe.session.user == "Guest":
		frappe.throw(_("Debes iniciar sesión."), frappe.AuthenticationError)


def _get_pick_list_row(pick_list_doc, row_name):
	"""Fetch a Pick List Item row and confirm it actually belongs to this Pick List.

	Never trust a `row_name` supplied by the caller without checking parentage --
	this is what stops one user from pointing a call at a row that lives on a
	Pick List they don't have access to.
	"""
	rows = pick_list_doc.get("locations", {"name": row_name})
	if not rows:
		frappe.throw(
			_("La fila {0} no pertenece al Pick List {1}.").format(row_name, pick_list_doc.name)
		)
	return rows[0]


def _lock_manual_picking(pick_list_doc):
	"""Ensure a Pick List's rows never get silently rebuilt out from under us.

	Pick List's own `before_save()` calls `set_item_locations()` whenever
	`pick_manually` is falsy, which *removes and recreates* (new row `name`,
	new auto-suggested warehouse/location) every row whose `picked_qty` is
	still 0 -- including rows nobody has touched yet. Since our whole API is
	built around a stable `row_name` handed to the UI by get_pick_list() and
	later passed back into set_picked_qty()/report_shortage(), that rebuild
	would invalidate row identities out from under the caller the first time
	anyone saves the document. `pick_manually` exists precisely to opt out of
	that auto-relocation and hand control to the picker -- which is exactly
	our case -- so we set it (idempotently) before the first write instead of
	inventing our own row-stability logic."""
	if not pick_list_doc.pick_manually:
		pick_list_doc.pick_manually = 1


def _batch_item_names(item_codes):
	"""Commit 25.3 -- one batched `frappe.get_list("Item", ...)` call for
	every distinct `item_code` in `item_codes`, never one query per row.
	Reporte de Faltante does not store `item_name`, only `item_code` --
	this is the FALLBACK source (see `get_shortages()`'s own docstring)
	used only when a report has no linked Pick List to read the name
	from, exactly the case a shortage the Fulfillment Engine detects at
	`actual_qty=0` produces (no Pick List is ever created for that line,
	Commit 25.x's own audit). `frappe.get_list` (never `get_all`) so
	`Item`'s own read permission still applies -- Bodega/Jefe de
	Bodega/Facturación/System Manager all hold `read=1` on Item (Custom
	DocPerm), so this never raises for any role that can reach a
	shortage list in the first place."""
	codes = sorted({c for c in item_codes if c})
	if not codes:
		return {}
	return {
		row.name: row.item_name
		for row in frappe.get_list("Item", filters={"name": ["in", codes]}, fields=["name", "item_name"])
	}


def _get_shortage_report_rows(pick_list_item_names, statuses=None):
	"""Return the set of Pick List Item row names that already have a linked
	Reporte de Faltante (optionally filtered by status). Uses frappe.get_list so
	the result is scoped to what the current user is allowed to read."""
	if not pick_list_item_names:
		return set()

	filters = {"pick_list_item": ["in", pick_list_item_names]}
	if statuses:
		filters["status"] = ["in", statuses]

	return set(
		frappe.get_list("Reporte de Faltante", filters=filters, pluck="pick_list_item")
	)


def _insert_shortage_report(
	item_code,
	warehouse,
	qty_solicitada,
	qty_disponible,
	detected_by,
	sales_order=None,
	sales_order_item=None,
	material_request=None,
	pick_list=None,
	pick_list_item=None,
	shortage_reason=None,
	resolution_note=None,
	via_fulfillment_engine=False,
):
	"""The single place that inserts a Reporte de Faltante -- the Fulfillment
	Engine extension point (Commit 9). Full contract documented in
	FULFILLMENT_ENGINE_CONTRACT.md at the app root; read that before wiring up
	a new caller.

	Takes already-resolved values, not a Pick List row -- it has no idea
	where they came from, and never will. That is deliberate: this is the
	*only* function in the app that may call
	`frappe.get_doc({"doctype": "Reporte de Faltante", ...}).insert()`. Every
	caller (today: _create_shortage_report() deriving from a Pick List row;
	fabergray_erp.fulfillment.shortage_service deriving from a Sales Order
	Item, Commit 14) is a thin adapter that resolves its own fields and hands
	them here -- never a second, parallel insert path. `pick_list`/
	`pick_list_item` are optional (the doctype itself never required them,
	see Commit 2/7) so a report with detected_by="Fulfillment Engine" and no
	Pick List at all is already valid today, with zero doctype or permission
	changes. `sales_order_item` (Commit 14) is the exact Sales Order Item row
	reference -- optional here too, since a Bodega-derived report may not
	always have a clean one-to-one Sales Order Item (e.g. product bundles).

	shortage_reason's "required when Bodega" rule is enforced by the
	doctype's own validate() (Commit 2), not duplicated here. Creates exactly
	one document; never touches Stock Ledger, Bin, Sales Order, Material
	Request, Purchase Order or Work Order -- no stock reservation, no
	automation, ever.

	`via_fulfillment_engine` (Commit 18.1) -- the ONE, narrow, documented
	exception to "always check real permissions": this is the only shared
	frontier between Bodega's interactive report_shortage() (via
	_create_shortage_report(), which never passes this) and the Fulfillment
	Engine's own automated sync_shortage_reports_for_sales_order() (which
	always passes True). When True, the explicit create-permission check
	below is skipped and the insert itself runs with
	ignore_permissions=True -- exactly the native ERPNext pattern used for
	automated side effects of an already-authorized action (e.g.
	erpnext/accounts/general_ledger.py's `gle.flags.ignore_permissions = 1`
	when a Sales User submits a Sales Invoice they have no GL Entry
	permission for). This function is never `@frappe.whitelist()`-ed and
	this parameter is never read from a client request -- only
	shortage_service.py's own internal call site ever passes True, and only
	after analyze_sales_order()/native Sales Order permission checks have
	already authorized the underlying Sales Order action that triggered it.
	frappe.session.user is never touched -- the resulting document's
	`owner` is still whoever's session is actually running (e.g. the
	Vendedora who submitted the Sales Order), not a substituted identity.
	"""
	if not via_fulfillment_engine:
		frappe.has_permission("Reporte de Faltante", "create", throw=True)

	report = frappe.get_doc(
		{
			"doctype": "Reporte de Faltante",
			"item_code": item_code,
			"warehouse": warehouse,
			"sales_order": sales_order,
			"sales_order_item": sales_order_item,
			"material_request": material_request,
			"pick_list": pick_list,
			"pick_list_item": pick_list_item,
			"qty_solicitada": qty_solicitada,
			"qty_disponible": qty_disponible,
			"detected_by": detected_by,
			"shortage_reason": shortage_reason,
			"resolution_note": resolution_note,
		}
	)
	report.insert(ignore_permissions=via_fulfillment_engine)
	return report.name


def _create_shortage_report(pick_list_doc, row, qty_disponible, shortage_reason=None,
							detected_by="Bodega", resolution_note=None):
	"""Bodega/Pick List adapter over _insert_shortage_report() -- the only
	role of this function is deriving fields from an already-validated Pick
	List row and its parent document; it does not insert anything itself.

	Used today by report_shortage() (detected_by="Bodega", physical
	discrepancy found while picking). Item/Warehouse/Sales Order/Material
	Request are always derived from the validated Pick List row, never
	accepted as free-form input -- this function's entire job is that
	derivation, nothing else. `sales_order_item` is read off the row the
	same way -- Pick List Item.sales_order_item is already a native field
	(set by create_pick_list()'s own mapper), so this costs nothing new and
	gives Bodega-created reports the same exact-line traceability Commit 14
	added for the Fulfillment Engine, without changing anything about when
	or how these reports get created.
	"""
	return _insert_shortage_report(
		item_code=row.item_code,
		warehouse=row.warehouse,
		qty_solicitada=row.stock_qty,
		qty_disponible=qty_disponible,
		detected_by=detected_by,
		sales_order=row.sales_order or None,
		sales_order_item=row.sales_order_item or None,
		material_request=row.material_request or pick_list_doc.material_request or None,
		pick_list=pick_list_doc.name,
		pick_list_item=row.name,
		shortage_reason=shortage_reason,
		resolution_note=resolution_note,
	)


#: The Pick List buckets get_queue() returns. Its result also carries
#: "force_complete_without_stock" (the global Bodega policy), which is not a
#: bucket: iterate these keys, never every value of the response.
QUEUE_BUCKETS = ("listos", "con_faltantes", "en_alistamiento", "pendientes")


@frappe.whitelist()
def get_queue():
	"""Pick Lists the current user may read, bucketed for the future Bodega Page.

	Uses `frappe.get_list` (not `get_all`) so Role Permissions AND User
	Permissions -- in particular a per-Warehouse User Permission on the Bodega
	role -- are applied by frappe itself: a user restricted to one Warehouse
	simply never sees rows whose `parent_warehouse` isn't theirs. No manual
	warehouse filtering is written here.
	"""
	_require_login()
	frappe.has_permission("Pick List", "read", throw=True)

	pick_lists = frappe.get_list(
		"Pick List",
		filters={"docstatus": ["in", [0, 1]]},
		fields=[
			"name",
			"docstatus",
			"status",
			"purpose",
			"parent_warehouse",
			"customer",
			"fg_started_by",
			"fg_started_on",
			"modified",
			"creation",
		],
		order_by="modified desc",
		limit_page_length=0,
	)

	names = [pl.name for pl in pick_lists]
	shortage_pick_lists = _open_shortage_pick_lists(names)

	buckets = {bucket: [] for bucket in QUEUE_BUCKETS}
	for pl, entry in zip(pick_lists, _queue_entries(pick_lists)):
		buckets[_pick_list_bucket(pl, shortage_pick_lists)].append(entry)

	# Global Bodega policy (fulfillment.bodega_settings), shown on every screen.
	buckets["force_complete_without_stock"] = bodega_settings.state()
	return buckets


# ---------------------------------------------------------------------------
# BODEGA-OPT -- "Pedidos por gestionar": server-side pagination and search.
#
# get_queue() above still returns every visible Pick List (other screens and
# tests rely on it); the Bodega page itself now reads one page at a time
# through get_queue_page(). Same permission model: frappe.get_list on Pick
# List (Role + User Permissions, the per-Warehouse scoping of the Bodega role
# included), the company boundary of permission_conditions on top, and the
# SAME bucket rule (_pick_list_bucket()) -- a card can never land in a
# different state here than in get_queue().
# ---------------------------------------------------------------------------

#: Scopes a caller may ask for. "activos" (default) = every draft (pendientes
#: + en alistamiento + con faltantes); "listos" and "todos" are the explicit
#: historical queries (submitted Pick Lists only ever appear through them).
QUEUE_SCOPES = ("activos", "pendientes", "en_alistamiento", "con_faltantes", "listos", "todos")
QUEUE_PAGE_LENGTHS = (20, 50, 100)
QUEUE_DEFAULT_PAGE_LENGTH = 20
QUEUE_SEARCH_MAX_LENGTH = 100
#: Caps of the two auxiliary search lookups (customer display name, Sales
#: Order name) -- a search never expands into an unbounded IN list.
QUEUE_SEARCH_LOOKUP_LIMIT = 500
BULK_COMPLETE_ROLES = ("Jefe de Bodega", "System Manager")

_QUEUE_FIELDS = [
	"name",
	"docstatus",
	"status",
	"purpose",
	"parent_warehouse",
	"customer",
	"fg_started_by",
	"fg_started_on",
	"modified",
	"creation",
]


class QueueFilterError(frappe.ValidationError):
	pass


def _queue_date(value, label):
	if value in (None, ""):
		return None
	try:
		return frappe.utils.getdate(value)
	except Exception:
		frappe.throw(_("{0}: fecha inválida.").format(label), QueueFilterError)


def _parse_queue_args(scope, search, date_from, date_to, page, page_length):
	scope = scope or "activos"
	if scope not in QUEUE_SCOPES:
		frappe.throw(_("Estado de pedidos inválido."), QueueFilterError)
	search = (search or "").strip()
	if len(search) > QUEUE_SEARCH_MAX_LENGTH:
		frappe.throw(
			_("La búsqueda no puede superar {0} caracteres.").format(QUEUE_SEARCH_MAX_LENGTH), QueueFilterError
		)
	date_from = _queue_date(date_from, _("Desde"))
	date_to = _queue_date(date_to, _("Hasta"))
	if date_from and date_to and date_from > date_to:
		frappe.throw(_("La fecha «Desde» no puede ser posterior a «Hasta»."), QueueFilterError)
	page = max(frappe.utils.cint(page) or 1, 1)
	page_length = frappe.utils.cint(page_length) or QUEUE_DEFAULT_PAGE_LENGTH
	if page_length not in QUEUE_PAGE_LENGTHS:
		frappe.throw(_("Cantidad de pedidos por página inválida."), QueueFilterError)
	return scope, search, date_from, date_to, page, page_length


def _queue_company_filter():
	"""[] filters for the caller's companies; None when the caller may see
	none at all (fails closed, like permission_conditions)."""
	from fabergray_erp.permission_conditions import _allowed_companies

	companies = _allowed_companies()
	if companies is None:
		return []
	if not companies:
		return None
	return [["company", "in", companies]]


def _like(text):
	return "%{0}%".format(text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))


def _queue_search_or_filters(search):
	"""OR conditions for a free-text search: Pick List number, Customer ID,
	Customer display name (partial) and Sales Order / commercial PEDIDO-N
	number. The two lookups are name-only and capped; the Pick List query
	that uses them stays permission-filtered by frappe.get_list."""
	if not search:
		return None
	pattern = _like(search)
	or_filters = [["name", "like", pattern], ["customer", "like", pattern]]
	customers = frappe.get_all(
		"Customer",
		filters={"customer_name": ["like", pattern]},
		pluck="name",
		limit=QUEUE_SEARCH_LOOKUP_LIMIT,
	)
	if customers:
		or_filters.append(["customer", "in", customers])
	by_order = frappe.get_all(
		"Pick List Item",
		filters={"parenttype": "Pick List", "sales_order": ["like", pattern]},
		pluck="parent",
		distinct=True,
		limit=QUEUE_SEARCH_LOOKUP_LIMIT,
	)
	if by_order:
		or_filters.append(["name", "in", by_order])
	return or_filters


def _open_shortage_draft_pick_lists():
	"""Every Pick List with an OPEN Reporte de Faltante the caller can read
	(the same relation as _open_shortage_pick_lists(), without a name list:
	open reports are few by nature)."""
	return set(
		frappe.get_list(
			"Reporte de Faltante",
			filters={"status": ["in", OPEN_SHORTAGE_STATUSES], "pick_list": ["is", "set"]},
			pluck="pick_list",
			distinct=True,
			limit_page_length=0,
		)
	)


def _bucket_segment_filters(bucket, shortage):
	"""Pick List filters that select exactly one _pick_list_bucket() value,
	or None when the bucket is empty by construction."""
	shortage = sorted(shortage)
	if bucket == "listos":
		return [["docstatus", "=", 1]]
	if bucket == "con_faltantes":
		return [["docstatus", "=", 0], ["name", "in", shortage]] if shortage else None
	filters = [["docstatus", "=", 0]]
	if shortage:
		filters.append(["name", "not in", shortage])
	if bucket == "en_alistamiento":
		filters.append(["fg_started_by", "is", "set"])
	else:  # pendientes
		filters.append(["fg_started_by", "is", "not set"])
	return filters


#: Order of the segments of each scope: shortages first, then the oldest
#: active orders; history (listos) newest first and always last.
_SCOPE_SEGMENTS = {
	"activos": (("con_faltantes", "creation asc"), ("en_alistamiento+pendientes", "creation asc")),
	"con_faltantes": (("con_faltantes", "creation asc"),),
	"en_alistamiento": (("en_alistamiento", "creation asc"),),
	"pendientes": (("pendientes", "creation asc"),),
	"listos": (("listos", "creation desc"),),
	"todos": (
		("con_faltantes", "creation asc"),
		("en_alistamiento+pendientes", "creation asc"),
		("listos", "creation desc"),
	),
}


def _segment_filters(segment, shortage):
	if segment == "en_alistamiento+pendientes":
		filters = [["docstatus", "=", 0]]
		if shortage:
			filters.append(["name", "not in", sorted(shortage)])
		return filters
	return _bucket_segment_filters(segment, shortage)


def _count_pick_lists(filters, or_filters=None):
	rows = frappe.get_list(
		"Pick List", filters=filters, or_filters=or_filters, fields=[{"COUNT": "name", "as": "total"}], limit_page_length=0
	)
	return frappe.utils.cint(rows[0].total) if rows else 0


@frappe.whitelist()
def get_queue_page(scope=None, search=None, date_from=None, date_to=None, page=1, page_length=None):
	"""One page of the Bodega queue, filtered, searched and paginated in the
	database. Default (scope "activos"): only operational drafts --
	pendientes, en alistamiento, con faltantes -- shortages first, then the
	oldest. Completed (submitted) orders only through "listos"/"todos".
	Cancelled Pick Lists are never listed. Returns the page rows, the total,
	the per-state counts of the current filters (`counts`) and the global
	ones of the four cards (`stats`)."""
	_require_login()
	frappe.has_permission("Pick List", "read", throw=True)
	scope, search, date_from, date_to, page, page_length = _parse_queue_args(
		scope, search, date_from, date_to, page, page_length
	)

	company_filter = _queue_company_filter()
	base = list(company_filter or [])
	filtered = list(base)
	if date_from:
		filtered.append(["creation", ">=", f"{date_from} 00:00:00"])
	if date_to:
		filtered.append(["creation", "<=", f"{date_to} 23:59:59.999999"])
	or_filters = _queue_search_or_filters(search)

	empty_counts = {bucket: 0 for bucket in QUEUE_BUCKETS}
	stats, counts = dict(empty_counts), dict(empty_counts)
	rows, total = [], 0
	if company_filter is not None:
		shortage = _open_shortage_draft_pick_lists()
		for bucket in QUEUE_BUCKETS:
			segment = _bucket_segment_filters(bucket, shortage)
			if segment is None:
				continue
			stats[bucket] = _count_pick_lists(base + segment)
			counts[bucket] = _count_pick_lists(filtered + segment, or_filters)

		offset = (page - 1) * page_length
		remaining = page_length
		pick_lists = []
		for segment, order_by in _SCOPE_SEGMENTS[scope]:
			segment_filters = _segment_filters(segment, shortage)
			if segment_filters is None:
				continue
			size = _count_pick_lists(filtered + segment_filters, or_filters)
			total += size
			if remaining <= 0 or offset >= size:
				offset = max(offset - size, 0)
				continue
			chunk = frappe.get_list(
				"Pick List",
				filters=filtered + segment_filters,
				or_filters=or_filters,
				fields=_QUEUE_FIELDS,
				order_by=f"{order_by}, name asc",
				offset=offset,
				limit=remaining,
			)
			pick_lists.extend(chunk)
			remaining -= len(chunk)
			offset = 0

		page_shortage = _open_shortage_pick_lists([pl.name for pl in pick_lists])
		for pl, entry in zip(pick_lists, _queue_entries(pick_lists)):
			entry["bucket"] = _pick_list_bucket(pl, page_shortage)
			rows.append(entry)

	counts["activos"] = counts["pendientes"] + counts["en_alistamiento"] + counts["con_faltantes"]
	roles = set(frappe.get_roles())
	return {
		"rows": rows,
		"total": total,
		"page": page,
		"page_length": page_length,
		"page_count": max(-(-total // page_length), 1),
		"scope": scope,
		"search": search,
		"date_from": str(date_from) if date_from else None,
		"date_to": str(date_to) if date_to else None,
		"counts": counts,
		"stats": stats,
		"force_complete_without_stock": bodega_settings.state(),
		"can_bulk_complete": bool(roles & set(BULK_COMPLETE_ROLES)),
	}


def _queue_entries(pick_lists):
	"""Card payload for already permission-filtered Pick List rows -- shared
	by get_queue() (everything) and get_queue_page() (one page only), so a
	card always carries the same fields whichever endpoint built it. Batched:
	a constant number of queries per call, never one per card."""
	names = [pl.name for pl in pick_lists]

	# Commit 25.20 -- customer_name (Customer's own display name, `customer`
	# above is only the Customer ID) for the unified "Buscar por cliente o
	# fecha..." search bar (Pedidos/Historial, bodega.js). `frappe.get_all`
	# (not `get_list`): Bodega holds no Customer Custom DocPerm grant at
	# all (confirmed against fixtures/custom_docperm.json), same reasoning
	# already established a few lines above for Pick List Item -- name-only,
	# non-economic, and she already legitimately sees the raw Customer ID
	# on every one of these same cards regardless (`pl.customer`), so this
	# adds no real exposure, just a readable label for the same fact.
	# Batched over the distinct Customer ids on THIS page's own already-
	# permission-filtered `pick_lists` -- one extra query total, never one
	# per card (section 18's own explicit "no N+1").
	customer_names = {}
	customer_ids = {pl.customer for pl in pick_lists if pl.customer}
	if customer_ids:
		customer_names = {
			row.name: row.customer_name
			for row in frappe.get_all(
				"Customer", filters={"name": ["in", list(customer_ids)]}, fields=["name", "customer_name"]
			)
		}

	# Line count / sales_order per Pick List, for card display. Pick List Item is a
	# child table with no permission model of its own -- access is governed entirely
	# by the parent, and `names` here is already the permission-filtered result of
	# the frappe.get_list("Pick List", ...) call above, so frappe.get_all (which
	# skips the -- inapplicable -- child-table permission check) is safe.
	line_counts = {}
	sales_order_by_pick_list = {}
	warehouses_by_pick_list = {}
	if names:
		for row in frappe.get_all(
			"Pick List Item",
			filters={"parent": ["in", names]},
			fields=["name", "parent", "sales_order", "sales_order_item", "item_code", "warehouse"],
		):
			# HOTFIX cantidades divididas: one COMMERCIAL line per Sales Order
			# line -- an internal split (3 + 1) is not a second product.
			line_counts.setdefault(row.parent, set()).add(commercial_lines.group_key(row))
			if row.sales_order and row.parent not in sales_order_by_pick_list:
				sales_order_by_pick_list[row.parent] = row.sales_order
			if row.warehouse:
				warehouses_by_pick_list.setdefault(row.parent, set()).add(row.warehouse)

	# One root_commercial_name() lookup per distinct Sales Order, not per Pick
	# List -- several Pick Lists (or none) can share the same Sales Order.
	commercial_name_cache = {}

	def _commercial_name(sales_order):
		if not sales_order:
			return None
		if sales_order not in commercial_name_cache:
			commercial_name_cache[sales_order] = root_commercial_name(sales_order)
		return commercial_name_cache[sales_order]

	entries = []
	for pl in pick_lists:
		sales_order = sales_order_by_pick_list.get(pl.name)
		entry = {
			"name": pl.name,
			"status": pl.status,
			"purpose": pl.purpose,
			"parent_warehouse": pl.parent_warehouse,
			# Fase 28.4A.3 -- a multi-warehouse order has no parent_warehouse:
			# the card shows the warehouses of its own lines instead.
			"warehouses": sorted(warehouses_by_pick_list.get(pl.name, ())),
			"customer": pl.customer,
			# Commit 25.20 -- see the batched resolution above.
			"customer_name": customer_names.get(pl.customer),
			# Commit 25.20 -- "fecha operativa" for search purposes (section
			# 6): Pick List has no `transaction_date` of its own; `creation`
			# is the one real Date/Datetime already on every row, same
			# choice this function's own Historial tab (bodega.js) already
			# made for an equivalent problem (`fg_started_on`, a narrower
			# field only ever set for a Pick List that was actually
			# started).
			"creation": pl.creation,
			"fg_started_by": pl.fg_started_by,
			"fg_started_on": pl.fg_started_on,
			"item_count": len(line_counts.get(pl.name, ())),
			"sales_order": sales_order,
			"commercial_name": _commercial_name(sales_order),
		}
		entries.append(entry)
	return entries



def _pick_list_bucket(pl, shortage_pick_lists):
	"""The one place Pick List operational state is decided, for both this
	function's own live queue and api.jefe_bodega's Pick List history view
	(Commit 22.9 -- imported from there, never re-derived): docstatus==1
	(submitted) -> "listos"; else an OPEN Reporte de Faltante linked (per
	`shortage_pick_lists`, e.g. from _open_shortage_pick_lists() below) ->
	"con_faltantes"; else fg_started_by set -> "en_alistamiento"; else ->
	"pendientes". `pl` needs only .docstatus/.name/.fg_started_by."""
	if pl.docstatus == 1:
		return "listos"
	if pl.name in shortage_pick_lists:
		return "con_faltantes"
	if pl.fg_started_by:
		return "en_alistamiento"
	return "pendientes"


def _open_shortage_pick_lists(names):
	"""Pick Lists (from `names`) that currently have an OPEN Reporte de
	Faltante linked -- the exact relation get_queue() above already uses
	inline; factored out here so api.jefe_bodega's Pick List history view
	(Commit 22.9) can compute the same _pick_list_bucket() input without
	re-deriving the query. One batched IN query, never one per Pick List."""
	if not names:
		return set()
	return set(
		frappe.get_list(
			"Reporte de Faltante",
			filters={"pick_list": ["in", names], "status": ["in", OPEN_SHORTAGE_STATUSES]},
			pluck="pick_list",
		)
	)


def _normalize_order_observation(value):
	"""Hotfix 25.26.2 -- same contract as facturacion._clean_order_observations()
	(kept local on purpose: facturacion.py already imports from this module,
	so importing back would be circular): None/""/whitespace-only -> "",
	otherwise trimmed at the ends only, internal line breaks untouched."""
	return (value or "").strip()


def _order_observations_for(pl):
	"""Hotfix 25.26.2 -- read-only `Sales Order.fg_observations` (the ONLY
	source) for every DISTINCT Sales Order referenced by an already-
	authorized Pick List, in order of first appearance in `locations`.
	One query for all of them (never one per row), and only Sales Orders
	of the Pick List's own Company are ever exposed. Entries whose
	observation is empty after trimming are omitted -- the page renders no
	block at all when this list is empty."""
	sales_orders = []
	for row in pl.get("locations") or []:
		if row.sales_order and row.sales_order not in sales_orders:
			sales_orders.append(row.sales_order)
	if not sales_orders:
		return []

	rows = frappe.db.get_values(
		"Sales Order",
		{"name": ["in", sales_orders]},
		["name", "company", "fg_observations"],
		as_dict=True,
	)
	by_name = {r.name: r for r in rows}

	result = []
	for so in sales_orders:
		row = by_name.get(so)
		if not row or row.company != pl.company:
			continue
		text = _normalize_order_observation(row.fg_observations)
		if text:
			result.append({"sales_order": so, "commercial_name": root_commercial_name(so), "text": text})
	return result


@frappe.whitelist()
def get_pick_list(name):
	"""Minimal, UI-ready view of one Pick List -- not the full document.

	Availability per row is read live from Bin via ERPNext's own
	`get_actual_qty` helper (same one Pick List's own code uses), not cached
	from whatever was on the row when it was created.
	"""
	_require_login()

	pl = frappe.get_doc("Pick List", name)
	pl.check_permission("read")

	row_names = [row.name for row in pl.get("locations")]
	shortage_rows = _get_shortage_report_rows(row_names)

	rows = []
	for row in pl.get("locations"):
		rows.append(
			{
				"row_name": row.name,
				"item_code": row.item_code,
				"item_name": row.item_name,
				"description": row.description,
				# PENDING (tracked separately as "Bodega UOM normalization"):
				# qty_solicitada/qty_alistada/qty_disponible below are all in
				# Stock UOM (native Pick List Item convention), but "uom"
				# here is the transactional UOM, not stock_uom -- they only
				# look consistent while conversion_factor == 1. Deliberately
				# not touched by the qty-stepper coalescing bugfix.
				"uom": row.uom,
				"warehouse": row.warehouse,
				"qty_solicitada": row.stock_qty,
				"qty_alistada": row.picked_qty,
				"qty_disponible": flt(get_actual_qty(row.item_code, row.warehouse)),
				"has_shortage_report": row.name in shortage_rows,
			}
		)

	sales_order = next((row.sales_order for row in pl.get("locations") if row.sales_order), None)
	invoiced_with_shortage = shortage_invoice.is_invoiced_with_shortage(pl)
	groups = _commercial_groups(pl, rows)

	return {
		"name": pl.name,
		"docstatus": pl.docstatus,
		"status": pl.status,
		"purpose": pl.purpose,
		"parent_warehouse": pl.parent_warehouse,
		"warehouses": sorted({row.warehouse for row in pl.get("locations") if row.warehouse}),
		"customer": pl.customer,
		"sales_order": sales_order,
		"commercial_name": root_commercial_name(sales_order) if sales_order else None,
		"fg_started_by": pl.fg_started_by,
		"fg_started_on": pl.fg_started_on,
		# Hotfix 25.26.2 -- read-only; [] when no order has an observation.
		"order_observations": _order_observations_for(pl),
		# Facturación con faltantes: already invoiced in full while picking
		# is pending -- only a COMPLETE picking can finish it.
		"invoiced_with_shortage": invoiced_with_shortage,
		"force_complete_without_stock": bodega_settings.state(),
		"invoiced_with_shortage_message": (
			_(shortage_invoice.MSG_INVOICED_WITH_SHORTAGE) if invoiced_with_shortage else None
		),
		"rows": rows,
		# HOTFIX cantidades divididas -- what Bodega SEES: one commercial line
		# per Sales Order line (rows above stay for compatibility/detail).
		"groups": groups,
	}


def _commercial_groups(pl, rows):
	"""One entry per commercial line (Sales Order line + item), in physical
	STOCK units -- what Bodega counts on the shelf -- with the line's
	commercial unit alongside. Availability is read ONCE per item+warehouse
	(two rows of the same product in the same warehouse never double the
	available stock). The internal rows travel in `assignments`."""
	by_row = {r["row_name"]: r for r in rows}
	out = []
	available_seen = {}
	for key, members in commercial_lines.group_rows(pl.get("locations") or []):
		first = members[0]
		so_item = (
			frappe.db.get_value("Sales Order Item", first.sales_order_item, ["uom", "conversion_factor", "qty"], as_dict=True)
			if first.sales_order_item
			else None
		)
		requested = sum(flt(m.stock_qty) for m in members)
		picked = sum(flt(m.picked_qty) for m in members)
		available = 0.0
		for wh in sorted({m.warehouse for m in members if m.warehouse}):
			if (first.item_code, wh) not in available_seen:
				available_seen[(first.item_code, wh)] = by_row.get(
					next(m.name for m in members if m.warehouse == wh), {}
				).get("qty_disponible", 0.0)
			available += flt(available_seen[(first.item_code, wh)])
		stock_uom = first.get("stock_uom") or frappe.get_cached_value("Item", first.item_code, "stock_uom")
		out.append(
			{
				"group": commercial_lines.group_id(key),
				"row_name": commercial_lines.group_id(key),  # identity used by the page's stepper
				"item_code": first.item_code,
				"item_name": first.item_name,
				"uom": stock_uom,
				"commercial_uom": so_item.uom if so_item else first.uom,
				"commercial_factor": flt(so_item.conversion_factor) if so_item else flt(first.conversion_factor) or 1,
				"commercial_qty": flt(so_item.qty) if so_item else None,
				"warehouse": ", ".join(sorted({m.warehouse for m in members if m.warehouse})),
				"qty_solicitada": requested,
				"qty_alistada": picked,
				"qty_disponible": available,
				"qty_faltante": max(flt(requested - min(available, requested), 6), 0.0),
				"has_shortage_report": any(by_row.get(m.name, {}).get("has_shortage_report") for m in members),
				"assignments": [
					{
						"row_name": m.name,
						"warehouse": m.warehouse,
						"qty_solicitada": flt(m.stock_qty),
						"qty_alistada": flt(m.picked_qty),
						"has_shortage_report": by_row.get(m.name, {}).get("has_shortage_report", False),
					}
					for m in members
				],
			}
		)
	return out


def _group_members(pl, group):
	members = commercial_lines.find_group(pl.get("locations") or [], group)
	if not members:
		frappe.throw(_("El producto indicado no pertenece a este Pick List."))
	return members


def _distribute(members, total):
	"""Spread `total` stock units over the group's rows in their order, each
	up to its own requested quantity -- the backend, never the page, decides
	which internal row receives what."""
	remaining = flt(total, 6)
	out = []
	for m in members:
		take = min(flt(m.stock_qty), max(remaining, 0.0))
		out.append((m, flt(take, 6)))
		remaining = flt(remaining - take, 6)
	return out


@frappe.whitelist()
def set_group_picked_qty(name, group, qty):
	"""HOTFIX cantidades divididas -- ALISTADO of a commercial line: the total
	units picked for the line, distributed over its internal rows. Same
	rules as set_picked_qty() (0 <= qty <= requested, draft only), one save."""
	_require_login()
	pl = frappe.get_doc("Pick List", name)
	pl.check_permission("write")
	if pl.docstatus != 0:
		frappe.throw(_("No se puede modificar un Pick List que ya fue finalizado o cancelado."))
	members = _group_members(pl, group)
	qty = flt(qty)
	requested = sum(flt(m.stock_qty) for m in members)
	if qty < 0:
		frappe.throw(_("La cantidad alistada no puede ser negativa."))
	precision = members[0].precision("picked_qty") or 6
	if flt(qty, precision) > flt(requested, precision):
		frappe.throw(
			_("La cantidad alistada ({0}) no puede superar la cantidad solicitada ({1}) de {2}.").format(
				qty, requested, members[0].item_name or members[0].item_code
			)
		)
	for m, take in _distribute(members, qty):
		m.picked_qty = take
	_lock_manual_picking(pl)
	try:
		pl.save()
	except frappe.exceptions.TimestampMismatchError:
		frappe.throw(
			_("Otro usuario modificó este Pick List al mismo tiempo. Actualiza y vuelve a intentar."),
			exc=frappe.exceptions.TimestampMismatchError,
		)
	return {"group": group, "picked_qty": sum(flt(m.picked_qty) for m in members)}


@frappe.whitelist()
def report_group_shortage(name, group, qty_disponible, shortage_reason, resolution_note=None):
	"""HOTFIX cantidades divididas -- REPORTAR FALTANTE of a commercial line:
	`qty_disponible` is what Bodega really found for the WHOLE line; it is
	distributed over the internal rows and every row left short gets its own
	Reporte de Faltante through report_shortage() (same rules, idempotent)."""
	_require_login()
	pl = frappe.get_doc("Pick List", name)
	pl.check_permission("write")
	members = _group_members(pl, group)
	available = flt(qty_disponible)
	if available < 0:
		frappe.throw(_("La cantidad disponible no puede ser negativa."))
	requested = sum(flt(m.stock_qty) for m in members)
	if available >= requested:
		frappe.throw(_("La cantidad disponible cubre lo solicitado: no hay faltante que reportar."))
	reports = []
	for m, take in _distribute(members, available):
		if take < flt(m.stock_qty):
			reports.append(report_shortage(name, m.name, take, shortage_reason, resolution_note))
	return {"group": group, "reports": reports, "qty_faltante": flt(requested - available, 6)}


@frappe.whitelist()
def start_picking(name):
	"""Mark a Pick List as started by the current user.

	Concurrency: frappe already detects two overlapping writers on the same
	document (Document.check_if_latest loads the row with `FOR UPDATE` and
	compares the `modified` timestamp), raising TimestampMismatchError -- no
	manual locking is added here. What IS added on top of that native
	mechanism is the explicit "already started" check below, so that even in
	the non-concurrent case (second employee opens it a minute later) the
	original fg_started_by/fg_started_on are never silently overwritten.
	"""
	_require_login()

	pl = frappe.get_doc("Pick List", name)
	pl.check_permission("write")

	if pl.docstatus != 0:
		frappe.throw(_("Solo se puede iniciar el alistamiento de un Pick List en borrador."))

	if pl.fg_started_by:
		frappe.throw(
			_("Este Pick List ya fue iniciado por {0} el {1}.").format(
				pl.fg_started_by, pl.fg_started_on
			)
		)

	pl.fg_started_by = frappe.session.user
	pl.fg_started_on = now_datetime()
	_lock_manual_picking(pl)

	try:
		pl.save()
	except frappe.exceptions.TimestampMismatchError:
		frappe.throw(
			_("Otro usuario ya está iniciando este Pick List. Actualiza la pantalla e intenta de nuevo."),
			exc=frappe.exceptions.TimestampMismatchError,
		)

	return {"name": pl.name, "fg_started_by": pl.fg_started_by, "fg_started_on": pl.fg_started_on}


@frappe.whitelist()
def set_picked_qty(name, row_name, qty):
	"""Set the picked quantity for one Pick List Item row.

	`row_name` is validated against this specific Pick List (see
	_get_pick_list_row) so a row from a different Pick List can never be
	targeted through this call.

	Commit 25.9 -- `picked_qty` represents the quantity Bodega physically
	found and set aside, which is allowed to be anywhere from 0 up to what
	was actually REQUESTED on this row (`row.stock_qty`, "Solicitado" in the
	UI) -- never bounded by the ERP's own live stock figure
	(`Bin.actual_qty`), which this site's opening inventory frequently
	leaves at 0 even for items that physically exist. This used to reuse
	ERPNext's own Stock Settings.over_delivery_receipt_allowance as the
	ceiling; that made the "picked <= requested" guarantee depend on a
	global, independently-configurable percentage instead of being a hard
	rule (an administrator raising that setting would silently have let
	over-picking through) -- replaced with a direct, deterministic bound
	against `row.stock_qty` itself, decimal-tolerant via the field's own
	precision (same utility, same tolerance, `fulfillment/pick_list_mixin.py`'s
	own `validate_stock_qty()` override uses to enforce this identical rule
	again, authoritatively, the moment `doc.save()` below actually runs --
	see that module's own docstring for the full incident writeup on why a
	second, doctype-level enforcement point is what actually makes this
	unavoidable, not just this early, friendlier check).
	`_lock_manual_picking` is called before saving in case this is the first
	write on the document (see its docstring for why that matters).
	"""
	_require_login()

	pl = frappe.get_doc("Pick List", name)
	pl.check_permission("write")

	if pl.docstatus != 0:
		frappe.throw(_("No se puede modificar un Pick List que ya fue finalizado o cancelado."))

	row = _get_pick_list_row(pl, row_name)

	qty = flt(qty)
	if qty < 0:
		frappe.throw(_("La cantidad alistada no puede ser negativa."))

	if row.stock_qty:
		precision = row.precision("picked_qty") or 6
		requested_qty = flt(row.stock_qty, precision)
		if flt(qty, precision) > requested_qty:
			frappe.throw(
				_(
					"La cantidad alistada ({0}) no puede superar la cantidad solicitada ({1}) "
					"para la fila {2}."
				).format(qty, requested_qty, row.idx)
			)

	row.picked_qty = qty
	_lock_manual_picking(pl)

	try:
		pl.save()
	except frappe.exceptions.TimestampMismatchError:
		frappe.throw(
			_("Otro usuario modificó este Pick List al mismo tiempo. Actualiza y vuelve a intentar."),
			exc=frappe.exceptions.TimestampMismatchError,
		)

	updated_row = _get_pick_list_row(pl, row_name)
	return {"row_name": row_name, "picked_qty": updated_row.picked_qty}


def _existing_shortage_report_for_row(row_name):
	"""The one Reporte de Faltante already filed for this exact Pick List
	Item row, if any -- ANY status (Abierto/En Proceso/Resuelto), not just
	open ones. Commit 25.5's own audit (see report_shortage()'s docstring)
	found every existing consumer of "has this row been reported"
	(_get_shortage_report_rows(), used by both get_pick_list()'s
	has_shortage_report and finish_picking()'s undisclosed-shortfall
	check) already treats a Resuelto report as still counting -- there is
	no code path anywhere in this app that expects or needs a second
	report on the same row after the first resolves. So this check is
	status-blind on purpose, matching that already-established model, not
	a new, narrower rule invented for this commit.

	frappe.get_list (not get_all): report_shortage()'s own caller already
	has Reporte de Faltante read (Bodega's Custom DocPerm grants
	create/read/write), so this stays permission-scoped like every other
	read in this module."""
	names = frappe.get_list(
		"Reporte de Faltante",
		filters={"pick_list_item": row_name},
		fields=["name", "qty_solicitada", "qty_disponible", "qty_faltante", "status"],
		limit=1,
	)
	return names[0] if names else None


@frappe.whitelist()
def report_shortage(pick_list, row_name, qty_disponible, shortage_reason, resolution_note=None):
	"""Report a physical shortage found while picking (detected_by="Bodega").

	Item/Warehouse/Sales Order are always derived from `row_name` after
	confirming it belongs to `pick_list` -- never accepted as raw input.
	shortage_reason's "required" rule lives in the doctype itself (Commit 2),
	not duplicated here. Only ever creates one Reporte de Faltante; never
	touches Stock Ledger, Bin or any inventory record.

	Commit 25.5 -- idempotent by construction, not just by convention: the
	operational identity this dedupes on is `pick_list_item` (this exact
	Pick List Item row's own `name`) -- the most specific, already-stable
	key this app has for one physical picking attempt (Pick List rows
	never get silently rebuilt out from under a caller once
	`pick_manually=1` is set, see `_lock_manual_picking()`'s own
	docstring). Deliberately NOT item_code+warehouse (would block
	legitimate, unrelated shortages for the same product on a different
	order/Pick List) and NOT sales_order_item alone (a re-picked/amended
	order gets its own new Pick List Item row and its own new report,
	correctly, by design -- see test_sales_order_modification.py).

	Two layers, both required, neither one alone sufficient:
	1. A cheap pre-check (`_existing_shortage_report_for_row()`) so the
	   overwhelmingly common case -- a UI double-click, or a human simply
	   repeating the action -- returns the existing report immediately,
	   without ever attempting a second insert or touching the DB's own
	   constraint machinery.
	2. `pick_list_item` also carries a real MariaDB UNIQUE INDEX
	   (reporte_de_faltante.json, `"unique": 1`, confirmed live to exclude
	   NULL from the constraint -- a Fulfillment-Engine report, which
	   never sets this field, is entirely unaffected) -- the actual
	   atomicity guarantee for two genuinely concurrent requests that both
	   pass the pre-check before either commits. The second `insert()` to
	   reach the database raises `frappe.UniqueValidationError`; caught
	   below, re-reads whichever report won the race, and returns it the
	   exact same way a sequential duplicate would have been returned.
	   No `SELECT ... FOR UPDATE` needed -- the constraint itself is the
	   lock, scoped no more broadly than the one row it actually protects.

	A second call is never a silent no-op: the response always carries
	`already_exists` so the caller (bodega.js) can tell a genuinely new
	report apart from a repeat that returned an existing one -- including
	when the repeat's own `qty_disponible` differs from the original.
	Never overwrites `qty_solicitada`/`qty_disponible`/`qty_faltante` on
	an existing report to match a later, different call's input -- the
	existing report's own numbers are always what comes back.
	"""
	_require_login()

	pl = frappe.get_doc("Pick List", pick_list)
	pl.check_permission("write")

	if pl.docstatus == 2:
		frappe.throw(_("No se puede reportar un faltante sobre un Pick List cancelado."))

	row = _get_pick_list_row(pl, row_name)

	qty_disponible = flt(qty_disponible)
	if qty_disponible < 0:
		frappe.throw(_("La cantidad disponible no puede ser negativa."))

	existing = _existing_shortage_report_for_row(row_name)
	if existing:
		return {
			"name": existing.name,
			"already_exists": True,
			"qty_faltante": existing.qty_faltante,
			"status": existing.status,
		}

	try:
		report_name = _create_shortage_report(
			pick_list_doc=pl,
			row=row,
			qty_disponible=qty_disponible,
			shortage_reason=shortage_reason,
			detected_by="Bodega",
			resolution_note=resolution_note,
		)
	except frappe.UniqueValidationError:
		# Genuine race: another request for this exact row won the insert
		# between our own pre-check above and this one. Not an error from
		# the caller's point of view -- resolve it exactly like a
		# sequential repeat would have been resolved.
		existing = _existing_shortage_report_for_row(row_name)
		return {
			"name": existing.name,
			"already_exists": True,
			"qty_faltante": existing.qty_faltante,
			"status": existing.status,
		}

	report = frappe.get_doc("Reporte de Faltante", report_name)
	return {
		"name": report_name,
		"already_exists": False,
		"qty_faltante": report.qty_faltante,
		"status": report.status,
	}


@frappe.whitelist()
def finish_picking(name):
	"""COMPLETAR PEDIDO -- see _finish_picking(). INVENTARIO-OUT-01: wrapped
	in the same bounded retry (3 attempts, whole-transaction rollback) as
	api.recorridos/jefe_bodega's own write endpoints: two completions
	competing for the same Bin can hit MariaDB's snapshot-isolation conflict
	(1020, raised as QueryDeadlockError) when the second one takes its lock
	after the first one committed. The retry re-runs everything with fresh
	data -- it then returns already_completed, or refuses for insufficient
	stock -- never a raw deadlock, never half-applied."""
	from fabergray_erp.api.recorridos import _retrying_on_deadlock

	return _retrying_on_deadlock(_finish_picking)(name)


def _finish_picking(name):
	"""Submit a Pick List through its standard ERPNext submit flow.

	Does not invent a new status: `pl.submit()` is what runs Pick List's own
	`before_submit`/`on_submit` (including `update_sales_order_picking_status`,
	which is what actually updates the Sales Order's `per_picked`). What this
	function adds on top is a pre-submit guard, because Pick List's own
	`validate_picked_items()` silently sets `picked_qty = stock_qty` for any
	row left at exactly 0 (unless `scan_mode` is on) -- i.e. ERPNext's own
	submit would quietly report a fully-zero, reported shortage as "fully
	picked". So:

	- any row picked short of what was requested MUST already have a Reporte
	  de Faltante against it (created via report_shortage) -- otherwise this
	  throws and refuses to finish, so a shortfall can never reach submit
	  undocumented;
	- a row picked at exactly 0 -- even with a Reporte de Faltante -- still
	  blocks finishing, because there is no safe way to submit it without
	  ERPNext's own logic overwriting that 0 into "fully picked". Rows picked
	  partially (>0 but < requested) are safe and go through unchanged, since
	  that native auto-fill only triggers on an untouched 0.

	This means: if the pick is complete, or every shortfall is a disclosed
	partial pick, per_picked ends up correct via ERPNext's native mechanism.
	A pick list can never look "completely alistado" via this API when it
	physically isn't.

	INVENTARIO-OUT-01 -- COMPLETAR PEDIDO is also where the stock leaves the
	inventory: right after the submit, ONE native Material Issue for the
	picked units (stock_issue_service.create_stock_issue()), in the same
	transaction. Order: lock its Bin rows, then the Pick List -> re-read it -> validate
	state and every picked_qty -> validate stock (negative stock is not
	allowed) -> submit + Material Issue under a savepoint, so any failure
	leaves the Pick List a draft with nothing issued. Idempotent: a second
	call (double click, retry, a concurrent request that waited on the lock)
	finds the submitted Material Issue and returns already_completed=True
	without creating anything -- only when that issue covers every line; a
	submitted Pick List with units still pending refuses with
	IncompleteStockIssueError (see _throw_incomplete_stock_issue()).
	"""
	_require_login()

	frappe.get_doc("Pick List", name).check_permission("write")

	return _complete_pick_list(name, honor_force_policy=True)


#: Comment on a Pick List whose Material Issue really used the exception.
FORCED_COMPLETION_NOTE = (
	"Pedido completado sin inventario suficiente porque el modo 'Completar pedidos sin importar "
	"inventario' estaba ACTIVADO por política de Bodega."
)


def _complete_pick_list(name, prepare=None, system_action=False, honor_force_policy=False):
	"""The body of COMPLETAR PEDIDO, shared by finish_picking() (Bodega) and
	fulfillment.resolved_shortage_service (Jefe de Bodega's "Validar pedidos
	con faltantes resueltos") -- one implementation of lock -> re-read ->
	idempotency -> guards -> stock validation -> submit + Material Issue.

	`prepare(pl)` runs on the locked, freshly re-read Pick List only once it
	is known to be a DRAFT (a submitted or cancelled one has already
	returned/raised above), before the picking guards: it may only change
	the in-memory document (picked_qty, fg_started_by...) or raise --
	nothing is written until the submit below, inside the savepoint, so a
	refusal or any later failure leaves the Pick List as it was. Every guard
	after it still applies to what it prepared.

	`system_action` is set ONLY by that service, after its own explicit role
	check (Jefe de Bodega / System Manager): it lets the submit run without
	Pick List submit permission, which Jefe de Bodega does not hold. Nothing
	else is skipped -- locking, idempotency, shortage-report guards, stock
	validation, the Pick List/Stock Entry guards and the savepoint all run
	exactly as for Bodega."""
	# Lock order: the stock (Bin rows) first, then the Pick List -- see
	# lock_stock_for_pick_list(). Two requests for the same Pick List or the
	# same stock serialize here, and the second one re-reads the first one's
	# committed result.
	lock_stock_for_pick_list(name)
	pl = frappe.get_doc("Pick List", name, for_update=True)

	if pl.docstatus == 1:
		stock_entry = get_stock_issue(pl.name)
		pending = pending_issue_rows(pl)
		if stock_entry and not pending:
			return _finish_picking_result(pl, stock_entry, already_completed=True)
		if pending:
			_throw_incomplete_stock_issue(pl, pending)

	if pl.docstatus != 0:
		frappe.throw(_("Este Pick List ya fue finalizado o cancelado."))

	if prepare:
		prepare(pl)

	# Facturación con faltantes: a draft already invoiced in full only
	# finishes with every line picked -- a partial finish would rebuild the
	# missing units as a second, separately invoiceable Pick List.
	shortage_invoice.assert_can_finish(pl)

	if not pl.fg_started_by:
		frappe.throw(_("No se puede finalizar un alistamiento que no ha sido iniciado."))

	if not pl.get("locations"):
		frappe.throw(_("El Pick List no tiene líneas para alistar."))

	row_names = [row.name for row in pl.get("locations")]
	reported_rows = _get_shortage_report_rows(row_names)

	# Centro de Faltantes (approved): a line whose shortage the Jefe de
	# Bodega SENT TO PRODUCCIÓN is managed administratively. Only on Bodega's
	# own COMPLETAR PEDIDO and only with "Completar pedidos sin importar
	# inventario" ON, its 0 picked units no longer block: the order closes
	# with what was really picked (nothing invented, no extra stock movement)
	# and the product stays pending in Producción, traceable on its open
	# Reporte de Faltante. Every other guard below still applies.
	production_rows = set()
	sent_to_production = _production_managed_rows(row_names) if honor_force_policy else set()
	if sent_to_production and bodega_settings.force_complete_enabled():
		production_rows = sent_to_production

	undisclosed_rows = []
	zero_qty_rows = []
	for row in pl.get("locations"):
		shortfall = flt(row.stock_qty) - flt(row.picked_qty)
		if shortfall <= 0:
			continue
		if row.name not in reported_rows:
			undisclosed_rows.append(row.idx)
		elif flt(row.picked_qty) == 0 and row.name not in production_rows:
			zero_qty_rows.append(row)

	if undisclosed_rows:
		frappe.throw(
			_(
				"No se puede finalizar: la(s) fila(s) {0} tienen menos cantidad alistada de la "
				"solicitada y no tienen un Reporte de Faltante. Alista la cantidad disponible o "
				"reporta el faltante antes de terminar."
			).format(", ".join(str(idx) for idx in undisclosed_rows))
		)

	if zero_qty_rows:
		# HOTFIX cantidades divididas: never suggest removing products or
		# changing the order's quantities -- only the authorized options.
		products = ", ".join(
			sorted({f"{row.item_name or row.item_code} ({flt(row.stock_qty) - flt(row.picked_qty):g})" for row in zero_qty_rows})
		)
		frappe.throw(
			_(
				"No se puede completar todavía: {0} tiene(n) un faltante reportado sin unidades alistadas. "
				"Opciones autorizadas: 1) cuando llegue el inventario, Jefe de Bodega lo completa con "
				"«Validar pedidos con faltantes resueltos»; 2) Jefe de Bodega puede autorizar «Facturación "
				"con faltantes»; 3) si la política «Completar pedidos sin importar inventario» está activa, "
				"alista las unidades que físicamente tienes y completa el pedido. No elimines productos ni "
				"cambies las cantidades del pedido."
			).format(products)
			+ (
				" "
				+ _(
					"Este producto ya fue enviado a Producción: con «Completar pedidos sin importar inventario» "
					"activo, el pedido se completa con lo realmente alistado y el producto queda pendiente de fabricación."
				)
				if any(row.name in sent_to_production for row in zero_qty_rows)
				else ""
			),
			title=_("Faltante pendiente"),
		)

	# HOTFIX cantidades divididas -- quantity conservation against the Sales
	# Order line (independent of the document's previous version): nothing
	# duplicated, nothing lost (deleted rows / orphan shortage reports).
	pick_list_guard.assert_quantities_conserved(pl, _("completarse"))

	# "Completar pedidos sin importar inventario" (fulfillment.bodega_settings):
	# only Bodega's own COMPLETAR PEDIDO honors it (honor_force_policy), read
	# fresh from the DB right here -- after the locks and every picking
	# guard above, which still apply in full. ON only lifts the "not enough
	# Bin.actual_qty" refusal; the Material Issue itself is still real.
	forced = honor_force_policy and bodega_settings.force_complete_enabled()
	if not forced:
		# Fail before writing anything when the picked units are not in stock.
		validate_stock_for_issue(pending_issue_rows(pl))

	# rows sent to Producción left at 0: keep their real 0 through submit
	_mark_production_pending(
		pl, [row.name for row in pl.get("locations") if row.name in production_rows and flt(row.picked_qty) == 0]
	)

	frappe.db.savepoint(FINISH_PICKING_SAVEPOINT)
	if system_action:
		pl.flags.ignore_permissions = True
	try:
		with controlled_pick_list_submit(pl.name):
			pl.submit()
		stock_entry = create_stock_issue(pl, allow_shortage=forced)
		if stock_entry and stock_entry.flags.get("fg_forced_shortages"):
			pl.add_comment("Comment", _(FORCED_COMPLETION_NOTE))
	except frappe.QueryDeadlockError:
		raise  # InnoDB already aborted the whole transaction (savepoint gone): finish_picking() retries it
	except frappe.exceptions.TimestampMismatchError:
		frappe.db.rollback(save_point=FINISH_PICKING_SAVEPOINT)
		frappe.throw(
			_("Otro usuario modificó este Pick List al mismo tiempo. Actualiza y vuelve a intentar."),
			exc=frappe.exceptions.TimestampMismatchError,
		)
	except Exception:
		frappe.db.rollback(save_point=FINISH_PICKING_SAVEPOINT)
		raise

	pending_production = [
		row for row in pl.get("locations") if row.name in production_rows and flt(row.stock_qty) > flt(row.picked_qty)
	]
	if pending_production:
		pl.add_comment(
			"Comment",
			_("Completado administrativamente con producto pendiente de fabricación (enviado a Producción): {0}. No se registraron unidades alistadas ni salidas de inventario por esas cantidades; no despachar hasta que existan físicamente.").format(
				", ".join(
					f"{row.item_name or row.item_code} ({flt(row.stock_qty) - flt(row.picked_qty):g})" for row in pending_production
				)
			),
		)

	result = _finish_picking_result(pl, stock_entry.name if stock_entry else None, already_completed=False)
	result["completed_without_stock"] = bool(stock_entry and stock_entry.flags.get("fg_forced_shortages"))
	result["pending_production"] = [
		{"item_code": row.item_code, "item_name": row.item_name, "qty": flt(row.stock_qty) - flt(row.picked_qty)}
		for row in pending_production
	]
	return result


_PRODUCTION_PENDING_TOKEN = object()


def _mark_production_pending(pl, row_names):
	pl.flags.fg_production_pending = (_PRODUCTION_PENDING_TOKEN, frozenset(row_names))


def production_pending_rows(pl):
	"""Rows COMPLETAR PEDIDO marked as "pending fabrication" (private token:
	no request, Desk or client can set it)."""
	mark = pl.flags.get("fg_production_pending")
	if not mark or mark[0] is not _PRODUCTION_PENDING_TOKEN:
		return frozenset()
	return mark[1]


def _production_managed_rows(row_names):
	"""Pick List Item rows whose OPEN Reporte de Faltante was sent to
	Producción (Gestion Faltante "Enviado a producción")."""
	if not row_names:
		return set()
	from fabergray_erp.compras_faltantes_service import ESTADO_PRODUCCION

	return set(
		frappe.db.sql(
			"""
			SELECT r.pick_list_item FROM `tabReporte de Faltante` r
			INNER JOIN `tabGestion Faltante` g ON g.reporte = r.name
			WHERE r.pick_list_item IN %(rows)s AND r.status IN ('Abierto', 'En Proceso') AND g.estado_compra = %(prod)s
			""",
			{"rows": tuple(row_names), "prod": ESTADO_PRODUCCION},
			pluck=True,
		)
	)


def _throw_incomplete_stock_issue(pl, pending):
	"""A SUBMITTED Pick List whose picked units did not all leave the
	inventory: no Material Issue at all (finished before INVENTARIO-OUT-01)
	or one that no longer covers every line (e.g. it was cancelled).
	COMPLETAR PEDIDO never issues a submitted Pick List -- that is the
	administrative historical review -- so it refuses with the exact state
	instead of answering "already completed". Same structured-detail channel
	as validate_stock_for_issue(): the exception's `detail` and the HTTP
	error body's `fg_incomplete_stock_issue`."""
	detail = {
		"pick_list": pl.name,
		"stock_entries": frappe.get_all(
			"Stock Entry",
			filters={"pick_list": pl.name, "purpose": "Material Issue", "docstatus": 1},
			pluck="name",
			order_by="creation asc",
		),
		"pending_rows": [
			{
				"pick_list_item": row.name,
				"item_code": row.item_code,
				"warehouse": row.warehouse,
				"picked_qty": flt(row.picked_qty),
				"delivered_qty": flt(row.delivered_qty),
				"transferred_qty": flt(row.transferred_qty),
				"pending_qty": qty,
			}
			for row, qty in pending
		],
	}
	frappe.local.response["fg_incomplete_stock_issue"] = detail
	exc = IncompleteStockIssueError()
	exc.detail = detail
	frappe.throw(
		_(
			"El Pick List {0} ya fue finalizado, pero su salida de inventario está incompleta: "
			"{1} línea(s) con unidades alistadas sin descontar. No se descontó nada; "
			"requiere revisión administrativa."
		).format(pl.name, len(pending)),
		title=_("Salida de inventario incompleta"),
		exc=exc,
	)


def _finish_picking_result(pl, stock_entry, already_completed):
	sales_orders = {row.sales_order for row in pl.get("locations") if row.sales_order}
	per_picked_by_so = {
		so: frappe.db.get_value("Sales Order", so, "per_picked") for so in sales_orders
	}

	return {
		"name": pl.name,
		"docstatus": pl.docstatus,
		"status": frappe.db.get_value("Pick List", pl.name, "status"),
		"per_picked_by_sales_order": per_picked_by_so,
		"stock_entry": stock_entry,
		"already_completed": already_completed,
	}


@frappe.whitelist()
def get_shortages(status=None):
	"""Reporte de Faltante records visible to the current Bodega user, for
	the "Faltantes" tab.

	Same read pattern as api.jefe_bodega.get_open_shortage_reports() (that
	function stays untouched -- this is Bodega's own version, not a call
	into the Jefe de Bodega module, which would be the wrong direction:
	jefe_bodega.py already imports from api.bodega, never the reverse).
	`frappe.get_list` (not `get_all`) so Role Permissions AND User
	Permissions apply automatically -- Reporte de Faltante has its own
	`warehouse` field, so the same per-Warehouse User Permission that
	already scopes Pick List/get_queue() scopes this list too, with no
	extra filtering written here.

	item_name is resolved by reading the linked Pick List first (a
	child-table lookup, exempt from its own permission model, after
	check_permission("read") on that specific Pick List) -- exactly like
	jefe_bodega.py's version does it, and still the PRIMARY source: it
	keeps working for a report whose Pick List still exists even if the
	item happens to sit outside whatever Item-level visibility rules a
	future change might add.

	Commit 25.3 -- FALLBACK added: a report the Fulfillment Engine
	created at `actual_qty=0` never has a Pick List at all (confirmed
	live, Commit 25.x's own audit -- `create_pick_list_for_available_
	stock()` returns `None` before building anything when nothing is
	theoretically available), so the Pick-List-only lookup always fell
	through to the bare `item_code` for exactly those reports -- the root
	cause of "Faltante 0002" instead of the real product name. Bodega's
	own read permission on Item (granted alongside get_inventory()
	below) was deliberately left unused for this originally; it is now
	used, but only as a SECOND source, batched once for the whole page
	via `_batch_item_names()` (never one query per row) -- the Pick List
	path above still wins whenever it has an answer.
	"""
	_require_login()
	frappe.has_permission("Reporte de Faltante", "read", throw=True)

	filters = {}
	if status:
		if status not in ALL_SHORTAGE_STATUSES:
			frappe.throw(_("Estado de faltante inválido: {0}").format(status))
		filters["status"] = status

	reports = frappe.get_list(
		"Reporte de Faltante",
		filters=filters,
		fields=[
			"name",
			"item_code",
			"warehouse",
			"sales_order",
			"pick_list",
			"pick_list_item",
			"qty_solicitada",
			"qty_disponible",
			"qty_faltante",
			"shortage_reason",
			"status",
			"reported_by",
			"reported_on",
		],
		order_by="reported_on desc",
		limit_page_length=0,
	)

	pick_list_cache = {}

	def _pick_list(pick_list_name):
		if pick_list_name not in pick_list_cache:
			doc = frappe.get_doc("Pick List", pick_list_name)
			doc.check_permission("read")
			pick_list_cache[pick_list_name] = doc
		return pick_list_cache[pick_list_name]

	commercial_name_cache = {}

	def _commercial_name(sales_order):
		if not sales_order:
			return None
		if sales_order not in commercial_name_cache:
			commercial_name_cache[sales_order] = root_commercial_name(sales_order)
		return commercial_name_cache[sales_order]

	item_name_by_code = _batch_item_names([r.item_code for r in reports])

	for report in reports:
		item_name = None
		if report.pick_list and report.pick_list_item:
			try:
				pl_doc = _pick_list(report.pick_list)
				rows = pl_doc.get("locations", {"name": report.pick_list_item})
				if rows:
					item_name = rows[0].item_name
			except frappe.PermissionError:
				# Report references a Pick List this user can no longer read
				# (e.g. outside their Warehouse User Permission any more).
				# Fall through to the batched Item lookup below rather than
				# failing the whole list.
				item_name = None

		report["item_name"] = item_name or item_name_by_code.get(report.item_code) or report.item_code
		report["reported_by_fullname"] = frappe.utils.get_fullname(report.reported_by)
		report["commercial_name"] = _commercial_name(report.sales_order)

	return reports


@frappe.whitelist()
def get_inventory():
	"""Read-only stock snapshot for the "Inventario" tab (Más section).

	Bin already had read=1 for the Bodega role before this commit (see
	get_pick_list()'s own use of get_actual_qty(), which reads Bin
	underneath). Item did not -- reading item_name/stock_uom for display is
	the one new permission this feature needed (Custom DocPerm, read=1
	only, same shape already granted to Vendedora -- no write/create/
	delete). `frappe.get_list` on both, never `get_all`, never
	`ignore_permissions` -- Role Permissions AND the existing per-Warehouse
	User Permission (already applied to Bin/Pick List, unchanged here)
	scope the Bin rows automatically. Read-only end to end: no Stock
	Entry, no Bin write, no adjustment path exists anywhere in this
	function or is reachable from it.
	"""
	_require_login()
	frappe.has_permission("Bin", "read", throw=True)
	frappe.has_permission("Item", "read", throw=True)

	bins = frappe.get_list(
		"Bin",
		fields=["item_code", "warehouse", "actual_qty", "reserved_qty", "projected_qty"],
		order_by="item_code asc",
		limit_page_length=0,
	)
	if not bins:
		return []

	item_codes = list({b.item_code for b in bins})
	items = frappe.get_list(
		"Item",
		filters={"name": ["in", item_codes]},
		fields=["name", "item_name", "stock_uom"],
		limit_page_length=0,
	)
	item_by_code = {i.name: i for i in items}
	# INVENTARIO-OUT-01 -- units already issued at COMPLETAR PEDIDO left
	# actual_qty; they must not also stay in the native (Sales Order based)
	# reserved_qty. The native Bin keeps counting them (no Delivery Note ever
	# lowers it, see issued_pending_delivery_qty()); these are the
	# OPERATIONAL figures. Read-only correction, Bin is never written.
	issued = issued_pending_delivery_qty(item_codes)

	result = []
	for b in bins:
		item = item_by_code.get(b.item_code)
		if not item:
			# Bin row for an item Bodega cannot (or can no longer) read via
			# Item -- skip rather than show a code with no name.
			continue
		reserved_qty = max(flt(b.reserved_qty) - issued.get((b.item_code, b.warehouse), 0.0), 0.0)
		result.append(
			{
				"item_code": b.item_code,
				"item_name": item.item_name,
				"uom": item.stock_uom,
				"warehouse": b.warehouse,
				"actual_qty": flt(b.actual_qty),
				"reserved_qty": reserved_qty,
				"available_qty": flt(b.actual_qty) - reserved_qty,
			}
		)
	return result

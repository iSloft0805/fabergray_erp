# -*- coding: utf-8 -*-
"""fabergray_erp/produccion_fabricacion_service.py -- Producción registers
what it really fabricated for the SOLICITUDES DE BODEGA (liquids sent from
Gestión de faltantes).

REALIZAR FABRICACIÓN (register_fabrication):
- one product + stock UOM (the consolidated row Producción sees), the
  quantity really made and the lot the operator types (free text, no ERPNext
  Batch); who / when are the server's own session user and clock;
- the quantity is assigned to that product's pending requests, OLDEST
  first (reported_on, then name), each request at most what it still lacks;
  partial fabrication keeps the rest pending; a quantity beyond every
  request is recorded as "sin asignar" (never lost, never invented);
- a request fully fabricated leaves the pending list (Completadas / history).

It NEVER moves stock, never creates or edits a Work Order, BOM or Stock
Entry, never resolves or edits the Reporte de Faltante and never sends
anything back to the Jefe de Bodega (approved: "el inventario por ahora no
tocamos nada"). Locks: the reports, then the Gestion rows (the same order as
compras_faltantes_service), so a Bodega action on the same shortage
serializes. Idempotent per client_request_id (unique index); a twin request
sent at the same time waits on the same locks and finds the first one."""

import re

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, now_datetime

from fabergray_erp import compras_faltantes_service as svc

DOCTYPE = "Registro de Fabricacion"
LINE_DOCTYPE = "Registro de Fabricacion Linea"
SOBRE_DOCTYPE = "Sobre Tecnico"
APPROVER_ROLES = ("Jefe de Producción", "System Manager")
APROBADO = "Aprobado"
RECHAZADO = "Rechazado"
PENDIENTE = "Pendiente"
APPROVALS = {"mp": "Aprobado de materia prima", "pt": "Aprobado de producto terminado"}
DOC_TYPES = (
	"Aprobado de materia prima",
	"Aprobado de producto terminado",
	"Ficha técnica",
	"Hoja de seguridad",
	"Certificado de análisis",
	"Otro",
)
ALLOWED_EXTENSIONS = ("pdf", "jpg", "jpeg", "png", "webp", "xlsx", "xls", "docx", "doc", "csv", "txt")
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_DOCS = 40
SOBRE_TEMPLATE = "fabergray_erp/templates/sobre_tecnico.html"
PRODUCTION_ROLES = ("Producción", "Jefe de Producción", "System Manager")
MAX_LOTE_LEN = 140
MAX_CANTIDAD = 1_000_000
MAX_OBSERVACIONES = 1000

_SERVICE_TOKEN = object()


class FabricacionError(frappe.ValidationError):
	pass


def _authorize(doc):
	doc.flags.fg_fabricacion_token = _SERVICE_TOKEN
	return doc


def is_authorized(doc):
	return doc.flags.get("fg_fabricacion_token") is _SERVICE_TOKEN


def _parse_qty(value):
	text = str(value if value is not None else "").strip().replace(" ", "")
	if "," in text:
		text = text.replace(".", "").replace(",", ".")
	if not re.fullmatch(r"\d+(\.\d+)?", text or ""):
		frappe.throw(_("Escribe la cantidad fabricada (un número mayor que cero)."), FabricacionError)
	qty = flt(text, 6)
	if qty <= 0 or qty > MAX_CANTIDAD:
		frappe.throw(_("La cantidad fabricada debe ser mayor que cero."), FabricacionError)
	return qty


def _request_id(value):
	value = str(value or "").strip()
	if not value or len(value) > 140:
		frappe.throw(_("Solicitud inválida: actualiza la pantalla e intenta de nuevo."), FabricacionError)
	return value


def _pending_rows(company, item_code, stock_uom, names=None):
	"""Decorated open requests of the product (sent to production, report
	not resolved, this company), oldest first, with what each still lacks."""
	conditions = ""
	params = {"company": company, "prod": svc.ESTADO_PRODUCCION, "item": item_code, "uom": stock_uom or ""}
	if names is not None:
		conditions = "AND g.name IN %(names)s"
		params["names"] = tuple(names) or ("",)
	rows = frappe.db.sql(
		f"""
		SELECT {svc._ROW_FIELDS} {svc._FROM}
		WHERE w.company = %(company)s AND r.status != 'Resuelto' AND g.estado_compra = %(prod)s
			AND g.item_code = %(item)s AND IFNULL(g.stock_uom, '') = %(uom)s {conditions}
		ORDER BY g.reported_on ASC, g.name ASC
		""",
		params,
		as_dict=True,
	)
	return [r for r in svc._decorate(rows) if r["qty_por_fabricar"] > 0]


def register_fabrication(item_code, stock_uom, cantidad, lote, observaciones=None, client_request_id=None, company=None):
	client_request_id = _request_id(client_request_id)
	existing = frappe.db.get_value(DOCTYPE, {"client_request_id": client_request_id}, "name")
	if existing:
		return fabrication_result(existing, repeated=True)
	item_code = str(item_code or "").strip()
	if not item_code or not frappe.db.exists("Item", item_code):
		frappe.throw(_("El producto no existe."), FabricacionError)
	qty = _parse_qty(cantidad)
	lote = str(lote or "").strip()
	if not lote:
		frappe.throw(_("Escribe el lote de lo fabricado."), FabricacionError)
	if len(lote) > MAX_LOTE_LEN:
		frappe.throw(_("El lote admite máximo {0} caracteres.").format(MAX_LOTE_LEN), FabricacionError)
	observaciones = str(observaciones or "").strip()[:MAX_OBSERVACIONES] or None
	company = company or svc._company()

	candidates = _pending_rows(company, item_code, stock_uom)
	if not candidates:
		frappe.throw(_("Este producto no tiene solicitudes de Bodega pendientes de fabricar."), FabricacionError)
	svc._lock_gestiones([r["name"] for r in candidates])
	existing = frappe.db.get_value(DOCTYPE, {"client_request_id": client_request_id}, "name")
	if existing:  # the twin of a double click finished while we waited
		return fabrication_result(existing, repeated=True)
	rows = _pending_rows(company, item_code, stock_uom, [r["name"] for r in candidates])  # fresh, under the locks
	if not rows:
		frappe.throw(_("Otro usuario ya registró la fabricación de estas solicitudes. Actualiza la pantalla."), FabricacionError)

	now = now_datetime()
	user = frappe.session.user
	doc = frappe.new_doc(DOCTYPE)
	doc.update(
		{
			"item_code": item_code,
			"item_name": rows[0]["item_name"],
			"stock_uom": rows[0]["stock_uom"],
			"cantidad": qty,
			"lote": lote,
			"responsable": user,
			"responsable_nombre": svc._user_fullname(user),
			"registrado_en": now,
			"observaciones": observaciones,
			"client_request_id": client_request_id,
		}
	)
	left = qty
	for row in rows:
		if left <= 0:
			break
		take = flt(min(left, row["qty_por_fabricar"]), 6)
		left = flt(left - take, 6)
		doc.append(
			"lineas",
			{
				"gestion_faltante": row["name"],
				"reporte": row["reporte"],
				"sales_order": row["sales_order"],
				"commercial_name": row["commercial_name"],
				"customer_name": row["customer_name"],
				"cantidad": take,
			},
		)
		gestion = frappe.get_doc(svc.GESTION_DOCTYPE, row["name"])
		gestion.qty_fabricada = flt(flt(gestion.qty_fabricada) + take, 6)
		done = gestion.qty_fabricada + 1e-9 >= flt(row["qty_pendiente"])
		if done:
			gestion.fabricacion_completa_en = now
		note = _("Fabricado {0} {1} · lote {2} · {3}").format(svc.fmt_qty(take), row["stock_uom"] or "", lote, svc.fmt_bogota(now))
		gestion.resultado_produccion = ((gestion.resultado_produccion or "") + "\n" + note).strip()[-1000:]
		gestion.actualizado_por = user
		gestion.actualizado_en = now
		svc._save(gestion)
	doc.cantidad_asignada = flt(qty - left, 6)
	doc.cantidad_sin_asignar = flt(left, 6)
	_authorize(doc)
	doc.flags.ignore_permissions = True
	try:
		doc.insert()
	except frappe.UniqueValidationError:
		frappe.throw(_("Esta fabricación ya fue registrada. Actualiza la pantalla."), FabricacionError)
	_create_envelope(doc)
	return fabrication_result(doc.name)


def fabrication_result(name, repeated=False):
	doc = frappe.get_doc(DOCTYPE, name)
	return {
		"name": doc.name,
		"repeated": bool(repeated),
		"item_code": doc.item_code,
		"item_name": doc.item_name,
		"stock_uom": doc.stock_uom,
		"cantidad": flt(doc.cantidad),
		"cantidad_asignada": flt(doc.cantidad_asignada),
		"cantidad_sin_asignar": flt(doc.cantidad_sin_asignar),
		"lote": doc.lote,
		"responsable_nombre": doc.responsable_nombre,
		"registrado_en_label": svc.fmt_bogota(doc.registrado_en),
		"observaciones": doc.observaciones or "",
		"sobre": _envelope_summary(doc.name),
		"lineas": [
			{
				"commercial_name": x.commercial_name or x.sales_order or x.reporte,
				"customer_name": x.customer_name or "",
				"cantidad": flt(x.cantidad),
			}
			for x in doc.lineas
		],
	}


def history(company, desde=None, hasta=None, txt=None, limit=500):
	"""COMPLETADAS: fabrication records grouped by Bogotá day and product,
	with the day's total and every record (lot, who, when, orders served).
	Company boundary: a record belongs to the company of the requests it
	served (their report's warehouse)."""
	params = {"company": company, "limit": min(max(cint(limit), 1), 2000)}
	conditions = [
		"EXISTS (SELECT 1 FROM `tabRegistro de Fabricacion Linea` l "
		"INNER JOIN `tabReporte de Faltante` rf ON rf.name = l.reporte "
		"INNER JOIN `tabWarehouse` wh ON wh.name = rf.warehouse "
		"WHERE l.parent = f.name AND wh.company = %(company)s)"
	]
	txt = str(txt or "").strip()[:140]
	if txt:
		conditions.append(
			"(f.item_name LIKE %(txt)s OR f.item_code LIKE %(txt)s OR f.lote LIKE %(txt)s OR f.responsable_nombre LIKE %(txt)s)"
		)
		params["txt"] = f"%{txt}%"
	rows = frappe.db.sql(
		f"SELECT f.name, f.registrado_en FROM `tab{DOCTYPE}` f WHERE {' AND '.join(conditions)} "
		"ORDER BY f.registrado_en DESC, f.name DESC LIMIT %(limit)s",
		params,
		as_dict=True,
	)
	desde = getdate(desde) if desde else None
	hasta = getdate(hasta) if hasta else None
	groups = {}
	for row in rows:
		day = svc.to_bogota(row.registrado_en).date()
		if (desde and day < desde) or (hasta and day > hasta):
			continue
		rec = fabrication_result(row.name)
		key = (day, rec["item_code"], rec["stock_uom"] or "")
		group = groups.setdefault(
			key,
			{"item_code": rec["item_code"], "item_name": rec["item_name"], "stock_uom": rec["stock_uom"], "total": 0.0, "registros": []},
		)
		group["total"] = flt(group["total"] + rec["cantidad"], 6)
		group["registros"].append(rec)
	days = {}
	for (day, _item, _uom), group in groups.items():
		days.setdefault(day, []).append(group)
	return {
		"dias": [
			{
				"dia": day.isoformat(),
				"dia_label": day.strftime("%d/%m/%Y"),
				"total_registros": sum(len(g["registros"]) for g in products),
				"productos": sorted(products, key=lambda g: g["item_name"] or ""),
			}
			for day, products in sorted(days.items(), reverse=True)
		]
	}


# ---------------------------------------------------------------------------
# SOBRE TÉCNICO digital (one per fabricated lot)
# ---------------------------------------------------------------------------


def _create_envelope(record):
	env = frappe.new_doc(SOBRE_DOCTYPE)
	env.update(
		{
			"registro_fabricacion": record.name,
			"item_code": record.item_code,
			"item_name": record.item_name,
			"lote": record.lote,
			"cantidad": record.cantidad,
			"stock_uom": record.stock_uom,
			"fabricado_en": record.registrado_en,
			"responsable_nombre": record.responsable_nombre,
			"estado": PENDIENTE,
			"mp_estado": PENDIENTE,
			"pt_estado": PENDIENTE,
		}
	)
	_save_env(env, insert=True)
	return env.name


def _save_env(env, insert=False):
	_authorize(env)
	env.flags.ignore_permissions = True
	if insert:
		env.insert()
	else:
		env.save()
	return env


def _envelope_summary(record_name):
	row = frappe.db.get_value(SOBRE_DOCTYPE, {"registro_fabricacion": record_name}, ["name", "estado", "mp_estado", "pt_estado"], as_dict=True)
	if not row:
		return None
	row["documentos"] = frappe.db.count("Sobre Tecnico Documento", {"parent": row.name, "parenttype": SOBRE_DOCTYPE})
	return row


def _envelope(name, for_update=False):
	name = str(name or "").strip()
	if not name or not frappe.db.exists(SOBRE_DOCTYPE, name):
		frappe.throw(_("El sobre técnico no existe."), frappe.DoesNotExistError)
	return frappe.get_doc(SOBRE_DOCTYPE, name, for_update=for_update)


def _check_company(env, company):
	"""Same boundary as the history: the requests this lot served."""
	ok = frappe.db.sql(
		"""SELECT 1 FROM `tabRegistro de Fabricacion Linea` l
		INNER JOIN `tabReporte de Faltante` rf ON rf.name = l.reporte
		INNER JOIN `tabWarehouse` wh ON wh.name = rf.warehouse
		WHERE l.parent = %s AND wh.company = %s LIMIT 1""",
		(env.registro_fabricacion, company),
	)
	if not ok:
		frappe.throw(_("El sobre técnico no existe."), frappe.PermissionError)


def can_approve(user=None):
	user = user or frappe.session.user
	return user == "Administrator" or bool(set(frappe.get_roles(user)) & set(APPROVER_ROLES))


def envelope_result(name, company):
	env = _envelope(name)
	_check_company(env, company)
	def approval(prefix):
		return {
			"tipo": APPROVALS[prefix],
			"estado": env.get(f"{prefix}_estado") or PENDIENTE,
			"por": env.get(f"{prefix}_por_nombre") or "",
			"en": svc.fmt_bogota(env.get(f"{prefix}_en")) if env.get(f"{prefix}_en") else "",
			"observaciones": env.get(f"{prefix}_observaciones") or "",
		}
	return {
		"name": env.name,
		"registro_fabricacion": env.registro_fabricacion,
		"item_code": env.item_code,
		"item_name": env.item_name,
		"lote": env.lote,
		"cantidad": flt(env.cantidad),
		"stock_uom": env.stock_uom,
		"fabricado_en": svc.fmt_bogota(env.fabricado_en),
		"responsable_nombre": env.responsable_nombre,
		"estado": env.estado,
		"revisiones": [
			{
				"tipo": r.tipo,
				"de": r.estado_anterior,
				"a": r.estado_nuevo,
				"rectificacion": bool(r.es_rectificacion),
				"por": r.por_nombre,
				"en": svc.fmt_bogota(r.en),
				"observaciones": r.observaciones or "",
				"motivo": r.motivo or "",
			}
			for r in env.revisiones
		],
		"mp": approval("mp"),
		"pt": approval("pt"),
		"puede_aprobar": can_approve(),
		"tipos_documento": list(DOC_TYPES),
		"documentos": [
			{
				"row": d.name,
				"tipo": d.tipo,
				"nombre": d.nombre,
				"tamano": cint(d.tamano),
				"subido_por": d.subido_por_nombre,
				"subido_en": svc.fmt_bogota(d.subido_en),
			}
			for d in env.documentos
		],
	}


def _overall(env):
	states = (env.mp_estado, env.pt_estado)
	if RECHAZADO in states:
		return RECHAZADO
	if all(x == APROBADO for x in states):
		return APROBADO
	return PENDIENTE


def set_approval(name, tipo, decision, observaciones, company, motivo=None):
	"""Aprobado / Rechazado of raw material (mp) or finished product (pt),
	Jefe de Producción / System Manager only.
	- Pendiente / Rechazado -> Aprobado or Rechazado (a rejection needs the
	  reason; Rechazado -> Aprobado after a reprocess is allowed);
	- an APPROVED one is definitive: it is only RECTIFIED (-> Rechazado) with a
	  mandatory reason, and it can never be "approved again".
	Every change is appended to the immutable revision history (the
	original approval is never overwritten there) and commented."""
	if not can_approve():
		frappe.throw(_("Solo Jefe de Producción puede aprobar el sobre técnico."), frappe.PermissionError)
	if tipo not in APPROVALS:
		frappe.throw(_("Tipo de aprobado inválido."), FabricacionError)
	if decision not in (APROBADO, RECHAZADO):
		frappe.throw(_("Decisión inválida."), FabricacionError)
	observaciones = str(observaciones or "").strip()[:MAX_OBSERVACIONES]
	motivo = str(motivo or "").strip()[:MAX_OBSERVACIONES]
	env = _envelope(name, for_update=True)
	_check_company(env, company)
	previous = env.get(f"{tipo}_estado") or PENDIENTE
	rectification = previous == APROBADO
	if rectification:
		if decision == APROBADO:
			frappe.throw(_("{0} ya está aprobado.").format(APPROVALS[tipo]), FabricacionError)
		if len(motivo) < 5:
			frappe.throw(_("Un aprobado definitivo solo se rectifica con motivo: escríbelo."), FabricacionError)
	if decision == RECHAZADO and len(observaciones or motivo) < 5:
		frappe.throw(_("Escribe el motivo del rechazo."), FabricacionError)
	now = now_datetime()
	env.set(f"{tipo}_estado", decision)
	env.set(f"{tipo}_por", frappe.session.user)
	env.set(f"{tipo}_por_nombre", svc._user_fullname(frappe.session.user))
	env.set(f"{tipo}_en", now)
	env.set(f"{tipo}_observaciones", observaciones or motivo or None)
	env.append(
		"revisiones",
		{
			"tipo": APPROVALS[tipo],
			"estado_anterior": previous,
			"estado_nuevo": decision,
			"es_rectificacion": 1 if rectification else 0,
			"por": frappe.session.user,
			"por_nombre": svc._user_fullname(frappe.session.user),
			"en": now,
			"observaciones": observaciones or None,
			"motivo": motivo or None,
		},
	)
	env.estado = _overall(env)
	_save_env(env)
	env.add_comment(
		"Info",
		_("{0}: {1} → {2} por {3}{4}{5}").format(
			APPROVALS[tipo],
			previous,
			decision,
			svc._user_fullname(frappe.session.user),
			f" ({observaciones})" if observaciones else "",
			_(" · RECTIFICACIÓN: {0}").format(motivo) if rectification else "",
		),
	)
	return envelope_result(env.name, company)


def guard_envelope_file_delete(doc, method=None):
	"""File on_trash: a technical document of a Sobre Técnico is never
	deleted (Desk / REST included) -- the envelope is evidence."""
	if doc.attached_to_doctype == SOBRE_DOCTYPE and not frappe.flags.get("fg_envelope_teardown"):
		frappe.throw(_("Los documentos del sobre técnico no se pueden eliminar."), frappe.PermissionError)


def add_document(name, tipo, filename, content, company):
	"""Private technical document (never a public file)."""
	import base64
	import os

	if tipo not in DOC_TYPES:
		frappe.throw(_("Tipo de documento inválido."), FabricacionError)
	filename = os.path.basename(str(filename or "").strip())[:120]
	ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
	if not filename or ext not in ALLOWED_EXTENSIONS:
		frappe.throw(_("Formato no permitido. Usa PDF, imagen, Excel, Word, CSV o texto."), FabricacionError)
	if isinstance(content, str):
		if "," in content and content.startswith("data:"):
			content = content.split(",", 1)[1]
		try:
			content = base64.b64decode(content, validate=True)
		except Exception:
			frappe.throw(_("El archivo no se pudo leer."), FabricacionError)
	if not content:
		frappe.throw(_("El archivo está vacío."), FabricacionError)
	if len(content) > MAX_FILE_BYTES:
		frappe.throw(_("El archivo supera 10 MB."), FabricacionError)
	env = _envelope(name, for_update=True)
	_check_company(env, company)
	if len(env.documentos) >= MAX_DOCS:
		frappe.throw(_("El sobre técnico admite máximo {0} documentos.").format(MAX_DOCS), FabricacionError)
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": filename,
			"attached_to_doctype": SOBRE_DOCTYPE,
			"attached_to_name": env.name,
			"is_private": 1,
			"content": content,
		}
	)
	file_doc.flags.ignore_permissions = True
	try:
		file_doc.insert()
	except frappe.ValidationError:
		raise
	except Exception:
		frappe.throw(_("El archivo no se pudo leer (¿está dañado?)."), FabricacionError)
	env.append(
		"documentos",
		{
			"tipo": tipo,
			"nombre": filename,
			"file": file_doc.name,
			"tamano": len(content),
			"subido_por": frappe.session.user,
			"subido_por_nombre": svc._user_fullname(frappe.session.user),
			"subido_en": now_datetime(),
		},
	)
	_save_env(env)
	return envelope_result(env.name, company)


def document_content(name, row, company):
	env = _envelope(name)
	_check_company(env, company)
	doc_row = next((d for d in env.documentos if d.name == row), None)
	if not doc_row:
		frappe.throw(_("El documento no existe."), frappe.DoesNotExistError)
	file_doc = frappe.get_doc("File", doc_row.file)
	# the exact bytes (File.get_content() may hand back decoded text)
	with open(file_doc.get_full_path(), "rb") as fh:
		return doc_row.nombre, fh.read()


def render_envelope_html(name, company):
	data = envelope_result(name, company)
	record = fabrication_result(data["registro_fabricacion"])
	return frappe.render_template(SOBRE_TEMPLATE, {"s": data, "r": record, "impreso_en": svc.fmt_bogota(now_datetime())})


def envelope_zip(name, company):
	"""DESCARGAR SOBRE TÉCNICO: one ZIP with the envelope summary (PDF; the
	HTML when the PDF engine is not available) and every document."""
	import io
	import re as _re
	import zipfile

	from frappe.utils.pdf import get_pdf

	data = envelope_result(name, company)
	html = render_envelope_html(name, company)
	safe = lambda t: _re.sub(r"[^A-Za-z0-9._-]+", "_", str(t or ""))[:80] or "archivo"  # noqa: E731
	buf = io.BytesIO()
	with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
		try:
			z.writestr(f"sobre_tecnico_{safe(data['lote'])}.pdf", get_pdf(html, {"page-size": "Letter", "margin-top": "10mm", "margin-bottom": "10mm", "margin-left": "10mm", "margin-right": "10mm"}))
		except Exception:
			z.writestr(f"sobre_tecnico_{safe(data['lote'])}.html", html)
		for i, d in enumerate(data["documentos"], start=1):
			filename, content = document_content(name, d["row"], company)
			z.writestr(f"documentos/{i:02d}_{safe(d['tipo'])}_{safe(filename)}", content)
	return f"Sobre-Tecnico-{safe(data['lote'])}.zip", buf.getvalue()


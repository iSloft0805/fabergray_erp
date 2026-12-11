// Copyright (c) 2026, Fabrigray SAS and contributors
// For license information, please see license.txt

frappe.provide("fabergray_erp");

frappe.pages["produccion"].on_page_load = function (wrapper) {
	var page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Producción"),
		single_column: true,
	});
	new fabergray_erp.Produccion(page);
};

// Fase 28.3 -- Page Producción: dashboard operativo de SOLO LECTURA sobre
// los Work Orders que 28.2 enruta desde un Reporte de Faltante.
// - acceso a la ruta: produccion.json's roles (Producción, Jefe de
//   Producción, System Manager); cada endpoint de api/produccion.py vuelve a
//   validar rol y empresa -- ocultar la Page nunca es la frontera;
// - todo estado, nivel de materiales y cantidad llega calculado por el
//   servidor (KPIs, pestañas, tarjetas y detalle salen de la misma SQL);
//   aquí solo se formatea, nunca se suman tarjetas ni se recalcula;
// - búsqueda, pestañas, filtros y paginación son server-side;
// - solo lectura: todas las llamadas son GET y no existe ningún botón de
//   fabricar, consumir, cancelar, editar BOM ni comprar (28.4);
// - todo texto que viene del servidor pasa por esc() antes de entrar al
//   HTML.
fabergray_erp.Produccion = class Produccion {
	constructor(page) {
		this.page = page;
		this.method_prefix = "fabergray_erp.api.produccion.";
		this.busy = false;
		this.view = "dashboard"; // "dashboard" | "detail"

		this.dashboard = null;
		this.dashboard_error = false;
		// SOLICITUDES DE BODEGA (sent from Gestión de faltantes · LÍQUIDOS)
		this.requests = null;
		this.requests_error = false;
		this.req_view = "pendientes"; // "pendientes" | "completadas"
		this.history = null;
		this.history_error = false;

		this.list_tab = "todas";
		this.list_material = "";
		this.list_date = "";
		this.list_search = "";
		this.list_page = 1;
		this.list = null; // respuesta de get_production_orders
		this.list_error = false;
		this._search_debounce = null;
		this._list_request_seq = 0; // descarta respuestas fuera de orden

		this.detail = null;
		this.detail_name = null;
		this._detail_request_seq = 0;

		this.$app = $('<div class="fg-shell fg-produccion">').appendTo(this.page.body);
		this.render_shell();
		this.load_all();
	}

	// Solo GET: api/produccion.py acepta únicamente GET (lectura).
	call(method, args) {
		return new Promise((resolve, reject) => {
			frappe.call({
				method: this.method_prefix + method,
				type: "GET",
				args: args || {},
				callback: (r) => resolve(r.message),
				error: (r) => reject(r),
			});
		});
	}

	// -------------------------------------------------------------------
	// Shell
	// -------------------------------------------------------------------
	render_shell() {
		const fullname = frappe.session.user_fullname || frappe.session.user;
		this.$app.html(`
			<div class="fg-header">
				<div class="fg-header-brand">
					<span class="fg-header-logo">FABRIGRAY</span>
					<span class="fg-header-sep">|</span>
					<span class="fg-header-title">${__("PRODUCCIÓN")}</span>
				</div>
				<div class="fg-header-user">
					<div class="fg-header-user-info">
						<div class="fg-header-user-name">${esc(fullname)}</div>
						<div class="fg-header-user-role">${esc(role_label())}</div>
					</div>
					<div class="fg-header-avatar">${esc(get_initials(fullname))}</div>
					<button type="button" class="fg-refresh-btn" title="${__("Actualizar")}" aria-label="${__("Actualizar")}">${icon("refresh-cw")}</button>
				</div>
			</div>
			<div class="fg-body"></div>
		`);
		this.$body = this.$app.find(".fg-body");
		this.$app.find(".fg-refresh-btn").on("click", () => {
			if (this.busy) return;
			if (this.view === "detail" && this.detail_name) this.open_detail(this.detail_name);
			else this.load_all();
		});
	}

	set_busy(is_busy) {
		this.busy = !!is_busy;
		this.$app.find(".fg-refresh-btn").prop("disabled", this.busy);
		this.$app.toggleClass("fg-loading", this.busy);
	}

	// =====================================================================
	// Dashboard: KPIs + listado (un fetch de cada uno, en paralelo)
	// =====================================================================
	load_all() {
		this.view = "dashboard";
		this.set_busy(true);
		if (!this.dashboard) this.render_skeleton();
		return Promise.all([this.fetch_dashboard(), this.fetch_list(), this.fetch_requests()])
			.then(() => this.render_dashboard())
			.catch(() => this.render_dashboard())
			.finally(() => this.set_busy(false));
	}

	fetch_dashboard() {
		return this.call("get_production_dashboard")
			.then((dashboard) => {
				this.dashboard = dashboard;
				this.dashboard_error = false;
			})
			.catch(() => {
				this.dashboard_error = true;
			});
	}

	// REALIZAR FABRICACIÓN lives in api/produccion_fabricacion.py (POST);
	// api/produccion.py stays read only (GET).
	fab_call(method, args, type) {
		return new Promise((resolve, reject) => {
			frappe.call({
				method: "fabergray_erp.api.produccion_fabricacion." + method,
				type: type || "GET",
				args: args || {},
				freeze: type === "POST",
				callback: (r) => resolve(r.message),
				error: (r) => reject(r),
			});
		});
	}

	fetch_history() {
		return this.fab_call("get_historial_fabricacion")
			.then((res) => {
				this.history = res;
				this.history_error = false;
			})
			.catch(() => {
				this.history_error = true;
			});
	}

	refresh_requests() {
		const jobs = [this.fetch_requests()];
		if (this.req_view === "completadas") jobs.push(this.fetch_history());
		return Promise.all(jobs).then(() => {
			if (this.view !== "dashboard") return;
			this.$body.find(".fg-prod-requests-slot").html(this.render_requests_slot());
		});
	}

	render_requests_slot() {
		return this.req_view === "completadas"
			? render_history_html(this.requests, this.history, this.history_error)
			: render_requests_html(this.requests, this.requests_error);
	}

	open_fabrication(key) {
		const g = ((this.requests && this.requests.groups) || []).find((x) => x.key === key);
		if (!g) return;
		const request_id = `fab-${frappe.session.user}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
		let busy = false;
		const dialog = new frappe.ui.Dialog({
			title: __("Realizar fabricación"),
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "resumen",
					options: `<div class="fg-prod-fab-summary">
						<strong>${esc(g.item_name)}</strong><small>${esc(g.item_code)}</small>
						<div>${__("Pendiente por fabricar")}: <b>${qty_with_uom(g.qty, g.stock_uom)}</b> · ${
							cint(g.pedidos) === 1 ? __("1 pedido") : __("{0} pedidos", [cint(g.pedidos)])
						}</div>
						<div class="fg-prod-fab-note">${__("Se asigna primero a los pedidos más antiguos. No mueve inventario.")}</div>
					</div>`,
				},
				{ fieldtype: "Float", fieldname: "cantidad", label: __("Cantidad fabricada ({0})", [g.stock_uom || ""]), reqd: 1, default: g.qty },
				{ fieldtype: "Data", fieldname: "lote", label: __("Lote"), reqd: 1 },
				{ fieldtype: "Small Text", fieldname: "observaciones", label: __("Observaciones (opcional)") },
			],
			primary_action_label: __("Registrar fabricación"),
			primary_action: (v) => {
				if (busy) return;
				if (!(Number(v.cantidad) > 0)) return frappe.msgprint(__("La cantidad fabricada debe ser mayor que cero."));
				if (!String(v.lote || "").trim()) return frappe.msgprint(__("Escribe el lote de lo fabricado."));
				busy = true;
				dialog.get_primary_btn().prop("disabled", true);
				this.fab_call(
					"registrar_fabricacion",
					{ item_code: g.item_code, stock_uom: g.stock_uom || "", cantidad: v.cantidad, lote: v.lote, observaciones: v.observaciones || "", client_request_id: request_id },
					"POST"
				)
					.then((res) => {
						dialog.hide();
						this.show_fabrication_result(res);
						this.refresh_requests();
					})
					.catch(() => {
						busy = false;
						dialog.get_primary_btn().prop("disabled", false);
					});
			},
		});
		dialog.$wrapper.addClass("fg-prod-fab-dialog");
		dialog.show();
	}

	// ---------------------------------------------------------------
	// SOBRE TÉCNICO digital: approvals (Jefe de Producción), private
	// documents, print and ZIP download.
	// ---------------------------------------------------------------
	open_envelope(name) {
		this.fab_call("get_sobre_tecnico", { sobre: name }).then((env) => this.render_envelope(env));
	}

	render_envelope(env) {
		const url = (method, args) =>
			`/api/method/fabergray_erp.api.produccion_fabricacion.${method}?${new URLSearchParams(args).toString()}`;
		const approval = (key, a) => `
			<div class="fg-st-appr is-${esc((a.estado || "").toLowerCase())}">
				<div class="fg-st-appr-head"><strong>${esc(a.tipo)}</strong><span class="fg-st-badge">${esc(a.estado)}</span></div>
				<div class="fg-st-appr-meta">${a.por ? `${esc(a.por)} · ${esc(a.en)}` : __("Sin revisar")}${a.observaciones ? ` — ${esc(a.observaciones)}` : ""}</div>
				${
					!env.puede_aprobar
						? ""
						: a.estado === "Aprobado"
						? `<div class="fg-st-appr-actions"><span class="fg-st-lock">${icon("lock", "fg-icon-sm")} ${__("Aprobado definitivo")}</span>
							<button type="button" class="fg-btn fg-btn--ghost fg-st-decide" data-tipo="${key}" data-decision="Rechazado" data-rectify="1">${icon("pencil", "fg-icon-sm")} ${__("RECTIFICAR")}</button></div>`
						: `<div class="fg-st-appr-actions">
							<button type="button" class="fg-btn fg-btn--solid-primary fg-st-decide" data-tipo="${key}" data-decision="Aprobado">${icon("check", "fg-icon-sm")} ${a.estado === "Rechazado" ? __("APROBAR (REPROCESO)") : __("APROBAR")}</button>
							${a.estado === "Rechazado" ? "" : `<button type="button" class="fg-btn fg-btn--ghost fg-st-decide" data-tipo="${key}" data-decision="Rechazado">${icon("x", "fg-icon-sm")} ${__("RECHAZAR")}</button>`}
						</div>`
				}
			</div>`;
		const docs = (env.documentos || [])
			.map(
				(d) => `<tr><td>${esc(d.tipo)}</td><td><a href="${url("descargar_documento_sobre", { sobre: env.name, row: d.row })}" target="_blank" rel="noopener">${esc(d.nombre)}</a></td><td>${esc(d.subido_por)}</td><td>${esc(d.subido_en)}</td></tr>`
			)
			.join("");
		const dialog = new frappe.ui.Dialog({
			title: __("Sobre técnico · Lote {0}", [env.lote]),
			size: "large",
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "body",
					options: `
						<div class="fg-st">
							<div class="fg-st-head">
								<div><strong>${esc(env.item_name)}</strong><small>${esc(env.item_code)} · ${qty_with_uom(env.cantidad, env.stock_uom)} · ${esc(env.fabricado_en)} · ${esc(env.responsable_nombre || "")}</small></div>
								<span class="fg-st-badge is-${esc((env.estado || "").toLowerCase())}">${__("Sobre")}: ${esc(env.estado)}</span>
							</div>
							<div class="fg-st-apprs">${approval("mp", env.mp)}${approval("pt", env.pt)}</div>
							${
								(env.revisiones || []).length
									? `<details class="fg-st-hist"><summary>${__("Historial de revisiones ({0})", [(env.revisiones || []).length])}</summary>
										<table class="fg-st-docs"><thead><tr><th>${__("Aprobado")}</th><th>${__("Cambio")}</th><th>${__("Por")}</th><th>${__("Fecha")}</th><th>${__("Detalle")}</th></tr></thead><tbody>${env.revisiones
											.map(
												(r) => `<tr class="${r.rectificacion ? "is-rect" : ""}"><td>${esc(r.tipo)}</td><td>${esc(r.de)} → <b>${esc(r.a)}</b></td><td>${esc(r.por)}</td><td>${esc(r.en)}</td><td>${
													r.rectificacion ? `<b>${__("Rectificación")}:</b> ${esc(r.motivo)}` : esc(r.observaciones)
												}</td></tr>`
											)
											.join("")}</tbody></table></details>`
									: ""
							}
							<div class="fg-st-docs-head"><strong>${__("Documentación técnica")}</strong><small>${__("Archivos privados: solo se abren desde Producción.")}</small></div>
							<table class="fg-st-docs"><thead><tr><th>${__("Tipo")}</th><th>${__("Archivo")}</th><th>${__("Subido por")}</th><th>${__("Fecha")}</th></tr></thead>
								<tbody>${docs || `<tr><td colspan="4">${__("Sin documentos todavía.")}</td></tr>`}</tbody></table>
							<div class="fg-st-upload">
								<select class="form-control fg-st-tipo">${(env.tipos_documento || []).map((t) => `<option>${esc(t)}</option>`).join("")}</select>
								<input type="file" class="form-control fg-st-file" accept=".pdf,.jpg,.jpeg,.png,.webp,.xlsx,.xls,.docx,.doc,.csv,.txt">
								<button type="button" class="fg-btn fg-btn--ghost fg-st-upload-btn">${icon("upload", "fg-icon-sm")} ${__("ADJUNTAR")}</button>
							</div>
							<div class="fg-st-actions">
								<button type="button" class="fg-btn fg-btn--ghost fg-st-print">${icon("printer", "fg-icon-sm")} ${__("VER / IMPRIMIR")}</button>
								<a class="fg-btn fg-btn--solid-primary" href="${url("descargar_sobre_tecnico", { sobre: env.name })}">${icon("download", "fg-icon-sm")} ${__("DESCARGAR SOBRE TÉCNICO")}</a>
							</div>
						</div>`,
				},
			],
		});
		const $w = dialog.$wrapper;
		$w.addClass("fg-prod-st-dialog");
		$w.find(".fg-st-decide").on("click", (e) => {
			const tipo = $(e.currentTarget).data("tipo");
			const decision = $(e.currentTarget).data("decision");
			const rectify = !!$(e.currentTarget).data("rectify");
			const ask = new frappe.ui.Dialog({
				title: rectify ? __("Rectificar un aprobado definitivo") : decision === "Aprobado" ? __("Aprobar") : __("Rechazar"),
				fields: rectify
					? [
							{ fieldtype: "HTML", options: `<div class="fg-st-appr-meta">${__("La aprobación original y este cambio quedan en el historial de revisiones.")}</div>` },
							{ fieldtype: "Small Text", fieldname: "motivo", label: __("Motivo de la rectificación"), reqd: 1 },
					  ]
					: [{ fieldtype: "Small Text", fieldname: "obs", label: decision === "Aprobado" ? __("Observaciones (opcional)") : __("Motivo del rechazo"), reqd: decision !== "Aprobado" }],
				primary_action_label: rectify ? __("RECTIFICAR") : decision === "Aprobado" ? __("APROBAR") : __("RECHAZAR"),
				primary_action: (v) => {
					ask.get_primary_btn().prop("disabled", true);
					this.fab_call("aprobar_sobre_tecnico", { sobre: env.name, tipo, decision, observaciones: v.obs || "", motivo: v.motivo || "" }, "POST")
						.then((fresh) => {
							ask.hide();
							dialog.hide();
							this.render_envelope(fresh);
							this.refresh_requests();
						})
						.catch(() => ask.get_primary_btn().prop("disabled", false));
				},
			});
			ask.show();
		});
		$w.find(".fg-st-upload-btn").on("click", () => {
			const file = $w.find(".fg-st-file").get(0).files[0];
			if (!file) return frappe.msgprint(__("Selecciona un archivo."));
			if (file.size > 10 * 1024 * 1024) return frappe.msgprint(__("El archivo supera 10 MB."));
			const reader = new FileReader();
			reader.onload = () => {
				this.fab_call("subir_documento_sobre", { sobre: env.name, tipo: $w.find(".fg-st-tipo").val(), filename: file.name, content: reader.result }, "POST").then((fresh) => {
					dialog.hide();
					this.render_envelope(fresh);
					this.refresh_requests();
				});
			};
			reader.readAsDataURL(file);
		});
		$w.find(".fg-st-print").on("click", () => {
			const win = window.open("", "_blank");
			this.fab_call("ver_sobre_tecnico", { sobre: env.name }).then((r) => {
				if (!win) return frappe.msgprint(__("El navegador bloqueó la ventana. Permite ventanas emergentes."));
				win.document.open();
				win.document.write(r.html);
				win.document.close();
			});
		});
		dialog.show();
	}

	show_fabrication_result(res) {
		const lines = (res.lineas || [])
			.map((l) => `<tr><td>#${esc(l.commercial_name)}</td><td>${esc(l.customer_name)}</td><td>${qty_with_uom(l.cantidad, res.stock_uom)}</td></tr>`)
			.join("");
		const extra = Number(res.cantidad_sin_asignar) > 0
			? `<div class="fg-prod-fab-note">${__("{0} sin solicitud pendiente (excedente registrado).", [qty_with_uom(res.cantidad_sin_asignar, res.stock_uom)])}</div>`
			: "";
		frappe.msgprint({
			title: __("Fabricación registrada {0}", [res.name]),
			indicator: "green",
			message: `<div class="fg-prod-fab-summary"><strong>${esc(res.item_name)}</strong>
				<div>${qty_with_uom(res.cantidad, res.stock_uom)} · ${__("Lote")} <b>${esc(res.lote)}</b> · ${esc(res.responsable_nombre)} · ${esc(res.registrado_en_label)}</div></div>
				<table class="fg-prod-fab-table"><thead><tr><th>${__("Pedido")}</th><th>${__("Cliente")}</th><th>${__("Cantidad")}</th></tr></thead><tbody>${lines}</tbody></table>${extra}`,
		});
	}

	fetch_requests() {
		return this.call("get_warehouse_requests")
			.then((res) => {
				this.requests = res;
				this.requests_error = false;
			})
			.catch(() => {
				this.requests_error = true;
			});
	}

	fetch_list() {
		const seq = ++this._list_request_seq;
		return this.call("get_production_orders", {
			tab: this.list_tab,
			material: this.list_material,
			date_range: this.list_date,
			search: this.list_search,
			page: this.list_page,
			page_length: PAGE_LENGTH,
		})
			.then((res) => {
				if (seq !== this._list_request_seq) return false; // respuesta obsoleta
				this.list = res;
				this.list_error = false;
				return true;
			})
			.catch(() => {
				if (seq !== this._list_request_seq) return false;
				this.list_error = true;
				return true;
			});
	}

	render_skeleton() {
		this.$body.html(`
			<div class="fg-skeleton-kpis fg-prod-skeleton-kpis">
				<div class="fg-skeleton"></div><div class="fg-skeleton"></div><div class="fg-skeleton"></div><div class="fg-skeleton"></div>
			</div>
			<div class="fg-skeleton-cards">
				<div class="fg-skeleton"></div><div class="fg-skeleton"></div><div class="fg-skeleton"></div>
			</div>
		`);
	}

	render_dashboard() {
		if (this.view !== "dashboard") return;
		this.$body.html(`
			<div class="fg-prod-intro">
				<h1 class="fg-prod-title">${__("PRODUCCIÓN")}</h1>
				<p class="fg-prod-subtitle">${__("Órdenes y necesidades de fabricación")}</p>
			</div>
			<section class="fg-prod-requests">
				<div class="fg-prod-req-views" role="tablist">
					<button type="button" class="fg-prod-req-view ${this.req_view === "pendientes" ? "is-active" : ""}" data-view="pendientes">${__("Pendientes")}</button>
					<button type="button" class="fg-prod-req-view ${this.req_view === "completadas" ? "is-active" : ""}" data-view="completadas">${__("Completadas")}</button>
				</div>
				<div class="fg-prod-requests-slot">${this.render_requests_slot()}</div>
			</section>
			<div class="fg-prod-kpis-slot">${render_kpis_html(this.dashboard, this.dashboard_error, this.list_tab)}</div>
			${render_search_bar_html(this.list_search)}
			<div class="fg-prod-tabs" role="tablist">${render_tabs_html(this.list_tab)}</div>
			<div class="fg-prod-filters">${render_filters_html(this.list_material, this.list_date)}</div>
			<div class="fg-prod-cards">${this.render_cards_html()}</div>
			<div class="fg-prod-pagination">${render_pagination_html(this.list, this.list_error)}</div>
		`);
		this.bind_dashboard_events();
	}

	render_cards_html() {
		if (this.list_error) {
			return `
				<div class="fg-prod-error">
					<div>${__("No se pudieron cargar las órdenes de producción.")}</div>
					<button type="button" class="fg-btn fg-btn--solid-primary fg-prod-retry-list">${icon("refresh-cw", "fg-icon-sm")} ${__(
						"REINTENTAR"
					)}</button>
				</div>
			`;
		}
		if (!this.list) return `<div class="fg-skeleton-cards"><div class="fg-skeleton"></div><div class="fg-skeleton"></div></div>`;
		const items = this.list.items || [];
		if (!items.length) {
			if (this.list.search) {
				return `
					<div class="fg-search-empty">
						<strong>${__("No se encontraron resultados")}</strong>
						<div>${__("Prueba buscando por orden, producto, pedido o cliente.")}</div>
					</div>
				`;
			}
			return `<div class="fg-empty fg-prod-empty">${empty_message(this.list_tab)}</div>`;
		}
		return items.map((item) => render_order_card(item)).join("");
	}

	// Solo reemplaza tarjetas + paginación -- nunca el input, para no
	// perder foco mientras el usuario escribe. Los KPIs no dependen de los
	// filtros.
	refresh_list() {
		this.$body.find(".fg-prod-cards").html(`<div class="fg-skeleton-cards"><div class="fg-skeleton"></div><div class="fg-skeleton"></div></div>`);
		this.$body.find(".fg-prod-pagination").html("");
		return this.fetch_list().then((is_current) => {
			if (!is_current || this.view !== "dashboard") return;
			this.$body.find(".fg-prod-cards").html(this.render_cards_html());
			this.$body.find(".fg-prod-pagination").html(render_pagination_html(this.list, this.list_error));
		});
	}

	set_tab(tab) {
		if (!tab || tab === this.list_tab || !TABS.some((t) => t.key === tab)) return;
		this.list_tab = tab;
		this.list_page = 1;
		this.$body.find(".fg-prod-tab").each((_i, el) => {
			const active = $(el).attr("data-tab") === tab;
			$(el).toggleClass("is-active", active).attr("aria-selected", active ? "true" : "false");
		});
		this.$body.find(".fg-prod-kpi").each((_i, el) => {
			$(el).toggleClass("is-active", $(el).attr("data-tab") === tab);
		});
		this.refresh_list();
	}

	bind_dashboard_events() {
		const $b = this.$body;

		$b.find(".fg-search-input").on("input", (e) => {
			const val = $(e.currentTarget).val() || "";
			$b.find(".fg-search-clear").toggleClass("is-visible", !!val.trim());
			clearTimeout(this._search_debounce);
			this._search_debounce = setTimeout(() => {
				if (val.trim() === this.list_search.trim()) return;
				this.list_search = val;
				this.list_page = 1;
				this.refresh_list();
			}, SEARCH_DEBOUNCE_MS);
		});
		$b.find(".fg-search-clear").on("click", () => {
			clearTimeout(this._search_debounce);
			$b.find(".fg-search-input").val("").trigger("focus");
			$b.find(".fg-search-clear").removeClass("is-visible");
			if (!this.list_search) return;
			this.list_search = "";
			this.list_page = 1;
			this.refresh_list();
		});

		$b.find(".fg-prod-requests").on("click", ".fg-prod-req-fab", (e) => {
			e.preventDefault(); // inside <summary>: never toggles the row
			e.stopPropagation();
			this.open_fabrication($(e.currentTarget).attr("data-key"));
		});
		$b.find(".fg-prod-requests").on("click", ".fg-prod-sobre", (e) => {
			e.preventDefault();
			e.stopPropagation();
			this.open_envelope($(e.currentTarget).attr("data-sobre"));
		});
		$b.find(".fg-prod-requests").on("click", ".fg-prod-req-view", (e) => {
			const view = $(e.currentTarget).attr("data-view");
			if (view === this.req_view) return;
			this.req_view = view;
			$b.find(".fg-prod-req-view").each((_, el) => $(el).toggleClass("is-active", $(el).attr("data-view") === view));
			this.refresh_requests();
		});
		$b.find(".fg-prod-tabs").on("click", ".fg-prod-tab", (e) => this.set_tab($(e.currentTarget).attr("data-tab")));
		$b.find(".fg-prod-kpis-slot").on("click", ".fg-prod-kpi", (e) => this.set_tab($(e.currentTarget).attr("data-tab")));
		$b.find(".fg-prod-kpis-slot").on("click", ".fg-prod-retry-kpis", () => this.reload_kpis());

		$b.find(".fg-prod-material-filter").on("change", (e) => {
			this.list_material = $(e.currentTarget).val() || "";
			this.list_page = 1;
			this.refresh_list();
		});
		$b.find(".fg-prod-date-filter").on("change", (e) => {
			this.list_date = $(e.currentTarget).val() || "";
			this.list_page = 1;
			this.refresh_list();
		});

		$b.find(".fg-prod-cards").on("click", ".fg-prod-card-detail", (e) => this.open_detail($(e.currentTarget).attr("data-name")));
		$b.find(".fg-prod-cards").on("click", ".fg-prod-retry-list", () => this.refresh_list());

		$b.find(".fg-prod-pagination").on("click", ".fg-prod-pagination-prev", () => {
			if (this.list_page <= 1) return;
			this.list_page -= 1;
			this.refresh_list();
		});
		$b.find(".fg-prod-pagination").on("click", ".fg-prod-pagination-next", () => {
			if (!this.list || !this.list.has_more) return;
			this.list_page += 1;
			this.refresh_list();
		});
	}

	reload_kpis() {
		return this.fetch_dashboard().then(() => {
			if (this.view === "dashboard") {
				this.$body.find(".fg-prod-kpis-slot").html(render_kpis_html(this.dashboard, this.dashboard_error, this.list_tab));
			}
		});
	}

	// =====================================================================
	// Detalle (vista dentro de la misma Page, patrón Cartera/Recorridos)
	// =====================================================================
	open_detail(name) {
		if (!name) return;
		const seq = ++this._detail_request_seq;
		this.view = "detail";
		this.detail_name = name;
		this.detail = null;
		this.render_detail_skeleton();
		this.call("get_production_order_detail", { work_order: name })
			.then((detail) => {
				if (seq !== this._detail_request_seq || this.view !== "detail") return;
				this.detail = detail;
				this.render_detail();
			})
			.catch(() => {
				if (seq !== this._detail_request_seq || this.view !== "detail") return;
				this.render_detail_error();
			});
		window.scrollTo(0, 0);
	}

	back_to_dashboard() {
		this._detail_request_seq++;
		this.view = "dashboard";
		this.detail = null;
		this.detail_name = null;
		if (!(this.dashboard || this.list)) return this.load_all();
		this.render_dashboard();
	}

	render_detail_skeleton() {
		this.$body.html(`
			${render_detail_header_html()}
			<div class="fg-skeleton fg-prod-detail-skeleton"></div>
			<div class="fg-skeleton fg-prod-detail-skeleton"></div>
		`);
		this.$body.find(".fg-prod-back").on("click", () => this.back_to_dashboard());
	}

	render_detail_error() {
		this.$body.html(`
			${render_detail_header_html()}
			<div class="fg-prod-error">
				<div>${__("No se pudo cargar el detalle de esta orden.")}</div>
				<button type="button" class="fg-btn fg-btn--solid-primary fg-prod-retry-detail">${icon("refresh-cw", "fg-icon-sm")} ${__(
					"REINTENTAR"
				)}</button>
			</div>
		`);
		this.$body.find(".fg-prod-back").on("click", () => this.back_to_dashboard());
		this.$body.find(".fg-prod-retry-detail").on("click", () => this.open_detail(this.detail_name));
	}

	render_detail() {
		this.$body.html(`${render_detail_header_html()}${render_detail_html(this.detail)}`);
		this.$body.find(".fg-prod-back").on("click", () => this.back_to_dashboard());
	}
};

// =========================================================================
// Pure helpers (sin estado; ejecutados por test_produccion_ui_contract.py)
// =========================================================================

const PAGE_LENGTH = 20;
const SEARCH_DEBOUNCE_MS = 350;

// Mirror of api/produccion.py TABS (the server validates again).
const TABS = [
	{ key: "todas", label: __("TODAS") },
	{ key: "pendientes", label: __("PENDIENTES") },
	{ key: "en_produccion", label: __("EN PRODUCCIÓN") },
	{ key: "falta_material", label: __("FALTA MATERIAL") },
	{ key: "completadas", label: __("COMPLETADAS") },
];

const MATERIAL_FILTERS = [
	{ value: "", label: __("Todos los materiales") },
	{ value: "ok", label: __("Materiales disponibles") },
	{ value: "parcial", label: __("Materiales parciales") },
	{ value: "falta", label: __("Falta material") },
	{ value: "config", label: __("Configuración incompleta") },
];

const DATE_FILTERS = [
	{ value: "", label: __("Todas las fechas") },
	{ value: "today", label: __("Órdenes de hoy") },
	{ value: "7d", label: __("Últimos 7 días") },
	{ value: "30d", label: __("Últimos 30 días") },
];

const EMPTY_MESSAGES = {
	todas: __("NO HAY ÓRDENES DE PRODUCCIÓN PENDIENTES"),
	pendientes: __("NO HAY ÓRDENES PENDIENTES"),
	en_produccion: __("NO HAY ÓRDENES EN PRODUCCIÓN"),
	falta_material: __("NINGUNA ORDEN TIENE FALTA DE MATERIAL"),
	completadas: __("NO HAY ÓRDENES COMPLETADAS"),
};

// KPI -> pestaña que abre (COMPLETADAS HOY abre COMPLETADAS).
const KPIS = [
	{ key: "pendientes", label: __("PENDIENTES"), i: "clock", mod: "pendiente", tab: "pendientes" },
	{ key: "en_produccion", label: __("EN PRODUCCIÓN"), i: "factory", mod: "en-produccion", tab: "en_produccion" },
	{ key: "falta_material", label: __("FALTA MATERIAL"), i: "triangle-alert", mod: "falta", tab: "falta_material" },
	{ key: "completadas_hoy", label: __("COMPLETADAS HOY"), i: "circle-check-big", mod: "completada", tab: "completadas" },
];

// Estado operativo (calculado por el servidor) -> etiqueta + color.
const STATE_META = {
	pendiente: { label: __("PENDIENTE"), mod: "pendiente" },
	en_produccion: { label: __("EN PRODUCCIÓN"), mod: "en-produccion" },
	completada: { label: __("COMPLETADA"), mod: "completada" },
	detenida: { label: __("DETENIDA"), mod: "neutral" },
	cerrada: { label: __("CERRADA"), mod: "neutral" },
};

// Semáforo: nunca solo color -- siempre texto + ícono.
const MATERIAL_META = {
	ok: { label: __("MATERIALES DISPONIBLES"), mod: "ok", i: "circle-check-big" },
	parcial: { label: __("MATERIALES PARCIALES"), mod: "parcial", i: "circle-alert" },
	falta: { label: __("FALTA MATERIAL"), mod: "falta", i: "triangle-alert" },
	config: { label: __("CONFIGURACIÓN INCOMPLETA"), mod: "falta", i: "settings" },
};

const WAREHOUSE_PROBLEMS = {
	sin_bodega: __("BODEGA NO CONFIGURADA"),
	no_existe: __("BODEGA INEXISTENTE"),
	otra_empresa: __("BODEGA DE OTRA EMPRESA"),
	invalida: __("BODEGA NO VÁLIDA (GRUPO O DESHABILITADA)"),
};

const MONTHS_SHORT = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"];

const REPORT_STATUS_MOD = { Abierto: "falta", "En Proceso": "en-produccion", Resuelto: "completada" };

// ---------------------------------------------------------------------------
// SOLICITUDES DE BODEGA -- one row per product + unit (never one card per
// order); "Ver pedidos" expands the orders/clients/Work Orders behind it.
// Read only: a request without BOM stays "Pendiente de planificación" (no
// Work Order, no stock movement); Jefe de Bodega can return it to purchase.
// ---------------------------------------------------------------------------
function render_requests_html(data, has_error) {
	const head = `<div class="fg-section-head"><div class="fg-section-title">${icon("clipboard-list", "fg-icon-sm")} ${__("SOLICITUDES DE BODEGA")}</div>${
		data ? `<span class="fg-prod-req-count">${__("{0} productos · {1} solicitudes", [cint(data.total_productos), cint(data.total_solicitudes)])}</span>` : ""
	}</div>`;
	if (has_error) return `${head}<div class="fg-empty">${__("No se pudieron cargar las solicitudes de Bodega.")}</div>`;
	if (!data) return "";
	const groups = data.groups || [];
	if (!groups.length) {
		return `${head}<div class="fg-empty">${__("No hay solicitudes de Bodega pendientes.")}</div>`;
	}
	const rows = groups
		.map((g) => {
			const pending = cint(g.sin_orden) > 0;
			const detail = (g.rows || [])
				.map(
					(r) => `<tr>
						<td class="fg-prod-req-order">#${esc(r.commercial_name || r.reporte)}</td>
						<td class="fg-prod-req-client">${esc(r.customer_name || "—")}</td>
						<td class="fg-prod-req-num">${qty_with_uom(r.qty, g.stock_uom)}</td>
						<td class="fg-prod-req-date">${esc(r.reported_on_label || "")}</td>
						<td>${r.work_order ? esc(r.work_order) : `<span class="fg-prod-req-pending">${__("Sin orden de trabajo")}</span>`}</td>
						<td class="fg-prod-req-admin">${esc(r.administrativo || "—")}</td>
						<td class="fg-prod-req-fis">${esc(r.fisico || "")}</td>
					</tr>`
				)
				.join("");
			return `
				<details class="fg-prod-req ${pending ? "is-pending" : "is-planned"}">
					<summary>
						<span class="fg-prod-req-name"><strong>${esc(g.item_name)}</strong><small>${esc(g.item_code)}</small></span>
						<span class="fg-prod-req-qty">${qty_with_uom(g.qty, g.stock_uom)}${
							Number(g.fabricado) > 0 ? `<small>${__("Ya fabricado: {0}", [qty_with_uom(g.fabricado, g.stock_uom)])}</small>` : ""
						}</span>
						<span class="fg-prod-req-meta">${cint(g.pedidos) === 1 ? __("1 pedido") : __("{0} pedidos", [cint(g.pedidos)])} · ${
							cint(g.clientes) === 1 ? __("1 cliente") : __("{0} clientes", [cint(g.clientes)])
						}</span>
						<span class="fg-prod-req-state">${esc(g.estado)}${
							(g.work_orders || []).length ? `<small>${(g.work_orders || []).map(esc).join(", ")}</small>` : ""
						}</span>
						<span class="fg-prod-req-actions">
							<button type="button" class="fg-btn fg-btn--solid-primary fg-prod-req-fab" data-key="${esc(g.key)}">${icon("factory", "fg-icon-sm")} ${__("REALIZAR FABRICACIÓN")}</button>
							<span class="fg-prod-req-toggle">${__("Ver pedidos")} ${icon("chevron-down", "fg-icon-sm")}</span>
						</span>
					</summary>
					<div class="fg-prod-req-detail">
						<table><thead><tr><th>${__("Pedido")}</th><th>${__("Cliente")}</th><th>${__("Cantidad")}</th><th>${__("Reportado")}</th><th>${__("Orden de trabajo")}</th><th>${__("Administrativo")}</th><th>${__("Físico")}</th></tr></thead>
						<tbody>${detail}</tbody></table>
					</div>
				</details>`;
		})
		.join("");
	return `${head}<div class="fg-prod-req-list">${rows}</div>`;
}

// COMPLETADAS: fabrication history grouped by day and product (total of the
// day + every record with lot, who, when and the orders it served).
function render_history_html(requests, history, has_error) {
	const head = `<div class="fg-section-head"><div class="fg-section-title">${icon("circle-check-big", "fg-icon-sm")} ${__("FABRICACIONES COMPLETADAS")}</div></div>`;
	if (has_error) return `${head}<div class="fg-empty">${__("No se pudo cargar el historial.")}</div>`;
	if (!history) return `${head}<div class="fg-empty">${__("Cargando…")}</div>`;
	const days = history.dias || [];
	if (!days.length) return `${head}<div class="fg-empty">${__("Todavía no hay fabricaciones registradas.")}</div>`;
	return `${head}${days
		.map(
			(d) => `<div class="fg-prod-hist-day">
				<div class="fg-prod-hist-date">${esc(d.dia_label)}</div>
				${(d.productos || [])
					.map(
						(p) => `<details class="fg-prod-req is-planned">
							<summary>
								<span class="fg-prod-req-name"><strong>${esc(p.item_name)}</strong><small>${esc(p.item_code)}</small></span>
								<span class="fg-prod-req-qty">${qty_with_uom(p.total, p.stock_uom)}<small>${__("fabricado en el día")}</small></span>
								<span class="fg-prod-req-meta">${(p.registros || []).length === 1 ? __("1 registro") : __("{0} registros", [(p.registros || []).length])}</span>
								<span class="fg-prod-req-state">${__("Sobres técnicos")}: ${(p.registros || [])
									.map((r) =>
										r.sobre
											? `<button type="button" class="fg-prod-sobre-chip fg-prod-sobre is-${esc((r.sobre.estado || "").toLowerCase())}" data-sobre="${esc(r.sobre.name)}" title="${__("Abrir sobre técnico")}">${esc(r.lote)} · ${esc(r.sobre.estado)}</button>`
											: esc(r.lote)
									)
									.join(" ")}</span>
								<span class="fg-prod-req-toggle">${__("Ver detalle")} ${icon("chevron-down", "fg-icon-sm")}</span>
							</summary>
							<div class="fg-prod-req-detail"><table>
								<thead><tr><th>${__("Registro")}</th><th>${__("Hora")}</th><th>${__("Cantidad")}</th><th>${__("Lote")}</th><th>${__("Responsable")}</th><th>${__("Pedidos")}</th><th>${__("Sobre técnico")}</th></tr></thead>
								<tbody>${(p.registros || [])
									.map(
										(r) => `<tr>
											<td class="fg-prod-req-order">${esc(r.name)}</td>
											<td class="fg-prod-req-date">${esc(r.registrado_en_label)}</td>
											<td class="fg-prod-req-num">${qty_with_uom(r.cantidad, p.stock_uom)}</td>
											<td>${esc(r.lote)}</td>
											<td class="fg-prod-req-client">${esc(r.responsable_nombre)}</td>
											<td>${(r.lineas || []).map((l) => `#${esc(l.commercial_name)} (${qty_with_uom(l.cantidad, p.stock_uom)})`).join(", ")}${
												Number(r.cantidad_sin_asignar) > 0 ? ` · ${__("excedente")} ${qty_with_uom(r.cantidad_sin_asignar, p.stock_uom)}` : ""
											}</td>
											<td>${
												r.sobre
													? `<button type="button" class="fg-btn fg-btn--ghost fg-prod-sobre" data-sobre="${esc(r.sobre.name)}">${icon("folder-open", "fg-icon-sm")} ${__("SOBRE TÉCNICO")}</button>
														<div class="fg-prod-states">
															<span class="fg-prod-state is-ok">${__("Fabricado")} ✓</span>
															<span class="fg-prod-state is-${esc((r.sobre.estado || "").toLowerCase())}">${__("Aprobado")}: ${esc(r.sobre.estado)}</span>
															<span class="fg-prod-state is-no">${__("Registrado en inventario: No")}</span>
														</div>
														<div class="fg-prod-sobre-st">MP ${esc(r.sobre.mp_estado)} · PT ${esc(r.sobre.pt_estado)} · ${cint(r.sobre.documentos)} ${__("docs")}</div>`
													: "—"
											}</td>
										</tr>`
									)
									.join("")}</tbody>
							</table></div>
						</details>`
					)
					.join("")}
			</div>`
		)
		.join("")}`;
}

function esc(value) {
	if (value === null || value === undefined) return "";
	return frappe.utils.escape_html(String(value));
}

function icon(name, extra_class) {
	return `<svg class="fg-icon ${extra_class || ""}" aria-hidden="true"><use href="#icon-${name}"></use></svg>`;
}

function get_initials(name) {
	const parts = (name || "").trim().split(/\s+/).filter(Boolean);
	if (!parts.length) return "?";
	const first = parts[0][0] || "";
	const second = parts.length > 1 ? parts[1][0] : "";
	return (first + second).toUpperCase();
}

function cint(v) {
	const n = parseInt(v, 10);
	return isNaN(n) ? 0 : n;
}

function role_label() {
	const has = (r) => !!(frappe.user && frappe.user.has_role && frappe.user.has_role(r));
	if (has("Jefe de Producción")) return __("Jefe de Producción");
	if (has("Producción")) return __("Producción");
	return __("Administración");
}

function empty_message(tab) {
	return EMPTY_MESSAGES[tab] || EMPTY_MESSAGES.todas;
}

function state_meta(state) {
	return STATE_META[state] || STATE_META.pendiente;
}

function material_meta(level) {
	return MATERIAL_META[level] || null;
}

// 1234.5 -> "1.234,5"; hasta 3 decimales, sin ceros sobrantes. Nunca
// redondea a entero una cantidad fraccionaria (kg, litros).
function format_qty(value) {
	if (value === null || value === undefined || value === "") return "—";
	const n = Number(value);
	if (!isFinite(n)) return "—";
	const rounded = Math.round(Math.abs(n) * 1000);
	const int_part = Math.floor(rounded / 1000);
	const frac = rounded % 1000;
	const int_str = String(int_part).replace(/\B(?=(\d{3})+(?!\d))/g, ".");
	const frac_str = frac ? "," + String(frac).padStart(3, "0").replace(/0+$/, "") : "";
	return `${n < 0 && rounded ? "-" : ""}${int_str}${frac_str}`;
}

function qty_with_uom(value, uom) {
	const q = format_qty(value);
	return uom && q !== "—" ? `${q} ${esc(uom)}` : q;
}

// "2026-09-25 10:35:12" -> "25 sep · 10:35 AM" (sin Date(): la hora ya es
// la del sitio, no se reinterpreta en la zona del navegador).
function format_datetime_short(value) {
	const m = /^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}))?/.exec(value || "");
	if (!m) return "—";
	const day = `${cint(m[3])} ${MONTHS_SHORT[cint(m[2]) - 1] || ""}`;
	if (m[4] === undefined) return day;
	const h24 = cint(m[4]);
	const h12 = h24 % 12 === 0 ? 12 : h24 % 12;
	return `${day} · ${h12}:${m[5]} ${h24 < 12 ? "AM" : "PM"}`;
}

function render_badge(text, mod) {
	return `<span class="fg-badge fg-prod-badge fg-prod-badge--${mod}">${text}</span>`;
}

function render_material_pill(level) {
	const meta = material_meta(level);
	if (!meta) return "";
	return `<span class="fg-prod-material fg-prod-material--${meta.mod}">${icon(meta.i, "fg-icon-sm")}<span>${meta.label}</span></span>`;
}

function progress_pct(produced, qty) {
	const q = Number(qty) || 0;
	if (q <= 0) return 0;
	return Math.max(0, Math.min(100, Math.round(((Number(produced) || 0) / q) * 100)));
}

function render_progress_html(produced, qty, uom) {
	const pct = progress_pct(produced, qty);
	return `
		<div class="fg-prod-progress">
			<div class="fg-prod-progress-row">
				<span class="fg-prod-metric-label">${__("PRODUCIDO")}</span>
				<span class="fg-prod-progress-value">${format_qty(produced)} / ${qty_with_uom(qty, uom)}</span>
			</div>
			<div class="fg-prod-progress-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}">
				<div class="fg-prod-progress-fill" style="width: ${pct}%"></div>
			</div>
		</div>
	`;
}

function metric(label, value_html, mod) {
	return `
		<div class="fg-prod-metric${mod ? ` fg-prod-metric--${mod}` : ""}">
			<div class="fg-prod-metric-label">${label}</div>
			<div class="fg-prod-metric-value">${value_html}</div>
		</div>
	`;
}

// Las tres magnitudes nunca se mezclan: PLANEADO (Work Order.qty),
// PRODUCIDO (produced_qty, en la barra) y ASIGNADO A PEDIDOS
// (SUM(production_qty_allocated)); DISPONIBLE DEL LOTE = planeado - asignado.
function render_quantities_html(o) {
	return `
		<div class="fg-prod-metrics">
			${metric(__("PLANEADO"), qty_with_uom(o.qty, o.stock_uom))}
			${metric(__("ASIGNADO A PEDIDOS"), format_qty(o.allocated_qty))}
			${metric(__("DISPONIBLE DEL LOTE"), format_qty(o.available_lot_qty))}
		</div>
		${render_progress_html(o.produced_qty, o.qty, o.stock_uom)}
	`;
}

function render_order_card(o) {
	const meta = state_meta(o.state);
	const more = cint(o.orders_count) > 1 ? `<span class="fg-prod-more">${__("+{0} pedidos", [cint(o.orders_count) - 1])}</span>` : "";
	const origin = o.oldest_sales_order
		? `
			<div class="fg-prod-card-origin">
				<div><span class="fg-prod-origin-label">${__("Pedido más antiguo")}:</span> <strong>${esc(o.oldest_sales_order)}</strong> ${more}</div>
				<div><span class="fg-prod-origin-label">${__("Cliente")}:</span> ${esc(o.oldest_customer_name || o.oldest_customer)}</div>
				<div><span class="fg-prod-origin-label">${__("Reportado")}:</span> ${format_datetime_short(o.oldest_reported_on)}</div>
			</div>`
		: o.oldest_reported_on
		? `<div class="fg-prod-card-origin"><div><span class="fg-prod-origin-label">${__("Reportado")}:</span> ${format_datetime_short(
				o.oldest_reported_on
		  )}</div></div>`
		: "";
	return `
		<article class="fg-prod-card fg-prod-card--${meta.mod}">
			<div class="fg-prod-card-top">
				<div class="fg-prod-card-product">
					<div class="fg-prod-card-name">${esc(o.item_name || o.production_item)}</div>
					<div class="fg-prod-card-code">${esc(o.production_item)}</div>
				</div>
				${render_badge(meta.label, meta.mod)}
			</div>
			<div class="fg-prod-card-wo">${__("WO")}: <strong>${esc(o.name)}</strong></div>
			${render_quantities_html(o)}
			${render_material_pill(o.material_level)}
			${origin}
			<button type="button" class="fg-btn fg-btn--solid-primary fg-prod-card-detail" data-name="${esc(o.name)}">
				${icon("eye", "fg-icon-sm")} ${__("VER DETALLE")}
			</button>
		</article>
	`;
}

function render_kpis_html(dashboard, has_error, active_tab) {
	if (has_error || !dashboard) {
		return `
			<div class="fg-prod-error fg-prod-kpis-error">
				<div>${__("No se pudieron cargar los indicadores de producción.")}</div>
				<button type="button" class="fg-btn fg-btn--ghost fg-prod-retry-kpis">${icon("refresh-cw", "fg-icon-sm")} ${__("REINTENTAR")}</button>
			</div>
		`;
	}
	const k = dashboard.kpis || {};
	const html = KPIS.map(
		(c) => `
			<button type="button" class="fg-kpi fg-prod-kpi fg-prod-kpi--${c.mod}${active_tab === c.tab ? " is-active" : ""}" data-kpi="${c.key}" data-tab="${c.tab}">
				<div class="fg-prod-kpi-top">
					<div class="fg-kpi-icon">${icon(c.i)}</div>
					<div class="fg-kpi-label">${c.label}</div>
				</div>
				<div class="fg-kpi-number">${cint(k[c.key])}</div>
			</button>
		`
	).join("");
	return `<div class="fg-kpis fg-prod-kpis">${html}</div>`;
}

function render_tabs_html(active) {
	return TABS.map(
		(t) => `
			<button type="button" role="tab" class="fg-prod-tab${active === t.key ? " is-active" : ""}" aria-selected="${
			active === t.key ? "true" : "false"
		}" data-tab="${t.key}">${t.label}</button>
		`
	).join("");
}

function render_select_html(css_class, label, options, value) {
	return `
		<label class="fg-prod-select">
			<span class="fg-visually-hidden">${label}</span>
			<select class="${css_class}" aria-label="${label}">
				${options
					.map((o) => `<option value="${esc(o.value)}"${o.value === value ? " selected" : ""}>${o.label}</option>`)
					.join("")}
			</select>
		</label>
	`;
}

function render_filters_html(material, date_range) {
	return (
		render_select_html("fg-prod-material-filter", __("Materiales"), MATERIAL_FILTERS, material || "") +
		render_select_html("fg-prod-date-filter", __("Fecha de la orden"), DATE_FILTERS, date_range || "")
	);
}

function render_search_bar_html(value) {
	const has_value = !!(value && value.trim());
	return `
		<div class="fg-search-bar fg-prod-search">
			${icon("search", "fg-search-icon")}
			<input type="search" class="fg-search-input" aria-label="${__("Buscar")}" placeholder="${__(
				"BUSCAR ORDEN, PRODUCTO, PEDIDO O CLIENTE..."
			)}" value="${esc(value || "")}">
			<button type="button" class="fg-search-clear ${has_value ? "is-visible" : ""}" title="${__("Limpiar")}" aria-label="${__("Limpiar")}">${icon(
				"x",
				"fg-icon-sm"
			)}</button>
		</div>
	`;
}

function render_pagination_html(list, has_error) {
	if (!list || has_error || !cint(list.total)) return "";
	const total = cint(list.total);
	const page = cint(list.page) || 1;
	const page_size = cint(list.page_size) || PAGE_LENGTH;
	const start = (page - 1) * page_size + 1;
	const end = Math.min(page * page_size, total);
	return `
		<div class="fg-prod-pagination-info">${__("Mostrando {0} a {1} de {2}", [start, end, total])}</div>
		<div class="fg-prod-pagination-controls">
			<button type="button" class="fg-prod-pagination-btn fg-prod-pagination-prev" title="${__("Anterior")}" aria-label="${__("Anterior")}" ${
		page <= 1 ? "disabled" : ""
	}>${icon("chevron-left")}</button>
			<span class="fg-prod-pagination-page">${page}</span>
			<button type="button" class="fg-prod-pagination-btn fg-prod-pagination-next" title="${__("Siguiente")}" aria-label="${__("Siguiente")}" ${
		list.has_more ? "" : "disabled"
	}>${icon("chevron-right")}</button>
		</div>
	`;
}

function render_detail_header_html() {
	return `
		<div class="fg-np-header fg-prod-detail-header">
			<button type="button" class="fg-np-back fg-prod-back">${icon("arrow-left")} ${__("Volver")}</button>
			<div class="fg-np-title">${__("DETALLE DE PRODUCCIÓN")}</div>
		</div>
	`;
}

function detail_field(label, value_html) {
	return `
		<div class="fg-prod-detail-field">
			<div class="fg-prod-detail-label">${label}</div>
			<div class="fg-prod-detail-value">${value_html}</div>
		</div>
	`;
}

function render_report_html(r) {
	const mod = REPORT_STATUS_MOD[r.status] || "neutral";
	return `
		<div class="fg-prod-report">
			<div class="fg-prod-report-top">
				<div class="fg-prod-report-customer">
					<div class="fg-prod-report-name">${esc(r.customer_name || r.customer || __("Sin cliente"))}</div>
					<div class="fg-prod-report-order">${r.sales_order ? `${__("Pedido")}: <strong>${esc(r.sales_order)}</strong>` : __("Sin pedido")}</div>
				</div>
				${render_badge(esc(r.status || "—"), mod)}
			</div>
			<div class="fg-prod-report-grid">
				${detail_field(__("Faltante original"), format_qty(r.qty_faltante))}
				${detail_field(__("Asignado a esta orden"), format_qty(r.production_qty_allocated))}
				${detail_field(__("Pick List"), r.pick_list ? esc(r.pick_list) : "—")}
				${detail_field(__("Reportado"), format_datetime_short(r.reported_on))}
			</div>
			<div class="fg-prod-report-item">${esc(r.item_name || r.item_code)} · ${esc(r.item_code)} · ${esc(r.name)}</div>
		</div>
	`;
}

function material_status_html(m) {
	if (m.level === "consumido") return render_badge(__("CONSUMIDO"), "neutral");
	if (m.level === "config") return render_badge(`⚠ ${WAREHOUSE_PROBLEMS[m.warehouse_problem] || __("BODEGA NO VÁLIDA")}`, "falta");
	if (m.level === "ok") return render_badge(`✓ ${__("DISPONIBLE")}`, "ok");
	const text = __("FALTAN {0}", [qty_with_uom(m.shortfall_qty, m.stock_uom)]);
	return render_badge(`${m.level === "falta" ? "✕" : "!"} ${text}`, m.level === "falta" ? "falta" : "parcial");
}

function render_material_html(m) {
	const warehouse = m.warehouse_problem
		? `<span class="fg-prod-warehouse-problem">${icon("triangle-alert", "fg-icon-sm")} ${WAREHOUSE_PROBLEMS[m.warehouse_problem] || ""}${
				m.source_warehouse ? ` · ${esc(m.source_warehouse)}` : ""
		  }</span>`
		: `${icon("warehouse", "fg-icon-sm")} ${esc(m.source_warehouse)}`;
	const pending_note =
		Number(m.consumed_qty) > 0 && m.level !== "consumido"
			? `<div class="fg-prod-material-note">${__("Pendiente por consumir")}: ${qty_with_uom(m.pending_qty, m.stock_uom)}</div>`
			: "";
	return `
		<div class="fg-prod-material-row fg-prod-material-row--${esc(m.level)}">
			<div class="fg-prod-material-top">
				<div class="fg-prod-material-product">
					<div class="fg-prod-material-name">${esc(m.item_name || m.item_code)}</div>
					<div class="fg-prod-material-code">${esc(m.item_code)}</div>
				</div>
				${material_status_html(m)}
			</div>
			<div class="fg-prod-material-grid">
				${metric(__("NECESARIO"), qty_with_uom(m.required_qty, m.stock_uom))}
				${metric(__("DISPONIBLE"), m.available_qty === null || m.available_qty === undefined ? "—" : qty_with_uom(m.available_qty, m.stock_uom))}
				${metric(__("CONSUMIDO"), qty_with_uom(m.consumed_qty, m.stock_uom))}
				${metric(__("FALTA"), qty_with_uom(m.shortfall_qty, m.stock_uom), Number(m.shortfall_qty) > 0 ? "danger" : "")}
			</div>
			${pending_note}
			<div class="fg-prod-material-warehouse">${warehouse}</div>
		</div>
	`;
}

function render_detail_html(d) {
	const meta = state_meta(d.state);
	const reports = d.reports || [];
	const materials = d.materials || [];
	return `
		<div class="fg-prod-detail">
			<div class="fg-prod-detail-col">
				<section class="fg-prod-detail-section">
					<div class="fg-prod-detail-top">
						<div class="fg-prod-card-product">
							<div class="fg-prod-card-name fg-prod-detail-name">${esc(d.item_name || d.production_item)}</div>
							<div class="fg-prod-card-code">${esc(d.production_item)}</div>
						</div>
						${render_badge(meta.label, meta.mod)}
					</div>
					${render_material_pill(d.material_level)}
					<div class="fg-prod-detail-grid">
						${detail_field(__("Producto"), esc(d.item_name || d.production_item))}
						${detail_field(__("Item Code"), esc(d.production_item))}
						${detail_field(__("Work Order"), esc(d.name))}
						${detail_field(__("BOM"), esc(d.bom_no))}
						${detail_field(__("Bodega producto terminado"), d.fg_warehouse ? esc(d.fg_warehouse) : "—")}
						${detail_field(__("Estado"), `${meta.label} <span class="fg-prod-native">(${esc(d.native_status)})</span>`)}
					</div>
				</section>
				<section class="fg-prod-detail-section">
					<div class="fg-prod-section-title">${__("PEDIDOS / FALTANTES ASOCIADOS")}</div>
					${reports.length ? reports.map(render_report_html).join("") : `<div class="fg-prod-muted">${__("Sin faltantes asociados.")}</div>`}
					<div class="fg-prod-total">
						<span>${__("TOTAL ASIGNADO")}</span>
						<strong>${qty_with_uom(d.reports_allocated_total, d.stock_uom)}</strong>
					</div>
				</section>
			</div>
			<div class="fg-prod-detail-col">
				<section class="fg-prod-detail-section">
					<div class="fg-prod-section-title">${__("RESUMEN")}</div>
					<div class="fg-prod-summary">
						${metric(__("CANTIDAD PLANEADA"), qty_with_uom(d.qty, d.stock_uom))}
						${metric(__("CANTIDAD PRODUCIDA"), qty_with_uom(d.produced_qty, d.stock_uom))}
						${metric(__("CANTIDAD PENDIENTE"), qty_with_uom(d.pending_qty, d.stock_uom))}
						${metric(__("ASIGNADA A FALTANTES"), qty_with_uom(d.allocated_qty, d.stock_uom))}
						${metric(__("DISPONIBLE DEL LOTE"), qty_with_uom(d.available_lot_qty, d.stock_uom))}
					</div>
					${render_progress_html(d.produced_qty, d.qty, d.stock_uom)}
				</section>
				<section class="fg-prod-detail-section">
					<div class="fg-prod-section-title">${__("MATERIAS PRIMAS")}</div>
					${materials.length ? materials.map(render_material_html).join("") : `<div class="fg-prod-muted">${__("Sin materias primas.")}</div>`}
				</section>
			</div>
		</div>
	`;
}

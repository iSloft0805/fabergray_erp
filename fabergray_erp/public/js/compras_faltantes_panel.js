// Copyright (c) 2026, Fabrigray SAS and contributors
// For license information, please see license.txt

// Centro de Faltantes y Compras -- Fase 1 (Jefe de Bodega).
// Gestión de faltantes (tabla editable: solo proveedor y valor unitario se
// escriben; cantidad, producto, cliente y pedido llegan del servidor) y
// Hojas de compras. Toda regla de negocio vive en
// fabergray_erp.compras_faltantes_service: este componente solo presenta y
// llama.
//
// ONE component, two hosts (never duplicated):
//   * page/compras_faltantes  -> standalone (own header + its 2 tabs),
//                                route /app/compras-faltantes kept working;
//   * page/jefe_de_bodega     -> embedded (no header/tabs/KPIs: the host
//                                renders its own and calls set_tab()).
// Loaded on demand with frappe.require() (Frappe appends ?v=<build version>
// to non-bundled assets, so every deploy busts the browser cache).

frappe.provide("fabergray_erp");

// Everything below is scoped to this IIFE: helper names such as flt/cint
// must never replace Frappe's own globals.
(function () {
"use strict";


const CF_METHOD = "fabergray_erp.api.compras_faltantes.";
const CF_PAGE_SIZES = [20, 50, 100];
// gestion: shortages of orders · bodega: additional purchases for Bodega's
// own inventory · hojas: purchase sheets (ONE sheet for both origins).
const CF_TABS = ["gestion", "bodega", "hojas"];
const CF_BODEGA_VIEWS = [
	{ key: "por_gestionar", label: __("Por gestionar") },
	{ key: "en_hoja", label: __("En hoja de compras") },
	{ key: "todos", label: __("Todos") },
];
const CF_VIEWS = [
	{ key: "por_gestionar", label: __("Por gestionar") },
	{ key: "en_hoja", label: __("En hoja de compras") },
	{ key: "activos", label: __("Todos los activos") },
	{ key: "solucionados", label: __("Solucionados") },
];
const CF_SHEET_STATES = ["", "Por comprar", "En compra", "Cerrada", "Anulada"];
// Two big areas (server rule: first word of the product name). VARIOS is
// the purchase table as published; LÍQUIDOS adds ENVIAR A PRODUCCIÓN.
const CF_AREAS = [
	{ key: "liquidos", label: __("LÍQUIDOS"), icon: "droplet", help: __("Cuñetes, galones, litros, botellas, envases, muestras y esencias") },
	{ key: "varios", label: __("VARIOS"), icon: "package", help: __("Todo lo demás: se compra") },
];
const CF_VIEW_PRODUCCION = { key: "produccion", label: __("En producción") };
const CF_STATE_MOD = {
	"Pendiente de gestionar": "pend",
	"Preparado para comprar": "prep",
	"Por comprar": "buy",
	"Compra parcial": "warn",
	Comprado: "ok",
	"No conseguido": "danger",
	"Enviado a producción": "prod",
	"Pendiente de recepción": "warn",
	"Recibido parcialmente": "warn",
	Solucionado: "ok",
	Anulada: "danger",
	Cerrada: "ok",
	"En compra": "warn",
};

fabergray_erp.ComprasFaltantes = class ComprasFaltantes {
	/**
	 * @param {Object} opts
	 * @param {HTMLElement|jQuery} opts.parent  where it is mounted
	 * @param {boolean} [opts.standalone=true]  own header + tabs (page/compras_faltantes)
	 * @param {string}  [opts.tab="gestion"]    "gestion" | "hojas"
	 * @param {boolean} [opts.show_kpis]        defaults to standalone
	 * @param {Function} [opts.on_open_report]  (reporte) => void: host's shortage
	 *        detail (Jefe de Bodega's "VER FALTANTE", the previous procedure)
	 */
	constructor(opts) {
		this.opts = Object.assign({ standalone: true, tab: "gestion", on_open_report: null }, opts || {});
		if (this.opts.show_kpis == null) this.opts.show_kpis = this.opts.standalone;
		this.tab = CF_TABS.includes(this.opts.tab) ? this.opts.tab : "gestion";
		this.filters = { area: "liquidos", view: "por_gestionar", txt: "", desde: "", hasta: "", proveedor: "", estado: "" };
		// Grouped by product by default; the toggle shows them one by one.
		this.agrupar = true;
		this.list_page = 1;
		this.page_length = 20;
		this.data = { total: 0, rows: [], groups: null };
		// gestion name -> { total, compra, produccion }: one selection serves
		// GENERAR HOJA DE COMPRAS (compra) and ENVIAR A PRODUCCIÓN (produccion).
		this.selection = new Map();
		// Gestión de Bodega: compra name -> { total, item_code, prov }. Kept
		// while switching tabs: one sheet can mix both selections.
		this.selection_bodega = new Map();
		this.bodega_filters = { view: "por_gestionar", txt: "", proveedor: "" };
		this.bodega_page = 1;
		this.bodega = { total: 0, rows: [] };
		this.sheet_filters = { estado: "", txt: "", desde: "", hasta: "" };
		this.sheet_page = 1;
		this.sheets = { total: 0, rows: [] };
		this.$app = $(`<div class="${this.opts.standalone ? "fg-shell fg-cf2" : "fg-cf2 cf2-embedded"}">`).appendTo($(this.opts.parent));
		this.render_shell();
		this.load();
	}

	// Embedded host switches between "gestion" and "hojas" (same instance:
	// selection, filters and page are kept while the tab is away).
	set_tab(tab) {
		tab = CF_TABS.includes(tab) ? tab : "gestion";
		if (tab === this.tab) return Promise.resolve();
		this.tab = tab;
		this.$app.find(".cf2-tab").each((_, el) => $(el).toggleClass("is-active", $(el).data("tab") === tab));
		return this.load();
	}

	// Native Promise (frappe.call returns a jQuery Deferred, whose chained
	// .then() has no .finally()).
	call(method, args, opts) {
		return Promise.resolve(
			frappe.call(Object.assign({ method: CF_METHOD + method, args: args || {} }, opts || {}))
		).then((r) => r && r.message);
	}

	refresh() {
		this.load();
	}

	// ------------------------------------------------------------------
	// Shell
	// ------------------------------------------------------------------
	render_shell() {
		if (!this.opts.standalone) {
			this.$app.html('<div class="cf2-body"></div>');
			this.$body = this.$app.find(".cf2-body");
			return;
		}
		const fullname = frappe.session.user_fullname || frappe.session.user;
		this.$app.html(`
			<div class="fg-header">
				<div class="fg-header-brand">
					<button type="button" class="fg-back-btn">${icon("arrow-left")} ${__("Jefe de Bodega")}</button>
					<span class="fg-header-logo">FABRIGRAY</span>
					<span class="fg-header-sep">|</span>
					<span class="fg-header-title">${__("Compras de faltantes")}</span>
				</div>
				<div class="fg-header-user">
					<div class="fg-header-user-info">
						<div class="fg-header-user-name">${esc(fullname)}</div>
						<div class="fg-header-user-role">${__("Jefe de Bodega")}</div>
					</div>
					<div class="fg-header-avatar">${initials(fullname)}</div>
					<button type="button" class="fg-refresh-btn" title="${__("Actualizar")}">${icon("refresh-cw")}</button>
				</div>
			</div>
			<div class="cf2-tabs" role="tablist">
				<button type="button" class="cf2-tab ${this.tab === "gestion" ? "is-active" : ""}" data-tab="gestion">${icon("triangle-alert")} ${__("Gestión de faltantes")}</button>
				<button type="button" class="cf2-tab ${this.tab === "bodega" ? "is-active" : ""}" data-tab="bodega">${icon("warehouse")} ${__("Gestión de Bodega")}</button>
				<button type="button" class="cf2-tab ${this.tab === "hojas" ? "is-active" : ""}" data-tab="hojas">${icon("file-text")} ${__("Hojas de compras")}</button>
			</div>
			<div class="cf2-body"></div>
		`);
		this.$body = this.$app.find(".cf2-body");
		this.$app.find(".fg-back-btn").on("click", () => frappe.set_route("jefe-de-bodega"));
		this.$app.find(".fg-refresh-btn").on("click", () => this.load());
		this.$app.find(".cf2-tab").on("click", (e) => {
			const tab = $(e.currentTarget).data("tab");
			if (tab === this.tab) return;
			this.tab = tab;
			this.$app.find(".cf2-tab").removeClass("is-active");
			$(e.currentTarget).addClass("is-active");
			this.load();
		});
	}

	load() {
		if (this.tab === "hojas") return this.load_sheets();
		if (this.tab === "bodega") return this.load_bodega();
		return this.load_gestion();
	}

	// ------------------------------------------------------------------
	// Gestión de faltantes
	// ------------------------------------------------------------------
	load_gestion() {
		this.$app.addClass("fg-loading");
		const args = {
			filters: this.filters,
			start: (this.list_page - 1) * this.page_length,
			page_length: this.page_length,
			agrupar: this.agrupar ? 1 : 0,
		};
		return Promise.all([this.call("get_resumen"), this.call("get_gestiones", args)])
			.then(([resumen, data]) => {
				this.resumen = resumen;
				this.data = data;
				this.render_gestion();
			})
			.finally(() => this.$app.removeClass("fg-loading"));
	}

	render_gestion() {
		const s = this.resumen || {};
		const kpis = [
			{ key: "abiertos", label: __("Faltantes abiertos"), icon: "triangle-alert", mod: "con_faltantes" },
			{ key: "por_gestionar", label: __("Por gestionar"), icon: "pencil", mod: "en_alistamiento" },
			{ key: "preparados", label: __("Preparados para comprar"), icon: "clipboard-list", mod: "pendientes" },
			{ key: "por_comprar", label: __("En hoja de compras"), icon: "shopping-cart", mod: "pendientes" },
			{ key: "solucionados_hoy", label: __("Solucionados hoy"), icon: "circle-check-big", mod: "listos" },
		];
		const kpi_html = kpis
			.map(
				(k) => `
				<div class="fg-kpi fg-kpi--${k.mod}">
					<div class="fg-kpi-icon">${icon(k.icon)}</div>
					<div class="fg-kpi-number">${cint(s[k.key])}</div>
					<div class="fg-kpi-label">${k.label}</div>
				</div>`
			)
			.join("");
		const budget_kpi = `
			<div class="fg-kpi fg-kpi--listos cf2-kpi-money">
				<div class="fg-kpi-icon">${icon("wallet")}</div>
				<div class="fg-kpi-number">${money(s.presupuesto_preparado)}</div>
				<div class="fg-kpi-label">${__("Presupuesto preparado")}</div>
			</div>`;
		const liquidos = this.filters.area === "liquidos";
		const por_area = s.por_area || {};
		const areas = CF_AREAS.map(
			(a) => `
				<button type="button" role="tab" class="cf2-area cf2-area--${a.key} ${this.filters.area === a.key ? "is-active" : ""}" data-area="${a.key}" aria-selected="${this.filters.area === a.key}">
					<span class="cf2-area-icon">${icon(a.icon)}</span>
					<span class="cf2-area-text"><strong>${a.label}</strong><small>${a.help}</small></span>
					<span class="cf2-area-count" title="${__("Por gestionar")}">${cint(por_area[a.key])}</span>
				</button>`
		).join("");
		const views = CF_VIEWS.concat(liquidos ? [CF_VIEW_PRODUCCION] : []).map(
			(v) =>
				`<button type="button" class="cf2-chip ${this.filters.view === v.key ? "is-active" : ""}" data-view="${v.key}">${v.label}${
					v.key === "produccion" && cint(s.en_produccion) ? ` <b class="cf2-chip-count">${cint(s.en_produccion)}</b>` : ""
				}</button>`
		).join("");
		this.$body.html(`
			${this.opts.show_kpis ? `<div class="fg-kpis cf2-kpis">${kpi_html}${budget_kpi}</div>` : ""}
			<div class="cf2-areas" role="tablist" aria-label="${__("Área de faltantes")}">${areas}</div>
			<div class="cf2-card cf2-card--${this.filters.area}">
				<div class="cf2-toolbar">
					<div class="cf2-chips">${views}</div>
					<label class="cf2-toggle"><input type="checkbox" class="cf2-agrupar" ${this.agrupar ? "checked" : ""}>
						<span>${__("Agrupar por producto")}</span></label>
				</div>
				<div class="cf2-filters">
					<div class="cf2-search">
						${icon("search", "fg-icon-sm")}
						<input type="text" class="cf2-input cf2-f-txt" placeholder="${__("Buscar producto, cliente, pedido o proveedor…")}" value="${esc(this.filters.txt)}">
					</div>
					<label class="cf2-field"><span>${__("Desde")}</span><input type="date" class="cf2-input cf2-f-desde" value="${esc(this.filters.desde)}"></label>
					<label class="cf2-field"><span>${__("Hasta")}</span><input type="date" class="cf2-input cf2-f-hasta" value="${esc(this.filters.hasta)}"></label>
					<label class="cf2-field"><span>${__("Proveedor")}</span><input type="text" class="cf2-input cf2-f-prov" value="${esc(this.filters.proveedor)}" placeholder="${__("Todos")}"></label>
					<button type="button" class="fg-btn fg-btn--ghost cf2-clear">${icon("x", "fg-icon-sm")} ${__("Limpiar filtros")}</button>
				</div>
				<div class="cf2-help">${icon("info", "fg-icon-sm")} ${__(
					"Escribe solo el proveedor y el valor unitario. Tab pasa al siguiente campo, Enter guarda y baja a la siguiente fila, Esc deshace."
				)}</div>
				<div class="cf2-table-wrap">${this.render_table_html()}</div>
				<div class="cf2-pagination">${this.render_pagination_html(this.data.total, this.list_page)}</div>
			</div>
			${this.render_footer_html(liquidos)}
		`);
		this.bind_gestion();
		this.update_footer();
	}

	// One selection bar for both tabs: shortages + Bodega -> ONE sheet.
	render_footer_html(liquidos) {
		return `
			<div class="cf2-footer">
				<div class="cf2-footer-info">
					<strong class="cf2-sel-count"></strong>
					<span class="cf2-sel-budget"></span>
					<span class="cf2-sel-split"></span>
				</div>
				<div class="cf2-footer-actions">
					<button type="button" class="fg-btn fg-btn--ghost cf2-select-all">${icon("list-checks", "fg-icon-sm")} <span class="cf2-long">${__("Seleccionar todos los preparados")}</span><span class="cf2-short">${__("Todos los preparados")}</span></button>
					<button type="button" class="fg-btn fg-btn--ghost cf2-select-none">${__("Limpiar selección")}</button>
					${liquidos ? `<button type="button" class="fg-btn cf2-btn-prod cf2-to-prod-selected"></button>` : ""}
					<button type="button" class="fg-btn fg-btn--solid-primary cf2-generate"></button>
				</div>
			</div>`;
	}

	bind_footer() {
		const $b = this.$body;
		$b.find(".cf2-select-none").on("click", () => {
			if (this.tab === "bodega") this.selection_bodega.clear();
			else this.selection.clear();
			this.tab === "bodega" ? this.refresh_bodega_checks() : this.refresh_checks();
		});
		$b.find(".cf2-generate").on("click", () => this.open_generate_dialog());
	}

	// ------------------------------------------------------------------
	// Gestión de Bodega: additional purchases for Bodega's own inventory
	// (no customer, order or shortage report). Same inline editing.
	// ------------------------------------------------------------------
	load_bodega() {
		this.$app.addClass("fg-loading");
		const args = { filters: this.bodega_filters, start: (this.bodega_page - 1) * this.page_length, page_length: this.page_length };
		return Promise.all([this.call("get_resumen_bodega"), this.call("get_compras_bodega", args)])
			.then(([resumen, data]) => {
				this.resumen_bodega = resumen;
				this.bodega = data;
				this.render_bodega();
			})
			.finally(() => this.$app.removeClass("fg-loading"));
	}

	render_bodega() {
		const s = this.resumen_bodega || {};
		const views = CF_BODEGA_VIEWS.map(
			(v) =>
				`<button type="button" class="cf2-chip ${this.bodega_filters.view === v.key ? "is-active" : ""}" data-bview="${v.key}">${v.label}${
					v.key === "por_gestionar" && cint(s.por_gestionar) + cint(s.preparados) ? ` <b class="cf2-chip-count">${cint(s.por_gestionar) + cint(s.preparados)}</b>` : ""
				}</button>`
		).join("");
		const rows = (this.bodega.rows || []).map((r) => this.render_bodega_row_html(r)).join("");
		this.$body.html(`
			<div class="cf2-card cf2-card--bodega">
				<div class="cf2-toolbar">
					<div class="cf2-chips">${views}</div>
					<button type="button" class="fg-btn fg-btn--solid-primary cf2-add-btn">${icon("plus", "fg-icon-sm")} ${__("AGREGAR PRODUCTO")}</button>
				</div>
				<div class="cf2-add-box" hidden>
					<div class="cf2-search">${icon("search", "fg-icon-sm")}
						<input type="text" class="cf2-input cf2-add-txt" placeholder="${__("Buscar producto del catálogo por nombre o código…")}" autocomplete="off"></div>
					<div class="cf2-add-results" role="listbox"></div>
				</div>
				<div class="cf2-filters">
					<div class="cf2-search">${icon("search", "fg-icon-sm")}
						<input type="text" class="cf2-input cf2-b-txt" placeholder="${__("Buscar en la planificación de Bodega…")}" value="${esc(this.bodega_filters.txt)}"></div>
					<label class="cf2-field"><span>${__("Proveedor")}</span><input type="text" class="cf2-input cf2-b-prov" value="${esc(this.bodega_filters.proveedor)}" placeholder="${__("Todos")}"></label>
				</div>
				<div class="cf2-help">${icon("info", "fg-icon-sm")} ${__(
					"Compras para el inventario de Bodega, sin pedido de cliente. Escribe cantidad, proveedor y valor unitario: se guardan solos. Tab pasa al siguiente campo, Enter guarda y baja, Esc deshace."
				)}</div>
				<div class="cf2-table-wrap">
					<table class="cf2-table cf2-table--bodega">
						<thead><tr>
							<th class="cf2-c-sel"><input type="checkbox" class="cf2-bsel-page" title="${__("Seleccionar la página")}"></th>
							<th>${__("Producto")}</th>
							<th class="cf2-c-num">${__("Disponible")}</th>
							<th class="cf2-c-qty">${__("Cantidad")}</th>
							<th class="cf2-c-prov">${__("Proveedor")}</th>
							<th class="cf2-c-val">${__("Valor unitario")}</th>
							<th class="cf2-c-num">${__("Total")}</th>
							<th class="cf2-c-state">${__("Estado")}</th>
						</tr></thead>
						<tbody>${rows || `<tr><td colspan="8"><div class="fg-empty">${__("Sin compras para Bodega. Usa AGREGAR PRODUCTO para planificar una.")}</div></td></tr>`}</tbody>
					</table>
				</div>
				<div class="cf2-pagination">${this.render_pagination_html(this.bodega.total, this.bodega_page)}</div>
			</div>
			${this.render_footer_html(false)}
		`);
		this.bind_bodega();
		this.update_footer();
	}

	render_bodega_row_html(r) {
		const checked = this.selection_bodega.has(r.name) ? "checked" : "";
		const edit = r.editable;
		const cell = (col, cls, label, input) =>
			`<td class="${cls}" data-label="${label}">${input}</td>`;
		return `
			<tr class="cf2-row cf2-row--bodega" data-name="${esc(r.name)}" data-modified="${esc(r.modified)}">
				<td class="cf2-c-sel"><input type="checkbox" class="cf2-bsel" ${checked} ${r.seleccionable ? "" : "disabled"}></td>
				<td class="cf2-c-prod" data-label="${__("Producto")}"><div class="cf2-prod">${esc(r.item_name)}</div><div class="cf2-sub">${esc(r.item_code)}${r.creado_por_nombre ? ` · ${esc(r.creado_por_nombre)}` : ""}</div></td>
				<td class="cf2-c-num cf2-num" data-label="${__("Disponible")}">${qty(r.disponible)} <span class="cf2-uom">${esc(r.stock_uom || "")}</span></td>
				${cell("cant", "cf2-c-qty", __("Cantidad"), edit
					? `<input type="text" class="cf2-input cf2-edit cf2-qty" data-col="cant" inputmode="decimal" value="${flt(r.cantidad) ? qty(r.cantidad) : ""}" placeholder="0"> <span class="cf2-uom">${esc(r.stock_uom || "")}</span>`
					: `<strong>${qty(r.cantidad)}</strong> <span class="cf2-uom">${esc(r.stock_uom || "")}</span>`)}
				${cell("prov", "cf2-c-prov", __("Proveedor"), edit
					? `<input type="text" class="cf2-input cf2-edit" data-col="prov" maxlength="140" list="cf2-prov-list" value="${esc(r.proveedor_texto)}" placeholder="${__("Escribir proveedor…")}" autocomplete="off">`
					: esc(r.proveedor_texto) || "—")}
				${cell("valor", "cf2-c-val", __("Valor unitario"), edit
					? `<input type="text" class="cf2-input cf2-edit cf2-money" data-col="valor" inputmode="decimal" value="${r.valor_unitario_estimado ? money_plain(r.valor_unitario_estimado) : ""}" placeholder="$ 0">`
					: r.valor_unitario_estimado ? money(r.valor_unitario_estimado) : "—")}
				<td class="cf2-c-num cf2-num cf2-total" data-label="${__("Total")}">${r.valor_total_estimado ? money(r.valor_total_estimado) : "—"}</td>
				<td class="cf2-c-state" data-label="${__("Estado")}">${pill(r.estado)}${r.motivo && !r.seleccionable ? `<div class="cf2-note">${esc(r.motivo)}</div>` : ""}<span class="cf2-save-state"></span>${
					r.eliminable ? `<button type="button" class="cf2-row-action cf2-to-buy cf2-del" data-name="${esc(r.name)}">${icon("trash-2", "fg-icon-sm")} ${__("Eliminar")}</button>` : ""
				}</td>
			</tr>`;
	}

	bind_bodega() {
		const $b = this.$body;
		if (!document.getElementById("cf2-prov-list")) $('<datalist id="cf2-prov-list">').appendTo(document.body);
		$b.find("[data-bview]").on("click", (e) => {
			this.bodega_filters.view = $(e.currentTarget).data("bview");
			this.bodega_page = 1;
			this.load_bodega();
		});
		let debounce;
		const apply = (focus) => {
			this.bodega_filters.txt = ($b.find(".cf2-b-txt").val() || "").trim();
			this.bodega_filters.proveedor = ($b.find(".cf2-b-prov").val() || "").trim();
			this.bodega_page = 1;
			this.load_bodega().then(() => {
				const el = this.$body.find(focus).trigger("focus").get(0);
				if (el && el.setSelectionRange) el.setSelectionRange(el.value.length, el.value.length);
			});
		};
		$b.find(".cf2-b-txt, .cf2-b-prov").on("input", (e) => {
			clearTimeout(debounce);
			const focus = $(e.currentTarget).hasClass("cf2-b-txt") ? ".cf2-b-txt" : ".cf2-b-prov";
			debounce = setTimeout(() => apply(focus), 400);
		});
		$b.find(".cf2-prev").on("click", () => {
			this.bodega_page -= 1;
			this.load_bodega();
		});
		$b.find(".cf2-next").on("click", () => {
			this.bodega_page += 1;
			this.load_bodega();
		});
		$b.find(".cf2-page-size").on("change", (e) => {
			this.page_length = cint($(e.currentTarget).val()) || 20;
			this.bodega_page = 1;
			this.load_bodega();
		});
		// AGREGAR PRODUCTO: catalog search, then the row appears ready to type
		$b.find(".cf2-add-btn").on("click", () => {
			const $box = $b.find(".cf2-add-box");
			$box.prop("hidden", !$box.prop("hidden"));
			if (!$box.prop("hidden")) $b.find(".cf2-add-txt").trigger("focus");
		});
		let sdebounce;
		$b.find(".cf2-add-txt")
			.on("input", (e) => {
				clearTimeout(sdebounce);
				const txt = e.currentTarget.value;
				sdebounce = setTimeout(() => this.search_products(txt), 250);
			})
			.on("keydown", (e) => {
				if (e.key === "Escape") $b.find(".cf2-add-box").prop("hidden", true);
				if (e.key === "Enter") {
					e.preventDefault();
					$b.find(".cf2-add-result").first().trigger("click");
				}
			});
		$b.find(".cf2-bsel").on("change", (e) => {
			const name = $(e.currentTarget).closest("tr").data("name");
			const row = (this.bodega.rows || []).find((r) => r.name === name);
			if (e.currentTarget.checked && row) this.selection_bodega.set(name, bodega_sel_value(row));
			else this.selection_bodega.delete(name);
			this.refresh_bodega_checks();
		});
		$b.find(".cf2-bsel-page").on("change", (e) => {
			(this.bodega.rows || []).forEach((r) => {
				if (!r.seleccionable) return;
				if (e.currentTarget.checked) this.selection_bodega.set(r.name, bodega_sel_value(r));
				else this.selection_bodega.delete(r.name);
			});
			this.refresh_bodega_checks();
		});
		$b.find(".cf2-select-all").on("click", () => {
			(this.bodega.rows || []).forEach((r) => r.seleccionable && this.selection_bodega.set(r.name, bodega_sel_value(r)));
			this.refresh_bodega_checks();
		});
		$b.find(".cf2-del").on("click", (e) => this.delete_bodega_row($(e.currentTarget).data("name")));
		$b.find(".cf2-edit").each((_, el) => {
			el.dataset.original = el.value;
		});
		$b.find(".cf2-edit")
			.on("focus input", (e) => {
				if (e.currentTarget.dataset.col === "prov") this.load_suggestions(e.currentTarget.value);
			})
			.on("keydown", (e) => this.on_edit_key(e))
			.on("change", (e) => this.save_edit($(e.currentTarget).closest("tr")));
		$b.find(".cf2-money").on("blur", (e) => {
			const n = parse_money(e.currentTarget.value);
			if (n != null && e.currentTarget.value.trim()) e.currentTarget.value = money_plain(n);
		});
		this.bind_footer();
	}

	search_products(txt) {
		const $res = this.$body.find(".cf2-add-results");
		if (String(txt || "").trim().length < 2) return $res.empty();
		const seq = (this._search_seq = (this._search_seq || 0) + 1);
		this.call("buscar_productos", { txt }, { freeze: false }).then((items) => {
			if (seq !== this._search_seq) return;
			$res.html(
				(items || []).length
					? items
							.map(
								(it) => `<button type="button" class="cf2-add-result" data-item="${esc(it.item_code)}">
									<strong>${esc(it.item_name)}</strong><small>${esc(it.item_code)} · ${esc(it.stock_uom || "")} · ${__("Disponible")}: ${qty(it.disponible)}</small></button>`
							)
							.join("")
					: `<div class="cf2-note">${__("Sin productos con ese nombre o código.")}</div>`
			);
			$res.find(".cf2-add-result").on("click", (e) => this.add_bodega_product($(e.currentTarget).data("item")));
		});
	}

	add_bodega_product(item_code) {
		this.call("agregar_producto_bodega", { item_code }, { type: "POST", freeze: false }).then((row) => {
			if (row.ya_existia) frappe.show_alert({ message: __("{0} ya estaba en la planificación de Bodega.", [row.item_name]), indicator: "blue" });
			this.bodega_filters = { view: "por_gestionar", txt: "", proveedor: "" };
			this.bodega_page = 1;
			this.load_bodega().then(() => {
				this.$body.find(`tr.cf2-row--bodega[data-name="${css_escape(row.name)}"] .cf2-edit[data-col="cant"]`).trigger("focus").trigger("select");
			});
		});
	}

	delete_bodega_row(name) {
		const row = (this.bodega.rows || []).find((r) => r.name === name);
		if (!row) return;
		frappe.confirm(__("¿Eliminar {0} de la planificación de Bodega?", [`<b>${esc(row.item_name)}</b>`]), () => {
			this.call("eliminar_compra_bodega", { compra: name }, { type: "POST" }).then(() => {
				this.selection_bodega.delete(name);
				frappe.show_alert({ message: __("Eliminado de la planificación"), indicator: "orange" });
				this.load_bodega();
			});
		});
	}

	refresh_bodega_checks() {
		this.$body.find("tr.cf2-row--bodega").each((_, tr) => {
			$(tr).find(".cf2-bsel").prop("checked", this.selection_bodega.has($(tr).data("name")));
		});
		const sel = (this.bodega.rows || []).filter((r) => r.seleccionable);
		this.$body.find(".cf2-bsel-page").prop("checked", sel.length && sel.every((r) => this.selection_bodega.has(r.name)));
		this.update_footer();
	}

	_save_bodega_now($tr) {
		if (!$tr || !$tr.length) return Promise.resolve();
		const $q = $tr.find('.cf2-edit[data-col="cant"]');
		const $p = $tr.find('.cf2-edit[data-col="prov"]');
		const $v = $tr.find('.cf2-edit[data-col="valor"]');
		const sent = { cant: ($q.val() || "").trim(), prov: ($p.val() || "").trim(), valor: ($v.val() || "").trim() };
		const changed = [["cant", $q], ["prov", $p], ["valor", $v]].some(([k, $el]) => $el.length && sent[k] !== ($el.get(0).dataset.original || "").trim());
		if (!changed) return Promise.resolve();
		const valor = parse_money(sent.valor);
		if (sent.valor && valor == null) {
			this.set_row_state($tr, "error", __("Valor inválido"));
			return Promise.resolve();
		}
		// the quantity travels as typed: the server parses it ("2,5" / "2.5")
		const cantidad = sent.cant || 0;
		this.set_row_state($tr, "saving", __("Guardando…"));
		const name = $tr.data("name");
		return this.call(
			"guardar_compras_bodega",
			{ rows: [{ name, cantidad, proveedor_texto: sent.prov, valor_unitario_estimado: valor || 0, modified: $tr.attr("data-modified") }] },
			{ type: "POST", freeze: false }
		)
			.then((r) => {
				if ((r.errors || []).length) {
					this.set_row_state($tr, "error", r.errors[0].message);
					frappe.show_alert({ message: r.errors[0].message, indicator: "orange" });
					if (r.errors.some((x) => x.conflict)) this.load_bodega();
					return;
				}
				const row = (r.saved || [])[0];
				if (row) {
					const list = this.bodega.rows || [];
					const idx = list.findIndex((x) => x.name === row.name);
					if (idx >= 0) list[idx] = row;
					$tr.attr("data-modified", row.modified);
					$tr.find(".cf2-total").html(row.valor_total_estimado ? money(row.valor_total_estimado) : "—");
					$tr.find(".cf2-c-state .cf2-pill, .cf2-c-state .cf2-note").remove();
					$tr.find(".cf2-c-state").prepend(pill(row.estado) + (row.motivo && !row.seleccionable ? `<div class="cf2-note">${esc(row.motivo)}</div>` : ""));
					const $sel = $tr.find(".cf2-bsel").prop("disabled", !row.seleccionable);
					if (!row.seleccionable) {
						$sel.prop("checked", false);
						this.selection_bodega.delete(row.name);
					} else if (this.selection_bodega.has(row.name)) this.selection_bodega.set(row.name, bodega_sel_value(row));
				}
				this.set_row_state($tr, "ok", __("Guardado"));
				$q.length && ($q.get(0).dataset.original = sent.cant);
				$p.length && ($p.get(0).dataset.original = sent.prov);
				$v.length && ($v.get(0).dataset.original = sent.valor);
				this.update_footer();
			})
			.catch(() => this.set_row_state($tr, "error", __("No se guardó")));
	}

	render_table_html() {
		const head = `
			<thead><tr>
				<th class="cf2-c-sel"><input type="checkbox" class="cf2-sel-page" title="${__("Seleccionar la página")}"></th>
				<th>${__("Producto")}</th>
				<th>${__("Cliente / Pedido")}</th>
				<th class="cf2-c-date">${__("Reportado")}</th>
				<th class="cf2-c-num">${__("Cant. faltante")}</th>
				<th class="cf2-c-prov">${__("Proveedor")}</th>
				<th class="cf2-c-val">${__("Valor unitario")}</th>
				<th class="cf2-c-num">${__("Total")}</th>
				<th class="cf2-c-state">${__("Estado")}</th>
			</tr></thead>`;
		let body = "";
		if (this.agrupar) {
			body = (this.data.groups || []).map((g) => this.render_group_html(g)).join("");
		} else {
			body = (this.data.rows || []).map((r) => this.render_row_html(r)).join("");
		}
		if (!body) {
			body = `<tr><td colspan="9"><div class="fg-empty">${__("No hay faltantes que coincidan con los filtros.")}</div></td></tr>`;
		}
		return `<table class="cf2-table">${head}<tbody>${body}</tbody></table>`;
	}

	render_row_html(r, child) {
		const checked = this.selection.has(r.name) ? "checked" : "";
		const disabled = selectable_row(r) ? "" : "disabled";
		const inputs = r.editable
			? `<td class="cf2-c-prov" data-label="${__("Proveedor")}"><input type="text" class="cf2-input cf2-edit" data-col="prov" maxlength="140"
					list="cf2-prov-list" value="${esc(r.proveedor_texto)}" placeholder="${__("Escribir proveedor…")}" autocomplete="off"></td>
				<td class="cf2-c-val" data-label="${__("Valor unitario")}"><input type="text" class="cf2-input cf2-edit cf2-money" data-col="valor" inputmode="decimal"
					value="${r.valor_unitario_estimado ? money_plain(r.valor_unitario_estimado) : ""}" placeholder="$ 0"></td>`
			: `<td class="cf2-c-prov" data-label="${__("Proveedor")}">${esc(r.proveedor_texto) || "—"}</td>
				<td class="cf2-c-val cf2-num" data-label="${__("Valor unitario")}">${r.valor_unitario_estimado ? money(r.valor_unitario_estimado) : "—"}</td>`;
		const state_note = r.motivo && !r.seleccionable && !r.editable ? `<div class="cf2-note">${esc(r.motivo)}</div>` : "";
		const prod_actions = r.produccion
			? `<button type="button" class="cf2-row-action cf2-to-prod" data-name="${esc(r.name)}">${icon("factory", "fg-icon-sm")} ${__("ENVIAR A PRODUCCIÓN")}</button>`
			: r.devolver_compra
			? `<button type="button" class="cf2-row-action cf2-to-buy" data-name="${esc(r.name)}">${icon("shopping-cart", "fg-icon-sm")} ${__("DEVOLVER A COMPRA")}</button>`
			: "";
		const prod_note = r.enviado_produccion_label ? `<div class="cf2-note">${__("Enviado por {0}", [esc(r.enviado_produccion_label)])}</div>` : "";
		const open_report =
			this.opts.on_open_report && r.reporte
				? `<button type="button" class="cf2-open-report" data-reporte="${esc(r.reporte)}" title="${__("Ver detalle y solucionar con el procedimiento de Bodega")}">${icon("eye", "fg-icon-sm")} ${__("Ver faltante")}</button>`
				: "";
		return `
			<tr class="cf2-row ${child ? "cf2-row--child" : ""}" data-name="${esc(r.name)}" data-modified="${esc(r.modified)}">
				<td class="cf2-c-sel"><input type="checkbox" class="cf2-sel" ${checked} ${disabled}></td>
				<td class="cf2-c-prod" data-label="${__("Producto")}">
					${child ? "" : `<div class="cf2-prod">${esc(r.item_name)}</div>`}
					<div class="cf2-sub">${child ? "" : esc(r.item_code) + " · "}${esc(r.stock_uom || "")}</div>
				</td>
				<td data-label="${__("Cliente / Pedido")}"><div class="cf2-cli">${esc(r.customer_name || "—")}</div><div class="cf2-sub">#${esc(r.commercial_name || "")}</div></td>
				<td class="cf2-c-date" data-label="${__("Reportado")}">${date_html(r.reported_on_label)}</td>
				<td class="cf2-c-num cf2-num" data-label="${__("Cant. faltante")}"><strong>${qty(r.qty_pendiente)}</strong> <span class="cf2-uom">${esc(r.stock_uom || "")}</span></td>
				${inputs}
				<td class="cf2-c-num cf2-num cf2-total" data-label="${__("Total")}">${r.valor_total_estimado ? money(r.valor_total_estimado) : "—"}</td>
				<td class="cf2-c-state" data-label="${__("Estado")}">${pill(r.estado_compra)}${state_note}${prod_note}<span class="cf2-save-state"></span>${prod_actions}${open_report}</td>
			</tr>`;
	}

	render_group_html(g) {
		const selectable = g.rows.filter(selectable_row);
		const all_selected = selectable.length && selectable.every((r) => this.selection.has(r.name));
		const producible = g.rows.filter((r) => r.produccion).length;
		const editable = g.rows.some((r) => r.editable);
		const prov_value = g.proveedor_texto == null ? "" : g.proveedor_texto;
		const val_value = g.valor_unitario_estimado ? money_plain(g.valor_unitario_estimado) : "";
		const mixed_prov = g.proveedor_texto == null ? `placeholder="${__("Varios — escribir para todos")}"` : `placeholder="${__("Escribir proveedor…")}"`;
		const mixed_val = g.valor_unitario_estimado == null ? `placeholder="${__("Varios")}"` : `placeholder="$ 0"`;
		const inputs = editable
			? `<td class="cf2-c-prov"><input type="text" class="cf2-input cf2-edit" data-col="prov" maxlength="140" list="cf2-prov-list" value="${esc(prov_value)}" ${mixed_prov} autocomplete="off"></td>
				<td class="cf2-c-val"><input type="text" class="cf2-input cf2-edit cf2-money" data-col="valor" inputmode="decimal" value="${val_value}" ${mixed_val}></td>`
			: `<td class="cf2-c-prov">${esc(g.proveedor_texto || "—")}</td><td class="cf2-c-val cf2-num">${g.valor_unitario_estimado ? money(g.valor_unitario_estimado) : "—"}</td>`;
		const head = `
			<tr class="cf2-row cf2-row--group" data-group="${esc(g.key)}">
				<td class="cf2-c-sel"><input type="checkbox" class="cf2-sel-group" ${all_selected ? "checked" : ""} ${selectable.length ? "" : "disabled"}></td>
				<td class="cf2-c-prod" data-label="${__("Producto")}"><div class="cf2-prod">${esc(g.item_name)}</div><div class="cf2-sub">${esc(g.item_code)} · ${esc(g.stock_uom || "")}</div></td>
				<td data-label="${__("Clientes")}"><span class="cf2-group-badge">${g.rows.length} ${g.rows.length === 1 ? __("pedido") : __("pedidos")} · ${g.clientes} ${g.clientes === 1 ? __("cliente") : __("clientes")}</span></td>
				<td class="cf2-c-date"></td>
				<td class="cf2-c-num cf2-num" data-label="${__("Cant. total")}"><strong>${qty(g.qty_pendiente)}</strong> <span class="cf2-uom">${esc(g.stock_uom || "")}</span></td>
				${inputs}
				<td class="cf2-c-num cf2-num cf2-total" data-label="${__("Total")}">${g.valor_total_estimado ? money(g.valor_total_estimado) : "—"}</td>
				<td class="cf2-c-state"><span class="cf2-save-state"></span>${
					producible
						? `<button type="button" class="cf2-row-action cf2-to-prod" data-group="${esc(g.key)}">${icon("factory", "fg-icon-sm")} ${__("ENVIAR A PRODUCCIÓN")}${producible > 1 ? ` (${producible})` : ""}</button>`
						: ""
				}</td>
			</tr>`;
		return head + g.rows.map((r) => this.render_row_html(r, true)).join("");
	}

	render_pagination_html(total, page_no) {
		const pages = Math.max(Math.ceil(cint(total) / this.page_length), 1);
		const unit = this.agrupar && this.tab === "gestion" ? __("productos") : __("registros");
		const sizes = CF_PAGE_SIZES.map((n) => `<option value="${n}" ${n === this.page_length ? "selected" : ""}>${n}</option>`).join("");
		return `
			<div class="cf2-pag-info">${cint(total)} ${unit} · ${__("Página")} ${page_no} ${__("de")} ${pages}</div>
			<div class="cf2-pag-ctrl">
				<label>${__("Filas")} <select class="cf2-input cf2-page-size">${sizes}</select></label>
				<button type="button" class="fg-btn fg-btn--ghost cf2-prev" ${page_no <= 1 ? "disabled" : ""}>${icon("chevron-left", "fg-icon-sm")}</button>
				<button type="button" class="fg-btn fg-btn--ghost cf2-next" ${page_no >= pages ? "disabled" : ""}>${icon("chevron-right", "fg-icon-sm")}</button>
			</div>`;
	}

	bind_gestion() {
		const $b = this.$body;
		if (!document.getElementById("cf2-prov-list")) {
			$('<datalist id="cf2-prov-list">').appendTo(document.body);
		}
		$b.find(".cf2-chip").on("click", (e) => {
			this.filters.view = $(e.currentTarget).data("view");
			this.list_page = 1;
			this.load_gestion();
		});
		$b.find(".cf2-area").on("click", (e) => {
			const area = $(e.currentTarget).data("area");
			if (area === this.filters.area) return;
			this.filters.area = area;
			if (area !== "liquidos" && this.filters.view === "produccion") this.filters.view = "por_gestionar";
			// a selection never mixes the two areas (each has its own actions)
			this.selection.clear();
			this.list_page = 1;
			this.load_gestion();
		});
		$b.find(".cf2-to-prod").on("click", (e) => {
			const $btn = $(e.currentTarget);
			const key = $btn.data("group");
			const rows = key
				? ((this.data.groups || []).find((g) => g.key === key) || { rows: [] }).rows.filter((r) => r.produccion)
				: [this.find_row($btn.data("name"))].filter((r) => r && r.produccion);
			this.send_to_production(rows.map((r) => r.name));
		});
		$b.find(".cf2-to-prod-selected").on("click", () => {
			const names = [];
			this.selection.forEach((v, name) => v.produccion && names.push(name));
			this.send_to_production(names);
		});
		$b.find(".cf2-to-buy").on("click", (e) => this.return_to_purchase($(e.currentTarget).data("name")));
		$b.find(".cf2-agrupar").on("change", (e) => {
			this.agrupar = e.currentTarget.checked;
			this.list_page = 1;
			this.load_gestion();
		});
		let debounce;
		const apply = () => {
			this.filters.txt = $b.find(".cf2-f-txt").val().trim();
			this.filters.desde = $b.find(".cf2-f-desde").val();
			this.filters.hasta = $b.find(".cf2-f-hasta").val();
			this.filters.proveedor = $b.find(".cf2-f-prov").val().trim();
			this.list_page = 1;
			this.load_gestion().then(() => {
				const $txt = this.$body.find(".cf2-f-txt");
				if (this._refocus) {
					this.$body.find(this._refocus).trigger("focus");
					const el = this.$body.find(this._refocus).get(0);
					if (el && el.setSelectionRange && el.type === "text") el.setSelectionRange(el.value.length, el.value.length);
					this._refocus = null;
				}
				return $txt;
			});
		};
		$b.find(".cf2-f-txt, .cf2-f-prov").on("input", (e) => {
			clearTimeout(debounce);
			this._refocus = $(e.currentTarget).hasClass("cf2-f-txt") ? ".cf2-f-txt" : ".cf2-f-prov";
			debounce = setTimeout(apply, 400);
		});
		$b.find(".cf2-f-desde, .cf2-f-hasta").on("change", apply);
		$b.find(".cf2-clear").on("click", () => {
			this.filters = { area: this.filters.area, view: this.filters.view, txt: "", desde: "", hasta: "", proveedor: "", estado: "" };
			this.list_page = 1;
			this.load_gestion();
		});
		$b.find(".cf2-prev").on("click", () => {
			this.list_page -= 1;
			this.load_gestion();
		});
		$b.find(".cf2-next").on("click", () => {
			this.list_page += 1;
			this.load_gestion();
		});
		$b.find(".cf2-page-size").on("change", (e) => {
			this.page_length = cint($(e.currentTarget).val()) || 20;
			this.list_page = 1;
			this.load_gestion();
		});

		// Selection (kept across pages and filters).
		$b.find(".cf2-sel").on("change", (e) => {
			const name = $(e.currentTarget).closest("tr").data("name");
			const row = this.find_row(name);
			if (e.currentTarget.checked && row) this.selection.set(name, sel_value(row));
			else this.selection.delete(name);
			this.sync_group_checks();
			this.update_footer();
		});
		$b.find(".cf2-sel-group").on("change", (e) => {
			const key = $(e.currentTarget).closest("tr").data("group");
			const group = (this.data.groups || []).find((g) => g.key === key);
			if (!group) return;
			group.rows.forEach((r) => {
				if (!selectable_row(r)) return;
				if (e.currentTarget.checked) this.selection.set(r.name, sel_value(r));
				else this.selection.delete(r.name);
			});
			this.refresh_checks();
		});
		$b.find(".cf2-sel-page").on("change", (e) => {
			this.visible_rows().forEach((r) => {
				if (!selectable_row(r)) return;
				if (e.currentTarget.checked) this.selection.set(r.name, sel_value(r));
				else this.selection.delete(r.name);
			});
			this.refresh_checks();
		});
		$b.find(".cf2-select-all").on("click", () => this.select_all_prepared());
		this.bind_footer();
		$b.find(".cf2-open-report").on("click", (e) => this.opts.on_open_report($(e.currentTarget).data("reporte")));

		// Inline editing.
		$b.find(".cf2-edit").each((_, el) => {
			el.dataset.original = el.value;
		});
		$b.find(".cf2-edit")
			.on("focus", (e) => {
				if (e.currentTarget.dataset.col === "prov") this.load_suggestions(e.currentTarget.value);
			})
			.on("input", (e) => {
				if (e.currentTarget.dataset.col === "prov") this.load_suggestions(e.currentTarget.value);
			})
			.on("keydown", (e) => this.on_edit_key(e))
			.on("change", (e) => this.save_edit($(e.currentTarget).closest("tr")));
		$b.find(".cf2-money").on("blur", (e) => {
			const n = parse_money(e.currentTarget.value);
			if (n != null && e.currentTarget.value.trim()) e.currentTarget.value = money_plain(n);
		});
	}

	visible_rows() {
		if (this.agrupar) return (this.data.groups || []).flatMap((g) => g.rows);
		return this.data.rows || [];
	}

	find_row(name) {
		return this.visible_rows().find((r) => r.name === name);
	}

	refresh_checks() {
		this.$body.find("tr.cf2-row[data-name]").each((_, tr) => {
			$(tr).find(".cf2-sel").prop("checked", this.selection.has($(tr).data("name")));
		});
		this.sync_group_checks();
		this.update_footer();
	}

	sync_group_checks() {
		(this.data.groups || []).forEach((g) => {
			const sel = g.rows.filter(selectable_row);
			const all = sel.length && sel.every((r) => this.selection.has(r.name));
			this.$body.find(`tr[data-group="${css_escape(g.key)}"] .cf2-sel-group`).prop("checked", !!all);
		});
		const visible = this.visible_rows().filter(selectable_row);
		this.$body.find(".cf2-sel-page").prop("checked", visible.length && visible.every((r) => this.selection.has(r.name)));
	}

	update_footer() {
		const t = selection_totals(this.selection);
		const b = bodega_totals(this.selection_bodega);
		const lines = t.compra + b.count;
		const budget = t.budget + b.budget;
		this.$body.find(".cf2-sel-count").text(lines === 1 ? __("1 línea seleccionada") : __("{0} líneas seleccionadas", [lines]));
		this.$body.find(".cf2-sel-budget").text(`${__("Presupuesto")}: ${money(budget)}`);
		this.$body
			.find(".cf2-sel-split")
			.text(`${__("Faltantes")}: ${t.compra} · ${money(t.budget)} — ${__("Bodega")}: ${b.count} · ${money(b.budget)}`);
		this.$body
			.find(".cf2-generate")
			.html(`${icon("file-plus", "fg-icon-sm")} ${__("GENERAR HOJA DE COMPRAS")} (${lines} · ${money(budget)})`)
			.prop("disabled", lines === 0)
			.attr("title", lines ? "" : __("Selecciona faltantes o compras de Bodega con cantidad, proveedor y valor unitario."));
		this.$body
			.find(".cf2-to-prod-selected")
			.html(`${icon("factory", "fg-icon-sm")} ${__("ENVIAR A PRODUCCIÓN")} (${t.produccion})`)
			.prop("disabled", t.produccion === 0)
			.attr("title", t.produccion ? "" : __("Selecciona líquidos por gestionar (no necesitan proveedor ni precio)."));
		this.$body.find(".cf2-footer").toggleClass("has-selection", lines + t.produccion > 0);
	}

	select_all_prepared() {
		this.call("get_seleccionables", { filters: this.filters }).then((r) => {
			(r.items || []).forEach((it) =>
				this.selection.set(it.name, { total: flt(it.total), compra: true, produccion: this.filters.area === "liquidos", item_code: it.item_code, prov: it.prov })
			);
			this.refresh_checks();
			frappe.show_alert({
				message: __("{0} faltantes preparados seleccionados", [(r.items || []).length]),
				indicator: "blue",
			});
		});
	}

	load_suggestions(txt) {
		clearTimeout(this._sugg_timer);
		this._sugg_timer = setTimeout(() => {
			this.call("get_proveedores_sugeridos", { txt: txt || "" }, { freeze: false }).then((list) => {
				const $dl = $("#cf2-prov-list").empty();
				(list || []).forEach((p) => $("<option>").attr("value", p).appendTo($dl));
			});
		}, 200);
	}

	on_edit_key(e) {
		const el = e.currentTarget;
		if (e.key === "Escape") {
			el.value = el.dataset.original || "";
			el.blur();
			return;
		}
		if (e.key !== "Enter") return;
		e.preventDefault();
		const $tr = $(el).closest("tr");
		const col = el.dataset.col;
		this.save_edit($tr).then(() => {
			// Down to the next editable row, same column.
			const $rows = this.$body.find("tr.cf2-row");
			const idx = $rows.index(this.$body.find(row_selector($tr)));
			const $next = $rows
				.slice(idx + 1)
				.find(`.cf2-edit[data-col="${col}"]`)
				.first();
			if ($next.length) $next.trigger("focus").trigger("select");
		});
	}

	// Saves one row (or every editable child of a group). Saves of the same
	// row are queued (Tab then Enter must never send two overlapping saves
	// with the same `modified`); the server checks `modified`, so a row
	// changed meanwhile by someone else is reported and reloaded.
	save_edit($tr) {
		this._save_queue = this._save_queue || {};
		const key = row_selector($tr);
		const previous = this._save_queue[key] || Promise.resolve();
		const next = previous.then(() => {
			const $row = this.$body.find(key).first();
			return $row.hasClass("cf2-row--bodega") ? this._save_bodega_now($row) : this._save_now($row);
		});
		this._save_queue[key] = next.catch(() => {});
		return next;
	}

	_save_now($tr) {
		if (!$tr || !$tr.length) return Promise.resolve();
		const $prov = $tr.find('.cf2-edit[data-col="prov"]');
		const $val = $tr.find('.cf2-edit[data-col="valor"]');
		if (!$prov.length && !$val.length) return Promise.resolve();
		const prov = ($prov.val() || "").trim();
		const val_raw = ($val.val() || "").trim();
		const changed = prov !== ($prov.get(0)?.dataset.original || "").trim() || val_raw !== ($val.get(0)?.dataset.original || "").trim();
		if (!changed) return Promise.resolve();
		const valor = parse_money(val_raw);
		if (val_raw && valor == null) {
			this.set_row_state($tr, "error", __("Valor inválido"));
			return Promise.resolve();
		}
		let rows = [];
		if ($tr.hasClass("cf2-row--group")) {
			const group = (this.data.groups || []).find((g) => g.key === $tr.data("group"));
			if (!group) return Promise.resolve();
			rows = group.rows
				.filter((r) => r.editable)
				.map((r) => ({
					name: r.name,
					proveedor_texto: prov || (group.proveedor_texto == null ? r.proveedor_texto : ""),
					valor_unitario_estimado: val_raw ? valor : group.valor_unitario_estimado == null ? r.valor_unitario_estimado : 0,
					modified: r.modified,
				}));
		} else {
			rows = [{ name: $tr.data("name"), proveedor_texto: prov, valor_unitario_estimado: valor || 0, modified: $tr.attr("data-modified") }];
		}
		this.set_row_state($tr, "saving", __("Guardando…"));
		return this.call("guardar_plan", { rows }, { freeze: false })
			.then((r) => {
				(r.saved || []).forEach((row) => this.apply_saved_row(row));
				if ($tr.hasClass("cf2-row--group")) this.update_group_row($tr.data("group"));
				if ((r.errors || []).length) {
					const first = r.errors[0];
					this.set_row_state($tr, "error", first.message);
					frappe.show_alert({ message: first.message, indicator: "orange" });
					if (r.errors.some((x) => x.conflict)) this.load_gestion();
				} else {
					this.set_row_state($tr, "ok", __("Guardado"));
				}
				// The originals become exactly what was SENT (never the
				// current input value: the user may already be typing the
				// next change, which must still be saved by the queued call).
				$prov.length && ($prov.get(0).dataset.original = prov);
				$val.length && ($val.get(0).dataset.original = val_raw);
				return this.call("get_resumen", {}, { freeze: false }).then((s) => {
					this.resumen = s;
					this.update_kpis();
				});
			})
			.catch(() => this.set_row_state($tr, "error", __("No se guardó")));
	}

	apply_saved_row(row) {
		const list = this.agrupar ? (this.data.groups || []).flatMap((g) => g.rows) : this.data.rows || [];
		const idx = list.findIndex((r) => r.name === row.name);
		if (idx >= 0) Object.assign(list[idx], row);
		const $tr = this.$body.find(`tr.cf2-row[data-name="${css_escape(row.name)}"]`);
		$tr.attr("data-modified", row.modified);
		$tr.find(".cf2-total").html(row.valor_total_estimado ? money(row.valor_total_estimado) : "—");
		$tr.find(".cf2-c-state .cf2-pill, .cf2-c-state .cf2-note").remove();
		$tr.find(".cf2-c-state").prepend(pill(row.estado_compra) + (row.motivo && !row.seleccionable && !row.editable ? `<div class="cf2-note">${esc(row.motivo)}</div>` : ""));
		const $sel = $tr.find(".cf2-sel").prop("disabled", !selectable_row(row));
		if (!selectable_row(row)) {
			$sel.prop("checked", false);
			this.selection.delete(row.name);
		} else if (this.selection.has(row.name)) {
			this.selection.set(row.name, sel_value(row));
		}
		if ($tr.hasClass("cf2-row--child")) {
			$tr.find('.cf2-edit[data-col="prov"]').val(row.proveedor_texto).each((_, el) => (el.dataset.original = el.value));
			$tr.find('.cf2-edit[data-col="valor"]')
				.val(row.valor_unitario_estimado ? money_plain(row.valor_unitario_estimado) : "")
				.each((_, el) => (el.dataset.original = el.value));
		}
		this.update_footer();
	}

	update_group_row(key) {
		const g = (this.data.groups || []).find((x) => x.key === key);
		if (!g) return;
		g.valor_total_estimado = g.rows.reduce((a, r) => a + flt(r.valor_total_estimado), 0);
		const $tr = this.$body.find(`tr[data-group="${css_escape(key)}"]`);
		$tr.find(".cf2-total").html(g.valor_total_estimado ? money(g.valor_total_estimado) : "—");
		$tr.find(".cf2-sel-group").prop("disabled", !g.rows.some(selectable_row));
	}

	update_kpis() {
		const s = this.resumen || {};
		const $nums = this.$body.find(".cf2-kpis .fg-kpi-number");
		["abiertos", "por_gestionar", "preparados", "por_comprar", "solucionados_hoy"].forEach((k, i) => $nums.eq(i).text(cint(s[k])));
		$nums.eq(5).text(money(s.presupuesto_preparado));
	}

	set_row_state($tr, state, text) {
		const $s = $tr.find(".cf2-save-state").first();
		$s.attr("class", `cf2-save-state is-${state}`).text(text || "");
		if (state === "ok") setTimeout(() => $s.text("").attr("class", "cf2-save-state"), 1800);
	}

	// ------------------------------------------------------------------
	// LÍQUIDOS -> Producción (server: production_service.route_shortage)
	// ------------------------------------------------------------------
	send_to_production(names) {
		names = (names || []).filter(Boolean);
		if (!names.length || this._sending) return;
		const dialog = new frappe.ui.Dialog({
			title: __("Enviar a producción"),
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "resumen",
					options: `<div class="cf2-gen-summary"><div><span>${__("Faltantes")}</span><strong>${names.length}</strong></div></div>
						<div class="cf2-gen-note">${__(
							"Salen de la lista de compra. Si el producto tiene lista de materiales se crea o reutiliza su Orden de Trabajo; si no, queda marcado para Producción. No se mueve inventario ni contabilidad."
						)}</div>`,
				},
			],
			primary_action_label: __("Enviar a producción"),
			primary_action: () => {
				if (this._sending) return;
				this._sending = true;
				dialog.get_primary_btn().prop("disabled", true);
				this.call("enviar_a_produccion", { gestiones: names }, { freeze: true, freeze_message: __("Enviando a producción…") })
					.then((res) => {
						dialog.hide();
						(res.results || []).forEach((r) => r.ok && this.selection.delete(r.name));
						this.load_gestion();
						this.show_production_result(res);
					})
					.catch(() => this.load_gestion())
					.finally(() => {
						this._sending = false;
						dialog.get_primary_btn().prop("disabled", false);
					});
			},
			secondary_action_label: __("Cancelar"),
			secondary_action: () => dialog.hide(),
		});
		dialog.$wrapper.addClass("cf2-dialog");
		dress_dialog_button(dialog.get_primary_btn(), "factory");
		dialog.show();
	}

	show_production_result(res) {
		const rows = (res.results || [])
			.map(
				(r) => `<tr class="${r.ok ? "" : "is-error"}">
					<td>${esc(r.item_name || r.name)}<div class="cf2-sub">${esc(r.customer_name || "")}${r.commercial_name ? " · #" + esc(r.commercial_name) : ""}</div></td>
					<td>${r.ok ? pill("Enviado a producción") : `<span class="cf2-pill cf2-pill--danger">${__("No enviado")}</span>`}</td>
					<td>${esc(r.message || "")}</td>
				</tr>`
			)
			.join("");
		const dialog = new frappe.ui.Dialog({
			title: __("Enviados a producción: {0}", [cint(res.enviados)]),
			size: "large",
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "body",
					options: `<div class="cf2-gen-summary">
							<div><span>${__("Enviados")}</span><strong>${cint(res.enviados)}</strong></div>
							<div><span>${__("Con orden de trabajo")}</span><strong>${cint(res.con_orden)}</strong></div>
							<div><span>${__("No enviados")}</span><strong>${cint(res.errores)}</strong></div>
						</div>
						<div class="cf2-table-wrap"><table class="cf2-table cf2-result-table"><thead><tr><th>${__("Producto")}</th><th>${__("Estado")}</th><th>${__("Resultado")}</th></tr></thead><tbody>${rows}</tbody></table></div>
						<div class="cf2-gen-note">${__(
							"Quedan gestionados por Producción. Con «Completar pedidos sin importar inventario» activo, Bodega puede completar el pedido con lo realmente alistado (se factura eso). El producto queda pendiente de fabricación y no se despacha hasta que exista físicamente."
						)}</div>`,
				},
			],
		});
		dialog.$wrapper.addClass("cf2-dialog");
		dialog.show();
	}

	return_to_purchase(name) {
		const row = this.find_row(name);
		if (!row) return;
		const dialog = new frappe.ui.Dialog({
			title: __("Devolver a compra"),
			fields: [
				{
					fieldtype: "HTML",
					options: `<div class="cf2-gen-note">${__("{0} vuelve a la lista de compra con su proveedor y valor, para comprarlo afuera.", [`<strong>${esc(row.item_name)}</strong>`])}</div>`,
				},
				{ fieldtype: "Small Text", fieldname: "motivo", label: __("Motivo (opcional)") },
			],
			primary_action_label: __("Devolver a compra"),
			primary_action: (v) => {
				dialog.get_primary_btn().prop("disabled", true);
				this.call("devolver_a_compra", { gestiones: [name], motivo: v.motivo || "" })
					.then((res) => {
						dialog.hide();
						if ((res.errors || []).length) frappe.show_alert({ message: res.errors[0].message, indicator: "orange" });
						else frappe.show_alert({ message: __("Devuelto a compra"), indicator: "green" });
						this.load_gestion();
					})
					.finally(() => dialog.get_primary_btn().prop("disabled", false));
			},
		});
		dialog.$wrapper.addClass("cf2-dialog");
		dress_dialog_button(dialog.get_primary_btn(), "shopping-cart");
		dialog.show();
	}

	// ------------------------------------------------------------------
	// Generate
	// ------------------------------------------------------------------
	open_generate_dialog() {
		if (this._generating) return;
		// only the purchase-ready shortages go on a sheet (a LÍQUIDOS selection
		// may also hold shortages to send to Producción) + Bodega replenishment
		const names = [];
		this.selection.forEach((v, name) => v.compra && names.push(name));
		const bodega = Array.from(this.selection_bodega.keys());
		if (!names.length && !bodega.length) return;
		const t = selection_totals(this.selection);
		const b = bodega_totals(this.selection_bodega);
		const productos = new Set();
		const proveedores = new Set();
		this.selection.forEach((v) => {
			if (!v.compra) return;
			productos.add(v.item_code);
			proveedores.add(v.prov);
		});
		this.selection_bodega.forEach((v) => {
			productos.add(v.item_code);
			proveedores.add(v.prov);
		});
		const request_id = `hc-${frappe.session.user}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
		Promise.all([this.call("get_compradores"), names.length ? Promise.resolve([]) : this.call("get_hojas_editables")]).then(([buyers, sheets]) => {
			const options = [{ value: "", label: __("Sin asignar (asignar después)") }].concat(
				(buyers || []).map((x) => ({ value: x.user, label: `${x.full_name} — ${x.rol}` }))
			);
			const fields = [
				{
					fieldtype: "HTML",
					fieldname: "resumen",
					options: `<div class="cf2-gen-summary">
						<div><span>${__("Compras por faltantes")}</span><strong>${money(t.budget)}</strong><small>${t.compra} ${__("líneas")}</small></div>
						<div><span>${__("Compras para Bodega")}</span><strong>${money(b.budget)}</strong><small>${b.count} ${__("líneas")}</small></div>
						<div><span>${__("Presupuesto general")}</span><strong>${money(t.budget + b.budget)}</strong></div>
						<div><span>${__("Productos")}</span><strong>${productos.size}</strong></div>
						<div><span>${__("Proveedores")}</span><strong>${proveedores.size}</strong></div>
					</div>
					<div class="cf2-gen-note">${__(
						"Una sola hoja, agrupada por proveedor. El mismo producto con igual proveedor, unidad y precio sale en una sola línea. La hoja no cierra faltantes ni mueve inventario."
					)}</div>`,
				},
			];
			if ((sheets || []).length) {
				fields.push({
					fieldtype: "Select",
					fieldname: "destino",
					label: __("Destino"),
					options: [{ value: "", label: __("Nueva hoja de compras") }].concat(
						sheets.map((h) => ({ value: h.name, label: __("Agregar a {0} ({1} · {2})", [h.name, h.generada_en_label, money(h.presupuesto_total)]) }))
					),
					description: __("Solo hojas «Por comprar». Quedará registrado quién y cuándo agregó."),
				});
			}
			fields.push(
				{ fieldtype: "Select", fieldname: "comprador", label: __("Comprador"), options, depends_on: "eval:!doc.destino" },
				{ fieldtype: "Small Text", fieldname: "observaciones", label: __("Observaciones (opcional)") }
			);
			const dialog = new frappe.ui.Dialog({
				title: __("Generar hoja de compras"),
				fields,
				primary_action_label: __("Generar hoja"),
				primary_action: (values) => {
					if (this._generating) return;
					this._generating = true;
					dialog.get_primary_btn().prop("disabled", true);
					const call = values.destino
						? this.call("agregar_a_hoja", { hoja: values.destino, compras_bodega: bodega, observacion: values.observaciones || "" }, { type: "POST", freeze: true, freeze_message: __("Agregando a la hoja…") })
						: this.call(
								"generar_hoja",
								{ gestiones: names, compras_bodega: bodega, comprador: values.comprador || "", observaciones: values.observaciones || "", client_request_id: request_id },
								{ freeze: true, freeze_message: __("Generando hoja de compras…") }
						  );
					call.then((res) => {
						dialog.hide();
						names.forEach((n) => this.selection.delete(n));
						bodega.forEach((n) => this.selection_bodega.delete(n));
						this.load();
						this.show_generated(res);
					})
						.catch(() => this.load())
						.finally(() => {
							this._generating = false;
							dialog.get_primary_btn().prop("disabled", false);
						});
				},
				secondary_action_label: __("Cancelar"),
				secondary_action: () => dialog.hide(),
			});
			dialog.$wrapper.addClass("cf2-dialog");
			dress_dialog_button(dialog.get_primary_btn(), "file-plus");
			dialog.show();
		});
	}

	show_generated(res) {
		const dialog = new frappe.ui.Dialog({
			title: __("Hoja de compras generada"),
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "body",
					options: `
						<div class="cf2-gen-ok">
							<div class="cf2-gen-ok-icon">${icon("circle-check-big")}</div>
							<div class="cf2-gen-ok-num">${esc(res.name)}</div>
							<div class="cf2-gen-ok-sub">${esc(res.generada_en_label)} · ${esc(res.comprador_nombre || __("Sin comprador asignado"))}</div>
						</div>
						<div class="cf2-gen-summary">
							<div><span>${__("Líneas")}</span><strong>${cint(res.total_lineas)}</strong></div>
							<div><span>${__("Referencias")}</span><strong>${cint(res.total_referencias)}</strong></div>
							<div><span>${__("Proveedores")}</span><strong>${cint(res.total_proveedores)}</strong></div>
							<div><span>${__("Presupuesto")}</span><strong>${money(res.presupuesto_total)}</strong></div>
							<div><span>${__("Faltantes / Bodega")}</span><strong>${money(res.total_faltantes)} · ${money(res.total_bodega)}</strong></div>
						</div>
						<div class="cf2-sheet-actions">${sheet_buttons_html(res.name)}</div>`,
				},
			],
		});
		dialog.$wrapper.addClass("cf2-dialog");
		this.bind_sheet_buttons(dialog.$wrapper);
		dialog.show();
	}

	// ------------------------------------------------------------------
	// Sheet actions (VER / IMPRIMIR / PDF / COMPARTIR)
	// ------------------------------------------------------------------
	bind_sheet_buttons($root) {
		$root.find("[data-sheet-action]").on("click", (e) => {
			const $btn = $(e.currentTarget);
			const hoja = $btn.data("hoja");
			const action = $btn.data("sheet-action");
			if (action === "ver") this.view_sheet(hoja);
			else if (action === "imprimir") this.print_sheet(hoja);
			else if (action === "anexo") this.print_sheet(hoja, true);
			else if (action === "pdf") this.download_sheet(hoja, $btn);
			else if (action === "compartir") this.share_sheet(hoja);
			else if (action === "comprador") this.reassign_sheet(hoja);
			else if (action === "anular") this.void_sheet(hoja);
		});
	}

	view_sheet(hoja) {
		this.call("get_hoja_html", { hoja }).then((r) => {
			const dialog = new frappe.ui.Dialog({
				title: __("Hoja de compras {0}", [hoja]),
				size: "extra-large",
				fields: [{ fieldtype: "HTML", fieldname: "preview" }],
			});
			dialog.$wrapper.addClass("cf2-dialog cf2-preview-dialog");
			const iframe = document.createElement("iframe");
			iframe.className = "cf2-preview-frame";
			iframe.setAttribute("sandbox", "allow-same-origin allow-modals");
			iframe.srcdoc = r.html;
			// A letter page is ~816px wide: on a narrow screen it is scaled
			// down to fit (never cut at the sides).
			const $wrap = $('<div class="cf2-preview-wrap">').append(iframe);
			const fit = () => {
				const width = $wrap.width();
				if (!width) return;
				const scale = Math.min(1, width / 816);
				$(iframe).css({ width: scale < 1 ? "816px" : "100%", transform: scale < 1 ? `scale(${scale})` : "", transformOrigin: "top left" });
				$wrap.css("height", scale < 1 ? `${Math.round(1056 * scale)}px` : "");
			};
			dialog.$wrapper.on("shown.bs.modal", fit);
			$(window).on("resize.cf2preview", fit);
			dialog.onhide = () => $(window).off("resize.cf2preview");
			dialog.fields_dict.preview.$wrapper.empty().append($wrap).append(`<div class="cf2-sheet-actions">${sheet_buttons_html(hoja, true, false, true)}</div>`);
			this.bind_sheet_buttons(dialog.fields_dict.preview.$wrapper);
			dialog.show();
		});
	}

	print_sheet(hoja, anexo) {
		const win = window.open("", "_blank");
		this.call("get_hoja_html", { hoja, anexo: anexo ? 1 : 0 }).then((r) => {
			if (!win) {
				frappe.msgprint(__("El navegador bloqueó la ventana de impresión. Permite ventanas emergentes para este sitio."));
				return;
			}
			win.document.open();
			win.document.write(r.html);
			win.document.close();
			win.focus();
			setTimeout(() => win.print(), 300);
		});
	}

	download_sheet(hoja, $btn) {
		const url = `/api/method/${CF_METHOD}download_hoja_pdf?hoja=${encodeURIComponent(hoja)}`;
		$btn && $btn.prop("disabled", true);
		return fetch(url, { method: "GET", credentials: "same-origin", headers: { Accept: "application/pdf" } })
			.then((response) => {
				const type = response.headers.get("Content-Type") || "";
				if (!response.ok || !type.includes("application/pdf")) throw new Error("pdf");
				return response.blob();
			})
			.then((blob) => {
				const a = document.createElement("a");
				a.href = URL.createObjectURL(new Blob([blob], { type: "application/pdf" }));
				a.download = `Hoja-de-Compras-${hoja}.pdf`;
				document.body.appendChild(a);
				a.click();
				setTimeout(() => {
					URL.revokeObjectURL(a.href);
					a.remove();
				}, 1000);
			})
			.catch(() => frappe.msgprint({ title: __("PDF"), message: __("No se pudo generar el PDF. Usa IMPRIMIR mientras tanto."), indicator: "red" }))
			.finally(() => $btn && $btn.prop("disabled", false));
	}

	share_sheet(hoja) {
		// Authenticated link: opening it requires an active session with
		// permission on the sheet (never a public URL).
		const url = `${window.location.origin}/api/method/${CF_METHOD}download_hoja_pdf?hoja=${encodeURIComponent(hoja)}&preview=1`;
		const title = __("Hoja de compras {0}", [hoja]);
		if (navigator.share) {
			navigator.share({ title, text: title, url }).catch(() => {});
			return;
		}
		const done = () =>
			frappe.msgprint({
				title: __("Enlace copiado"),
				message: `${__("Se copió el enlace de la hoja. Quien lo abra debe iniciar sesión y tener acceso a la hoja.")}<br><code class="cf2-share-url">${esc(url)}</code>`,
				indicator: "blue",
			});
		if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(url).then(done, done);
		else done();
	}

	reassign_sheet(hoja) {
		this.call("get_compradores").then((buyers) => {
			const dialog = new frappe.ui.Dialog({
				title: __("Asignar comprador — {0}", [hoja]),
				fields: [
					{
						fieldtype: "Select",
						fieldname: "comprador",
						label: __("Comprador"),
						reqd: 1,
						options: [{ value: "", label: "" }].concat((buyers || []).map((b) => ({ value: b.user, label: `${b.full_name} — ${b.rol}` }))),
					},
				],
				primary_action_label: __("Asignar"),
				primary_action: (v) => {
					dialog.get_primary_btn().prop("disabled", true);
					this.call("asignar_comprador", { hoja, comprador: v.comprador })
						.then(() => {
							dialog.hide();
							frappe.show_alert({ message: __("Comprador asignado"), indicator: "green" });
							this.load();
						})
						.finally(() => dialog.get_primary_btn().prop("disabled", false));
				},
			});
			dialog.$wrapper.addClass("cf2-dialog");
			dress_dialog_button(dialog.get_primary_btn(), "user-check");
			dialog.show();
		});
	}

	void_sheet(hoja) {
		const dialog = new frappe.ui.Dialog({
			title: __("Anular hoja {0}", [hoja]),
			fields: [
				{
					fieldtype: "HTML",
					options: `<div class="cf2-gen-note">${__("Los faltantes de la hoja vuelven a «Preparado para comprar». El número de hoja no se reutiliza y la hoja queda en el historial como anulada.")}</div>`,
				},
				{ fieldtype: "Small Text", fieldname: "motivo", label: __("Motivo de la anulación"), reqd: 1 },
			],
			primary_action_label: __("Anular hoja"),
			primary_action: (v) => {
				dialog.get_primary_btn().prop("disabled", true);
				this.call("anular_hoja", { hoja, motivo: v.motivo })
					.then(() => {
						dialog.hide();
						frappe.show_alert({ message: __("Hoja anulada"), indicator: "orange" });
						this.load();
					})
					.finally(() => dialog.get_primary_btn().prop("disabled", false));
			},
		});
		dialog.$wrapper.addClass("cf2-dialog");
		dress_dialog_button(dialog.get_primary_btn(), "ban", "btn-danger");
		dialog.show();
	}

	// ------------------------------------------------------------------
	// Hojas de compras (history)
	// ------------------------------------------------------------------
	load_sheets() {
		this.$app.addClass("fg-loading");
		return this.call("get_hojas", {
			filters: this.sheet_filters,
			start: (this.sheet_page - 1) * this.page_length,
			page_length: this.page_length,
		})
			.then((data) => {
				this.sheets = data;
				this.render_sheets();
			})
			.finally(() => this.$app.removeClass("fg-loading"));
	}

	render_sheets() {
		const chips = CF_SHEET_STATES.map(
			(s) => `<button type="button" class="cf2-chip ${this.sheet_filters.estado === s ? "is-active" : ""}" data-estado="${esc(s)}">${s ? esc(s) : __("Todas")}</button>`
		).join("");
		const rows = (this.sheets.rows || [])
			.map((h) => {
				const active = h.estado === "Por comprar" || h.estado === "En compra";
				const extra = `${active ? `<button type="button" class="fg-btn fg-btn--ghost cf2-mini" data-sheet-action="comprador" data-hoja="${esc(h.name)}" title="${__("Asignar comprador")}">${icon("user-check", "fg-icon-sm")}</button>` : ""}
					${h.estado === "Por comprar" ? `<button type="button" class="fg-btn fg-btn--ghost cf2-mini cf2-danger" data-sheet-action="anular" data-hoja="${esc(h.name)}" title="${__("Anular hoja")}">${icon("ban", "fg-icon-sm")}</button>` : ""}`;
				return `
					<tr class="cf2-row">
						<td data-label="${__("Hoja")}"><strong class="cf2-sheet-num">${esc(h.name)}</strong></td>
						<td data-label="${__("Fecha y hora")}">${esc(h.generada_en_label)}</td>
						<td data-label="${__("Comprador")}">${esc(h.comprador_nombre || __("Sin asignar"))}</td>
						<td class="cf2-num" data-label="${__("Faltantes")}">${cint(h.total_lineas)}</td>
						<td class="cf2-num" data-label="${__("Referencias")}">${cint(h.total_referencias)}</td>
						<td class="cf2-num" data-label="${__("Presupuesto")}"><strong>${money(h.presupuesto_total)}</strong></td>
						<td data-label="${__("Estado")}">${pill(h.estado)}</td>
						<td class="cf2-c-actions" data-label="${__("Acciones")}">${sheet_buttons_html(h.name, true, true)}${extra}</td>
					</tr>`;
			})
			.join("");
		this.$body.html(`
			<div class="cf2-card">
				<div class="cf2-toolbar"><div class="cf2-chips">${chips}</div></div>
				<div class="cf2-filters">
					<div class="cf2-search">${icon("search", "fg-icon-sm")}
						<input type="text" class="cf2-input cf2-s-txt" placeholder="${__("Buscar hoja, comprador, producto, cliente o proveedor…")}" value="${esc(this.sheet_filters.txt)}"></div>
					<label class="cf2-field"><span>${__("Desde")}</span><input type="date" class="cf2-input cf2-s-desde" value="${esc(this.sheet_filters.desde)}"></label>
					<label class="cf2-field"><span>${__("Hasta")}</span><input type="date" class="cf2-input cf2-s-hasta" value="${esc(this.sheet_filters.hasta)}"></label>
				</div>
				<div class="cf2-table-wrap">
					<table class="cf2-table cf2-sheets">
						<thead><tr><th>${__("Hoja")}</th><th>${__("Fecha y hora")}</th><th>${__("Comprador")}</th><th class="cf2-num">${__("Faltantes")}</th>
							<th class="cf2-num">${__("Referencias")}</th><th class="cf2-num">${__("Presupuesto")}</th><th>${__("Estado")}</th><th>${__("Acciones")}</th></tr></thead>
						<tbody>${rows || `<tr><td colspan="8"><div class="fg-empty">${__("No hay hojas de compras que coincidan.")}</div></td></tr>`}</tbody>
					</table>
				</div>
				<div class="cf2-pagination">${this.render_pagination_html(this.sheets.total, this.sheet_page)}</div>
			</div>
		`);
		const $b = this.$body;
		$b.find(".cf2-chip").on("click", (e) => {
			this.sheet_filters.estado = $(e.currentTarget).data("estado") || "";
			this.sheet_page = 1;
			this.load_sheets();
		});
		let debounce;
		$b.find(".cf2-s-txt").on("input", (e) => {
			clearTimeout(debounce);
			debounce = setTimeout(() => {
				this.sheet_filters.txt = $(e.currentTarget).val().trim();
				this.sheet_page = 1;
				this.load_sheets().then(() => {
					const el = this.$body.find(".cf2-s-txt").trigger("focus").get(0);
					if (el) el.setSelectionRange(el.value.length, el.value.length);
				});
			}, 400);
		});
		$b.find(".cf2-s-desde, .cf2-s-hasta").on("change", () => {
			this.sheet_filters.desde = $b.find(".cf2-s-desde").val();
			this.sheet_filters.hasta = $b.find(".cf2-s-hasta").val();
			this.sheet_page = 1;
			this.load_sheets();
		});
		$b.find(".cf2-prev").on("click", () => {
			this.sheet_page -= 1;
			this.load_sheets();
		});
		$b.find(".cf2-next").on("click", () => {
			this.sheet_page += 1;
			this.load_sheets();
		});
		$b.find(".cf2-page-size").on("change", (e) => {
			this.page_length = cint($(e.currentTarget).val()) || 20;
			this.sheet_page = 1;
			this.load_sheets();
		});
		this.bind_sheet_buttons($b);
	}
};

// -------------------------------------------------------------------------
// Helpers (pure presentation)
// -------------------------------------------------------------------------
function sheet_buttons_html(hoja, compact, mini, no_view) {
	const cls = mini ? "fg-btn fg-btn--ghost cf2-mini" : "fg-btn fg-btn--ghost";
	const h = esc(hoja);
	const label = (text) => (mini ? "" : ` ${text}`);
	return `
		${compact ? "" : `<button type="button" class="fg-btn fg-btn--solid-primary" data-sheet-action="ver" data-hoja="${h}">${icon("eye", "fg-icon-sm")} ${__("VER HOJA")}</button>`}
		${compact && !no_view ? `<button type="button" class="${cls}" data-sheet-action="ver" data-hoja="${h}" title="${__("Ver hoja")}">${icon("eye", "fg-icon-sm")}${label(__("VER HOJA"))}</button>` : ""}
		<button type="button" class="${cls}" data-sheet-action="imprimir" data-hoja="${h}" title="${__("Imprimir")}">${icon("printer", "fg-icon-sm")}${label(__("IMPRIMIR"))}</button>
		<button type="button" class="${cls}" data-sheet-action="pdf" data-hoja="${h}" title="${__("Descargar PDF")}">${icon("download", "fg-icon-sm")}${label(__("DESCARGAR PDF"))}</button>
		<button type="button" class="${cls}" data-sheet-action="anexo" data-hoja="${h}" title="${__("Imprimir con anexo de clientes y pedidos")}">${icon("list", "fg-icon-sm")}${label(__("ANEXO CLIENTES"))}</button>
		<button type="button" class="${cls}" data-sheet-action="compartir" data-hoja="${h}" title="${__("Compartir")}">${icon("share-2", "fg-icon-sm")}${label(__("COMPARTIR"))}</button>`;
}

// A row can be selected to buy (supplier + price) or, in LÍQUIDOS, to send
// to Producción (no supplier / price needed).
function selectable_row(r) {
	return !!(r && (r.seleccionable || r.produccion));
}

function sel_value(r) {
	return {
		total: flt(r.valor_total_estimado),
		compra: !!r.seleccionable,
		produccion: !!r.produccion,
		item_code: r.item_code,
		prov: String(r.proveedor_texto || "").trim().toLowerCase(),
	};
}

function bodega_sel_value(r) {
	return { total: flt(r.valor_total_estimado), item_code: r.item_code, prov: String(r.proveedor_texto || "").trim().toLowerCase() };
}

function bodega_totals(selection) {
	const t = { count: 0, budget: 0 };
	selection.forEach((v) => {
		t.count += 1;
		t.budget += flt(v.total);
	});
	return t;
}

function selection_totals(selection) {
	const t = { budget: 0, compra: 0, produccion: 0 };
	selection.forEach((v) => {
		if (v.compra) {
			t.compra += 1;
			t.budget += flt(v.total);
		}
		if (v.produccion) t.produccion += 1;
	});
	return t;
}

function date_html(label) {
	const text = String(label || "");
	const i = text.indexOf(" ");
	if (i < 0) return esc(text);
	return `${esc(text.slice(0, i))}<span class="cf2-time">${esc(text.slice(i + 1))}</span>`;
}

function pill(state) {
	const mod = CF_STATE_MOD[state] || "pend";
	return `<span class="cf2-pill cf2-pill--${mod}">${esc(state || "")}</span>`;
}

function row_selector($tr) {
	const name = $tr.data("name");
	return name ? `tr.cf2-row[data-name="${css_escape(name)}"]` : `tr[data-group="${css_escape($tr.data("group"))}"]`;
}

function css_escape(v) {
	return window.CSS && CSS.escape ? CSS.escape(String(v)) : String(v).replace(/"/g, '\\"');
}

function esc(v) {
	return frappe.utils.escape_html(v == null ? "" : String(v));
}

function cint(v) {
	return parseInt(v, 10) || 0;
}

function flt(v) {
	return parseFloat(v) || 0;
}

function qty(v) {
	const n = flt(v);
	return Number.isInteger(n) ? String(n) : n.toFixed(3).replace(/0+$/, "").replace(/\.$/, "").replace(".", ",");
}

// "$ 14.500" / "$ 14.500,50"
function money(v) {
	return "$ " + money_plain(v);
}

function money_plain(v) {
	const n = Math.round(flt(v) * 100) / 100;
	const whole = Math.trunc(Math.abs(n));
	const cents = Math.round((Math.abs(n) - whole) * 100);
	const text = String(whole).replace(/\B(?=(\d{3})+(?!\d))/g, ".");
	return (n < 0 ? "-" : "") + text + (cents ? "," + String(cents).padStart(2, "0") : "");
}

// Accepts "14500", "14.500", "$ 14.500", "14500,5", "14.500,50", "14500.5".
function parse_money(raw) {
	let s = String(raw || "").replace(/[$\s]/g, "");
	if (!s) return 0;
	if (s.includes(",")) {
		s = s.replace(/\./g, "").replace(",", ".");
	} else if (/^\d{1,3}(\.\d{3})+$/.test(s)) {
		s = s.replace(/\./g, "");
	}
	if (!/^\d+(\.\d+)?$/.test(s)) return null;
	return Math.round(parseFloat(s) * 100) / 100;
}

function icon(name, extra_class) {
	return `<svg class="fg-icon ${extra_class || ""}"><use href="#icon-${name}"></use></svg>`;
}

function initials(name) {
	const parts = (name || "").trim().split(/\s+/).filter(Boolean);
	if (!parts.length) return "?";
	return ((parts[0][0] || "") + (parts.length > 1 ? parts[1][0] : "")).toUpperCase();
}

// Plain-text dialog label + icon as a DOM node (safe across Frappe versions).
function dress_dialog_button($btn, icon_name, css_class) {
	if (!$btn || !$btn.length) return;
	if (css_class) $btn.addClass(css_class);
	$btn.addClass("fg-dialog-btn");
	$btn.find("svg.fg-dialog-btn-icon").remove();
	const $icon = $(icon(icon_name, "fg-icon-sm fg-dialog-btn-icon")).attr("aria-hidden", "true");
	const $label = $btn.find(".es-button__label").first();
	if ($label.length) $label.before($icon);
	else $btn.prepend($icon);
}
})();

// Copyright (c) 2026, Fabrigray SAS and contributors
// For license information, please see license.txt

frappe.provide("fabergray_erp");

frappe.pages["facturacion"].on_page_load = function (wrapper) {
	var page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Facturación"),
		single_column: true,
	});
	new fabergray_erp.Facturacion(page);
};

// Commit 21.4 built this Page around generate_invoice() (Commit 21.3): a
// per-line "VERIFICADO" checklist (frontend-only, never persisted) gating a
// GENERAR FACTURA button that created a real, submitted Sales Invoice.
// Commit 23.0 replaced that with a single click that flipped a Pick List
// straight to Facturado -- a real regression from the previous flow's own
// per-item review discipline. This correction (same commit) restores the
// review step, this time backed by real server-side persistence
// (api.facturacion.get_invoicing_detail()/set_invoicing_item_checked(), on
// Pick List Item's own fg_invoicing_checked/*_on/*_by Custom Fields) rather
// than a frontend-only Set() -- see api/facturacion.py's own top docstring
// for the full audit trail. mark_as_invoiced() still never creates a Sales
// Invoice/GL Entry/Payment Entry, and nothing in this file calls
// generate_invoice() -- REVISAR PEDIDO opens a review modal, never a Desk
// form, and CONFIRMAR FACTURACIÓN's own confirmation never mentions money
// or "factura electrónica".
//
// get_invoicing_queue() is real, server-side paginated (unlike the old
// get_pending_pick_lists(), fetched whole and filtered/paginated in the
// browser) -- every tab switch, search keystroke (debounced 300ms, same
// idiom as page/jefe_pick_lists/jefe_pick_lists.js) and page click re-hits
// the server. Tab counts come from get_invoicing_summary()'s own
// pendientes/facturados numbers (already fetched alongside the KPIs) rather
// than a second query per tab.
fabergray_erp.Facturacion = class Facturacion {
	constructor(page) {
		this.page = page;
		this.method_prefix = "fabergray_erp.api.facturacion.";
		this.cotizaciones_method_prefix = "fabergray_erp.api.cotizaciones.";
		this.busy = false;

		this.summary = null;
		this.rows = [];
		this.total = 0;
		this.queue_filter = ""; // "" (todos) | "Pendiente" | "Facturado"
		this.queue_search = "";
		this.queue_page = 1;
		this._search_debounce = null;
		// Commit 25.20 -- "Cotizaciones pendientes" own search, client-side
		// (that list is fully fetched, see load_billing_queue()) -- separate
		// state from queue_search above, section 15's own "usar una barra
		// por sección si UX actual lo exige": these are two structurally
		// different documents/lists in the same Page.
		this.billing_search = "";

		// Review modal state -- see open_review_dialog(). Reset every time a
		// modal opens/closes so a stale detail from a previous Pick List can
		// never leak into a newly-opened one.
		this._review_dialog = null;
		this._review_pick_list = null;
		this._review_detail = null;
		this._review_saving_rows = new Set(); // row_name -> in-flight set_invoicing_item_checked() call
		// Commit 25.25 -- vista comercial (get_invoicing_pricing()) del mismo
		// Pick List. Solo refleja lo que devuelve el servidor; nunca calcula
		// precios ni totales propios.
		this._review_pricing = null;
		this._review_pricing_busy = false;

		// Commit 25.13 -- "COTIZACIONES PENDIENTES" (billing review of
		// Quotation, entirely separate from the Pick List invoicing queue
		// above -- different document, different API module
		// (fabergray_erp.api.cotizaciones), own dialog state).
		this.billing_summary = null;
		this.billing_quotations = [];
		this._billing_review_dialog = null;
		this._billing_review_quotation = null;
		this._billing_review_detail = null;
		// Commit 25.14 -- "PRECIOS AJUSTADOS". `null` means "no mode
		// selected/detected" (the "Precio personalizado / sin ajustar"
		// state, section 3) -- set on every dialog open/refresh by
		// detect_billing_price_mode(), and again by the user's own click
		// on one of the 3 segmented-control buttons. Purely client-side
		// preview state until "APLICAR PRECIOS" is pressed -- never sent
		// to the server just by changing this.
		this._billing_review_selected_mode = null;
		// Hotfix 25.20.4, section 11 -- true only while an
		// apply_quotation_price_mode() call is actually in flight. Keeps
		// APLICAR PRECIOS (and the 5 mode buttons) disabled for exactly
		// that window so a double click can never fire two cancel+amend
		// cycles; cleared in apply_billing_price_mode()'s own `.finally()`
		// on BOTH the success and the error path, so a server error can
		// never leave the button permanently dead.
		this._billing_review_applying = false;

		this.$app = $('<div class="fg-shell fg-facturacion">').appendTo(this.page.body);
		this.render_shell();
		this.load_all();
	}

	// -------------------------------------------------------------------
	// Thin API wrapper -- frappe.call() itself does NOT return a real
	// Promise (it returns $.ajax()'s jqXHR, whose promise object never
	// implements .finally()). Wrapping it in a real Promise here is what
	// lets every .then()/.catch()/.finally() chain below behave correctly
	// -- the exact bug already fixed in page/bodega/bodega.js and
	// page/cotizaciones/cotizaciones.js, never introduced here in the
	// first place.
	// -------------------------------------------------------------------
	_frappe_call(method, args) {
		return new Promise((resolve, reject) => {
			frappe.call({
				method: method,
				args: args || {},
				callback: (r) => resolve(r.message),
				error: (r) => reject(r),
			});
		});
	}

	call(method, args) {
		return this._frappe_call(this.method_prefix + method, args);
	}

	call_cotizaciones(method, args) {
		return this._frappe_call(this.cotizaciones_method_prefix + method, args);
	}

	// -------------------------------------------------------------------
	// Shell: header (logo, title, user, refresh) stays fixed.
	// -------------------------------------------------------------------
	render_shell() {
		const fullname = frappe.session.user_fullname || frappe.session.user;
		this.$app.html(`
			<div class="fg-header">
				<div class="fg-header-brand">
					<span class="fg-header-logo">FABRIGRAY</span>
					<span class="fg-header-sep">|</span>
					<span class="fg-header-title">${__("FACTURACIÓN")}</span>
				</div>
				<div class="fg-header-user">
					<div class="fg-header-user-info">
						<div class="fg-header-user-name">${frappe.utils.escape_html(fullname)}</div>
						<div class="fg-header-user-role">${__("Facturación")}</div>
					</div>
					<div class="fg-header-avatar">${get_initials(fullname)}</div>
					<button type="button" class="fg-refresh-btn" title="${__("Actualizar")}">${icon("refresh-cw")}</button>
				</div>
			</div>
			<div class="fg-body"></div>
		`);
		this.$body = this.$app.find(".fg-body");
		this.$app.find(".fg-refresh-btn").on("click", () => this.load_all());
	}

	set_busy(is_busy) {
		this.busy = !!is_busy;
		this.$app.find(".fg-refresh-btn").prop("disabled", this.busy);
		this.$app.toggleClass("fg-loading", !!is_busy);
	}

	// =====================================================================
	// Load + render (dashboard)
	// =====================================================================
	load_all() {
		this.set_busy(true);
		this.render_skeleton();
		return Promise.all([this.call("get_invoicing_summary"), this.load_queue(), this.load_billing_queue()])
			.then(([summary]) => {
				this.summary = summary;
				this.render_body();
			})
			.catch(() => {
				// The server already showed the real error via frappe.call()'s
				// own default error dialog -- nothing to improvise here.
			})
			.finally(() => this.set_busy(false));
	}

	// Commit 25.13 -- "COTIZACIONES PENDIENTES". Fetched every load_all()
	// alongside the existing Pick List queue -- small, single-page list
	// (no server-side pagination like get_invoicing_queue() has, matching
	// get_pending_billing_review_quotations()'s own "cheap, everything at
	// once" shape, same as page/ventas/ventas.js's own Cancelados list).
	load_billing_queue() {
		return Promise.all([
			this.call_cotizaciones("get_quotation_billing_summary"),
			// Commit 25.20 -- limit: 500 (was the server default 50): the new
			// search bar below filters this list client-side, over whatever
			// this call actually fetched.
			this.call_cotizaciones("get_pending_billing_review_quotations", { limit: 500 }),
		]).then(([summary, quotations]) => {
			this.billing_summary = summary;
			this.billing_quotations = quotations || [];
		});
	}

	refresh_billing_queue() {
		this.set_busy(true);
		return this.load_billing_queue()
			.then(() => {
				this.$body.find(".fg-fact-billing-section").replaceWith(this.render_billing_queue_section());
				this.bind_billing_queue_events();
			})
			.catch(() => {})
			.finally(() => this.set_busy(false));
	}

	load_queue() {
		return this.call("get_invoicing_queue", {
			status: this.queue_filter || null,
			txt: this.queue_search,
			start: (this.queue_page - 1) * PAGE_SIZE,
			page_length: PAGE_SIZE,
		}).then((res) => {
			this.rows = res.pick_lists || [];
			this.total = res.total || 0;
		});
	}

	refresh_queue() {
		this.set_busy(true);
		return this.load_queue()
			.then(() => {
				this.$body.find(".fg-fact-queue-cards").html(this.render_cards_html());
				this.$body.find(".fg-fact-queue-pagination").html(this.render_queue_pagination_html());
			})
			.catch(() => {})
			.finally(() => this.set_busy(false));
	}

	// Refreshes KPI numbers + tab counts only, used right after a successful
	// CONFIRMAR FACTURACIÓN so "Pendientes/Facturados hoy/Facturados"
	// reflect the change without a full-page reload.
	refresh_summary() {
		return this.call("get_invoicing_summary").then((summary) => {
			this.summary = summary;
			this.$body.find(".fg-kpis--facturacion").replaceWith(this.render_kpis());
			this.$body.find(".fg-fact-tabs").replaceWith(this.render_tabs_html());
		});
	}

	render_skeleton() {
		this.$body.html(`
			<div class="fg-skeleton-kpis">
				<div class="fg-skeleton"></div><div class="fg-skeleton"></div><div class="fg-skeleton"></div>
			</div>
			<div class="fg-skeleton-cards">
				<div class="fg-skeleton"></div><div class="fg-skeleton"></div><div class="fg-skeleton"></div>
			</div>
		`);
	}

	render_body() {
		this.$body.html(`
			${this.render_kpis()}
			<div class="fg-fact-queue-section">
				<div class="fg-section-head fg-fact-queue-head">
					<div class="fg-section-title">${__("Cola de facturación")}</div>
					<button type="button" class="fg-btn fg-fact-bulk-btn" hidden>
						${icon("layers", "fg-icon-sm")} ${__("FACTURACIÓN MASIVA")}
					</button>
				</div>
				<div class="fg-fact-toolbar">
					<div class="fg-fact-search-wrap">
						${icon("search", "fg-fact-search-icon")}
						<input type="text" class="fg-fact-search-input" placeholder="${__(
							"Buscar por PEDIDO-N, cliente, fecha o Pick List..."
						)}" value="${frappe.utils.escape_html(this.queue_search || "")}">
					</div>
				</div>
				${this.render_tabs_html()}
				<div class="fg-fact-queue-cards">${this.render_cards_html()}</div>
				<div class="fg-fact-queue-pagination">${this.render_queue_pagination_html()}</div>
			</div>
			${this.render_billing_queue_section()}
		`);
		this.bind_body_events();
		this.bind_billing_queue_events();
		this.setup_bulk_invoicing();
	}

	// FACTURACIÓN MASIVA (System Manager / rol "Facturación Masiva"): the
	// button only shows when the server says this user may use it; the
	// component (public/js/facturacion_masiva.js) is loaded on demand.
	setup_bulk_invoicing() {
		const $btn = this.$body.find(".fg-fact-bulk-btn");
		const show = (config) => {
			this.bulk_config = config;
			$btn.prop("hidden", !(config && config.allowed));
		};
		if (this.bulk_config) {
			show(this.bulk_config);
		} else {
			frappe
				.xcall("fabergray_erp.api.facturacion_masiva.get_config")
				.then(show)
				.catch(() => show(null));
		}
		$btn.off("click").on("click", () => this.open_bulk_invoicing());
	}

	open_bulk_invoicing() {
		frappe.require(
			["/assets/fabergray_erp/js/facturacion_masiva.js", "/assets/fabergray_erp/css/facturacion_masiva.css"],
			() => {
				this.bulk = new fabergray_erp.FacturacionMasiva(this);
			}
		);
	}

	// =====================================================================
	// Commit 25.13 -- "COTIZACIONES PENDIENTES" (billing review of
	// Quotation). Own section, own cards, own dialog -- entirely separate
	// from the Pick List invoicing queue above (different document,
	// different API module).
	// =====================================================================
	// Commit 25.20 -- the shared matcher (fg_search.js). customer_name/
	// customer cover section 5's "cliente" (Quotation.party_name is
	// returned here as `customer`, get_pending_billing_review_quotations()
	// -- api/cotizaciones.py), transaction_date is this document's own
	// real operational date (section 13).
	billing_quotation_matches_search(q) {
		return fabergray_erp.search.matches_operational_search(q, this.billing_search, {
			text_fields: ["customer_name", "customer", "name"],
			date_fields: ["transaction_date"],
		});
	}

	render_billing_queue_cards_html() {
		const filtered = this.billing_quotations.filter((q) => this.billing_quotation_matches_search(q));
		return filtered.length
			? filtered.map((q) => this.render_billing_queue_card(q)).join("")
			: this.billing_search
				? render_search_empty_html()
				: `<div class="fg-empty">${__("No hay cotizaciones pendientes de revisión.")}</div>`;
	}

	render_billing_queue_section() {
		const pendientes = (this.billing_summary || {}).cotizaciones_pendientes ?? 0;

		return `
			<div class="fg-fact-billing-section">
				<div class="fg-section-head">
					<div class="fg-section-title">${__("Cotizaciones pendientes")}</div>
					<span class="fg-fact-billing-count">${pendientes}</span>
				</div>
				${render_search_bar_html(this.billing_search)}
				<div class="fg-fact-billing-cards">${this.render_billing_queue_cards_html()}</div>
			</div>
		`;
	}

	render_billing_queue_card(q) {
		const customer_label = frappe.utils.escape_html(q.customer_name || q.customer || "—");
		const asesora_label = frappe.utils.escape_html(q.owner_fullname || q.owner || "—");
		const total_label = frappe.format(q.grand_total, { fieldtype: "Currency" });

		return `
			<div class="fg-fact-billing-card" data-name="${frappe.utils.escape_html(q.name)}">
				<div class="fg-fact-billing-card-top">
					<div class="fg-fact-billing-card-id">#${frappe.utils.escape_html(q.name)}</div>
					<span class="fg-badge fg-badge--billing-pending">${__("Pendiente de Facturación")}</span>
				</div>
				<div class="fg-fact-billing-card-customer">${icon("user", "fg-icon-sm")} ${customer_label} ${render_company_type_badge(
			q.fg_customer_company_type
		)}</div>
				<div class="fg-fact-billing-card-meta">
					<span>${icon("user-check", "fg-icon-sm")} ${__("Asesora")}: ${asesora_label}</span>
					<span>${icon("calendar", "fg-icon-sm")} ${frappe.datetime.str_to_user(q.transaction_date)}</span>
				</div>
				<div class="fg-fact-billing-card-counts">
					<span>${q.item_count} ${q.item_count === 1 ? __("referencia") : __("referencias")}</span>
					<span>${total_label}</span>
				</div>
				<button type="button" class="fg-btn fg-btn--solid-primary fg-fact-billing-review-btn">
					${icon("clipboard-check", "fg-icon-sm")} ${__("REVISAR")}
				</button>
			</div>
		`;
	}

	// Commit 25.20 -- client-side, re-renders only .fg-fact-billing-cards
	// (never .fg-fact-billing-section itself, which also holds the search
	// input -- same "never re-render the input the user is typing into"
	// rule ventas.js's own bind_orders_search_events() already documents).
	bind_billing_queue_search_events() {
		this.$body.find(".fg-fact-billing-section .fg-search-input").on("input", (e) => {
			this.billing_search = $(e.currentTarget).val();
			this.$body
				.find(".fg-fact-billing-section .fg-search-clear")
				.toggleClass("is-visible", !!this.billing_search.trim());
			// .fg-fact-billing-cards itself is never replaced here (only its
			// own .html() content is) -- the delegated click handler bound
			// once in bind_billing_queue_card_events() below still applies
			// to whatever cards end up inside it, no re-bind needed/safe to
			// repeat (delegated events would otherwise stack).
			this.$body.find(".fg-fact-billing-cards").html(this.render_billing_queue_cards_html());
		});
		this.$body.find(".fg-fact-billing-section .fg-search-clear").on("click", () => {
			this.billing_search = "";
			this.$body.find(".fg-fact-billing-section").replaceWith(this.render_billing_queue_section());
			this.bind_billing_queue_events();
		});
	}

	bind_billing_queue_card_events() {
		this.$body.find(".fg-fact-billing-cards").on("click", ".fg-fact-billing-review-btn", (e) => {
			const name = $(e.currentTarget).closest(".fg-fact-billing-card").data("name");
			this.open_billing_review_dialog(name);
		});
	}

	bind_billing_queue_events() {
		this.bind_billing_queue_search_events();
		this.bind_billing_queue_card_events();
	}

	// Purely informational -- never clickable. Filtering happens only
	// through the Tabs (Todos/Pendientes/Facturados) below, a deliberately
	// separate control. Exclusively derived from fg_invoicing_status (this
	// commit's own operational field) -- never from Sales Invoice/
	// delivery_status, unlike the legacy get_facturacion_summary() this
	// replaces on this Page.
	render_kpis() {
		const s = this.summary || {};
		const cards = [
			{ key: "pendientes", label: __("Pendientes"), sub: __("Sin marcar como facturado"), i: "clock", mod: "fact-pendientes" },
			{ key: "facturados_hoy", label: __("Facturados hoy"), sub: __("Marcados como facturado hoy"), i: "check", mod: "fact-facturados-hoy" },
			{ key: "facturados", label: __("Facturados"), sub: __("Total histórico"), i: "circle-check-big", mod: "fact-facturados" },
		];
		const html = cards
			.map(
				(c) => `
				<div class="fg-kpi fg-kpi--${c.mod}">
					<div class="fg-kpi-icon">${icon(c.i)}</div>
					<div class="fg-kpi-number">${s[c.key] ?? 0}</div>
					<div class="fg-kpi-label">${c.label}</div>
					<div class="fg-kpi-sub">${c.sub}</div>
				</div>
			`
			)
			.join("");

		return `<div class="fg-kpis fg-kpis--facturacion">${html}</div>`;
	}

	render_tabs_html() {
		const s = this.summary || {};
		const pendientes = s.pendientes ?? 0;
		const facturados = s.facturados ?? 0;
		const tabs = [
			{ key: "", label: __("Todos"), i: "layout-grid", count: pendientes + facturados },
			{ key: "Pendiente", label: __("Pendientes"), i: "clock", count: pendientes },
			{ key: "Facturado", label: __("Facturados"), i: "check", count: facturados },
		];
		const tabs_html = tabs
			.map(
				(t) => `
				<button type="button" class="fg-fact-tab ${this.queue_filter === t.key ? "is-active" : ""}" data-filter="${
					t.key
				}">${icon(t.i, "fg-icon-sm")} ${t.label} (${t.count})</button>
			`
			)
			.join("");
		return `<div class="fg-fact-tabs">${tabs_html}</div>`;
	}

	render_cards_html() {
		if (!this.rows.length) {
			return `<div class="fg-empty">${__("No hay pedidos que coincidan.")}</div>`;
		}
		return this.rows.map((r) => this.render_queue_card(r)).join("");
	}

	// Card fields, exactly per brief: Pedido, Cliente, Pick List, cantidad
	// de productos, cantidad total, progreso de revisión (Pendiente) --
	// plus, only once Facturado, "Facturado por" + fecha/hora and a green
	// ✓ FACTURADO state (soft green tint on the whole card, same visual
	// language as Bodega's own completed-order cards). Pendiente cards get
	// REVISAR PEDIDO instead of a direct FACTURAR -- nothing here ever
	// reads/shows a $ amount.
	render_queue_card(r) {
		const is_facturado = r.fg_invoicing_status === "Facturado";
		const pedido_label = r.commercial_name || r.sales_order || r.name;
		const customer_label = frappe.utils.escape_html(r.customer_name || r.customer || __("Sin cliente"));

		// Facturación con faltantes: Draft autorizado por Jefe de Bodega --
		// se factura lo pedido, pero el alistamiento físico sigue pendiente.
		const shortage_html = r.authorized_with_shortage
			? ` <span class="fg-badge fg-badge--fact-shortage">${__("AUTORIZADO CON FALTANTES")}</span>`
			: "";
		// Facturación masiva: validada automáticamente, nunca como revisión física.
		const automatic_html =
			is_facturado && r.fg_invoicing_validation
				? ` <span class="fg-badge fg-badge--fact-automatic" title="${frappe.utils.escape_html(
						__("Facturado en {0}: validación automática, sin revisión física línea por línea.", [r.fg_invoicing_bulk_batch || ""])
				  )}">${__("VALIDACIÓN AUTOMÁTICA")}</span>`
				: "";
		const status_html =
			(is_facturado
				? `<span class="fg-badge fg-badge--fact-facturado">${icon("check", "fg-icon-sm")} ${__("FACTURADO")}</span>`
				: `<span class="fg-badge fg-badge--fact-pendiente">${__("Pendiente")}</span>`) +
			shortage_html +
			automatic_html;

		const total_items = r.total_items ?? r.item_count ?? 0;
		const checked_items = r.checked_items ?? 0;

		const footer_html = is_facturado
			? `
				<div class="fg-fact-queue-card-invoiced">
					<span>${__("Facturado por")}: <strong>${frappe.utils.escape_html(
						r.fg_invoiced_by_fullname || r.fg_invoiced_by || "—"
					)}</strong></span>
					<span>${__("Fecha")}: <strong>${
						r.fg_invoiced_on ? frappe.datetime.str_to_user(r.fg_invoiced_on) : "—"
					}</strong></span>
				</div>
				${this.render_invoice_pdf_html(r)}
			`
			: `
				<div class="fg-fact-queue-card-progress">
					<div class="fg-progress-track"><div class="fg-progress-fill" style="--fg-progress-width:${
						total_items ? (checked_items / total_items) * 100 : 0
					}%"></div></div>
					<span class="fg-fact-queue-card-progress-label">${checked_items}/${total_items} ${__("revisados")}</span>
				</div>
				<button type="button" class="fg-btn fg-btn--solid-primary fg-fact-review-btn">
					${icon("eye", "fg-icon-sm")} ${__("REVISAR PEDIDO")}
				</button>
			`;

		return `
			<div class="fg-fact-queue-card ${is_facturado ? "is-facturado" : ""}" data-name="${frappe.utils.escape_html(
			r.name
		)}">
				<div class="fg-fact-queue-card-top">
					<div class="fg-fact-queue-card-id">${__("PEDIDO")} #${frappe.utils.escape_html(pedido_label)}</div>
					${status_html}
				</div>
				<div class="fg-fact-queue-card-customer">${icon("user", "fg-icon-sm")} ${customer_label} ${render_company_type_badge(
			r.fg_customer_company_type
		)}</div>
				<div class="fg-fact-queue-card-meta">
					<span class="fg-fact-queue-card-picklist">${icon("clipboard-list", "fg-icon-sm")} ${frappe.utils.escape_html(
			r.name
		)}</span>
				</div>
				<div class="fg-fact-queue-card-meta">
					<span>${icon("package", "fg-icon-sm")} ${r.item_count} ${
			r.item_count === 1 ? __("referencia") : __("referencias")
		}</span>
					<span>${format_qty(r.total_qty)} ${__("unidades")}</span>
				</div>
				${footer_html}
			</div>
		`;
	}

	// Commit 25.23 -- PDF comercial de factura, solo en tarjetas Facturado.
	// El select refleja r.fg_invoice_issuer (persistido en el Pick List por
	// set_invoice_issuer()); VER/DESCARGAR siempre usan ese valor guardado,
	// nunca el estado del navegador.
	// Ajuste numeración por empresa -- el número se asigna al FACTURAR
	// (mark_as_invoiced(), con el emisor elegido en Revisar pedido); desde
	// ahí el emisor queda fijo: el select se deshabilita y se muestra el
	// número. Un Facturado histórico sin número conserva el select editable
	// (SIN NUMERAR) -- elegir emisor nunca consume la serie.
	render_invoice_pdf_html(r) {
		const current = r.fg_invoice_issuer || "";
		const number = invoice_number_text(r);
		const options = [`<option value="" ${current ? "" : "selected"}>${__("Selecciona...")}</option>`]
			.concat(
				INVOICE_ISSUERS.map(
					(issuer) =>
						`<option value="${issuer}" ${issuer === current ? "selected" : ""}>${invoice_issuer_label(issuer)}</option>`
				)
			)
			.join("");
		return `
			<div class="fg-fact-invoice-pdf">
				<label class="fg-fact-invoice-pdf-field">
					<span class="fg-fact-invoice-pdf-label">${__("EMPRESA EMISORA")}</span>
					<select class="fg-fact-invoice-issuer" ${number ? "disabled" : ""}>${options}</select>
				</label>
				${invoice_number_badge_html(number)}
				<div class="fg-fact-invoice-pdf-actions">
					<button type="button" class="fg-btn fg-fact-invoice-view">${icon("file-text", "fg-icon-sm")} ${__("VER PDF")}</button>
					<button type="button" class="fg-btn fg-btn--solid-primary fg-fact-invoice-download">${icon(
						"download",
						"fg-icon-sm"
					)} ${__("DESCARGAR PDF")}</button>
				</div>
			</div>
		`;
	}

	// Guarda la elección apenas cambia el select. Mientras la request está
	// en vuelo, select y botones quedan deshabilitados para que un VER/
	// DESCARGAR nunca salga con un emisor aún no persistido. Si el servidor
	// rechaza, el select vuelve al último valor guardado.
	save_invoice_issuer(pick_list_name, issuer, $card) {
		const row = this.rows.find((r) => r.name === pick_list_name);
		const $controls = $card.find(".fg-fact-invoice-issuer, .fg-fact-invoice-view, .fg-fact-invoice-download");
		const revert = () => $card.find(".fg-fact-invoice-issuer").val((row && row.fg_invoice_issuer) || "");

		if (!issuer) {
			revert();
			return;
		}
		$controls.prop("disabled", true);
		this.call("set_invoice_issuer", { pick_list_name: pick_list_name, issuer: issuer })
			.then((result) => {
				if (row) {
					row.fg_invoice_issuer = result.fg_invoice_issuer;
					row.fg_invoice_number = result.fg_invoice_number;
					row.fg_invoice_number_display = result.fg_invoice_number_display;
				}
				frappe.show_alert({ message: __("Empresa emisora guardada: {0}", [invoice_issuer_label(result.fg_invoice_issuer)]), indicator: "green" }, 4);
			})
			.catch(() => revert())
			.finally(() => {
				$controls.prop("disabled", false);
				// Numerada: el emisor ya no puede cambiarse (el servidor también lo rechaza).
				if (row && row.fg_invoice_number) $card.find(".fg-fact-invoice-issuer").prop("disabled", true);
			});
	}

	invoice_issuer_of(pick_list_name) {
		const row = this.rows.find((r) => r.name === pick_list_name);
		const issuer = row && row.fg_invoice_issuer;
		if (!issuer) {
			frappe.msgprint(__("Selecciona la empresa emisora de la factura."));
			return null;
		}
		return issuer;
	}

	render_queue_pagination_html() {
		if (!this.total) return "";
		const page_count = Math.max(Math.ceil(this.total / PAGE_SIZE), 1);
		const start = (this.queue_page - 1) * PAGE_SIZE + 1;
		const end = Math.min(this.queue_page * PAGE_SIZE, this.total);
		return `
			<div class="fg-fact-pagination-info">${__("Mostrando {0} a {1} de {2} pedidos", [start, end, this.total])}</div>
			<div class="fg-fact-pagination-controls">
				<button type="button" class="fg-fact-pagination-btn fg-fact-pagination-prev" ${
					this.queue_page <= 1 ? "disabled" : ""
				}>${icon("chevron-left")}</button>
				<span class="fg-fact-pagination-page">${this.queue_page}</span>
				<button type="button" class="fg-fact-pagination-btn fg-fact-pagination-next" ${
					this.queue_page >= page_count ? "disabled" : ""
				}>${icon("chevron-right")}</button>
			</div>
		`;
	}

	bind_body_events() {
		this.$body.find(".fg-fact-search-input").on("input", (e) => {
			const val = $(e.currentTarget).val();
			clearTimeout(this._search_debounce);
			this._search_debounce = setTimeout(() => {
				this.queue_search = val;
				this.queue_page = 1;
				this.refresh_queue();
			}, 300);
		});

		this.$body.find(".fg-fact-tabs").on("click", ".fg-fact-tab", (e) => {
			this.queue_filter = $(e.currentTarget).data("filter") || "";
			this.queue_page = 1;
			this.$body.find(".fg-fact-tabs").replaceWith(this.render_tabs_html());
			this.refresh_queue();
		});

		// Delegated on the stable container -- survives refresh_queue()'s
		// .html() swap without needing to be re-bound on every reload.
		this.$body.find(".fg-fact-queue-cards").on("click", ".fg-fact-review-btn", (e) => {
			e.stopPropagation();
			const name = $(e.currentTarget).closest(".fg-fact-queue-card").data("name");
			this.open_review_dialog(name);
		});

		// Commit 25.23 -- PDF comercial de factura (delegados, igual que el
		// botón de revisión de arriba).
		this.$body.find(".fg-fact-queue-cards").on("change", ".fg-fact-invoice-issuer", (e) => {
			const $card = $(e.currentTarget).closest(".fg-fact-queue-card");
			this.save_invoice_issuer($card.data("name"), $(e.currentTarget).val(), $card);
		});
		this.$body.find(".fg-fact-queue-cards").on("click", ".fg-fact-invoice-view", (e) => {
			e.stopPropagation();
			const name = $(e.currentTarget).closest(".fg-fact-queue-card").data("name");
			if (this.invoice_issuer_of(name)) open_fabrigray_invoice_pdf(name);
		});
		this.$body.find(".fg-fact-queue-cards").on("click", ".fg-fact-invoice-download", (e) => {
			e.stopPropagation();
			const name = $(e.currentTarget).closest(".fg-fact-queue-card").data("name");
			if (this.invoice_issuer_of(name)) download_fabrigray_invoice_pdf(name);
		});

		this.$body.find(".fg-fact-queue-pagination").on("click", ".fg-fact-pagination-prev", () => {
			this.queue_page = Math.max(this.queue_page - 1, 1);
			this.refresh_queue();
		});
		this.$body.find(".fg-fact-queue-pagination").on("click", ".fg-fact-pagination-next", () => {
			this.queue_page = this.queue_page + 1;
			this.refresh_queue();
		});
	}

	// =====================================================================
	// REVISAR PEDIDO -- large modal listing every Pick List Item row via
	// get_invoicing_detail(). Each checkbox toggle calls
	// set_invoicing_item_checked() IMMEDIATELY (no separate "guardar
	// progreso" button -- every line already persists on its own) and shows
	// a discrete "✓ Guardado" next to that row; CONFIRMAR FACTURACIÓN stays
	// disabled (both visually and by simply not being clickable while
	// disabled) until every row is checked. No qty/rate/amount/importe/
	// total is ever sent or shown here beyond the plain requested/alistada
	// quantity -- this modal never reaches the Sales Invoice engine at all.
	// =====================================================================
	open_review_dialog(pick_list_name) {
		if (!pick_list_name) return;

		this._review_pick_list = pick_list_name;
		this._review_detail = null;
		this._review_issuer = null;
		this._review_payment_method = null;
		this._review_due_date = null;
		this._review_payment_saving = false;
		this._review_pricing = null;
		this._review_saving_rows = new Set();

		const dialog = new frappe.ui.Dialog({
			title: `<span class="fg-fact-review-title"><span class="fg-fact-review-title-icon">${icon(
				"clipboard-check"
			)}</span>${__("Revisar pedido")}</span>`,
			size: "extra-large",
			fields: [{ fieldtype: "HTML", fieldname: "review_html" }],
			// Plain-text labels: the icons are added as DOM nodes right below
			// (dress_dialog_button) -- see that helper for why.
			primary_action_label: __("CONFIRMAR FACTURACIÓN"),
			primary_action: () => this.confirm_facturacion_from_dialog(),
			secondary_action_label: __("CERRAR"),
			secondary_action: () => dialog.hide(),
		});
		dialog.$wrapper.addClass("fg-fact-review-dialog");
		dress_dialog_button(dialog.get_secondary_btn(), "x", "fg-fact-review-btn-close");
		dress_dialog_button(dialog.get_primary_btn(), "check", "fg-fact-review-btn-confirm");
		dialog.disable_primary_action();
		dialog.fields_dict.review_html.$wrapper.html(
			`<div class="fg-fact-review-loading">${__("Cargando...")}</div>`
		);
		dialog.show();
		this._review_dialog = dialog;

		Promise.all([
			this.call("get_invoicing_detail", { pick_list: pick_list_name }),
			this.call("get_invoicing_pricing", { pick_list_name: pick_list_name }),
		])
			.then(([detail, pricing]) => {
				if (this._review_pick_list !== pick_list_name) return; // dialog closed/reopened meanwhile
				this._review_detail = detail;
				this._review_pricing = pricing;
				this._review_issuer = detail.fg_invoice_issuer || null;
				// Lo guardado en el Pick List (set_invoice_payment_terms());
				// un pedido nuevo llega vacío -- nunca se preselecciona nada.
				this._review_payment_method = detail.fg_invoice_payment_method || null;
				this._review_due_date = detail.fg_invoice_due_date || null;
				this.render_review_dialog_body();
			})
			.catch(() => dialog.hide());
	}

	// Two-column info/summary header, progress card, product table and
	// instructional callout -- see design_references/
	// facturacion_revisar_pedido_v2.png for the visual this reproduces.
	// Every number here comes straight from get_invoicing_detail()'s own
	// response, never recomputed/guessed client-side.
	render_review_dialog_body() {
		const dialog = this._review_dialog;
		const d = this._review_detail;
		if (!dialog || !d) return;

		const pedido_label = d.commercial_name || d.sales_order || d.pick_list;
		const customer_label = frappe.utils.escape_html(d.customer_name || d.customer || __("Sin cliente"));
		const is_facturado = d.fg_invoicing_status === "Facturado";
		const pct = review_progress_pct(d);
		// Commit 25.22, section 11 -- the one legitimate visible warning:
		// never a blocked/hidden view, just a clearly-labelled "Sin
		// clasificar" plus this explanatory line so it reads as actionable,
		// not as a silent gap.
		const company_type_warning_html = d.fg_customer_company_type
			? ""
			: `<div class="fg-fact-review-company-type-warning">${__(
					"Este cliente no tiene Empresa / Tipo de facturación definido. Actualízalo en Gestión de Clientes antes de facturar."
			  )}</div>`;

		// Hotfix 25.26.1 -- the Vendedora's own observación (Sales Order
		// fg_observations, read-only): escaped text, whole block omitted when
		// there is none. Never an input -- Facturación cannot edit it here.
		const observations = (d.order_observations || "").trim();
		const observations_html = observations
			? `<div class="fg-fact-review-observations">
					<div class="fg-fact-review-observations-label">${icon("file-text", "fg-icon-sm")} ${__("OBSERVACIONES DEL PEDIDO")}</div>
					<div class="fg-fact-review-observations-text">${frappe.utils.escape_html(observations)}</div>
				</div>`
			: "";

		// Facturación con faltantes: se factura lo pedido; cada línea muestra
		// Pedido | Alistado | Pendiente -- nunca como físicamente completo.
		const shortage_html = d.authorized_with_shortage
			? `<div class="fg-fact-review-shortage">
					<span class="fg-badge fg-badge--fact-shortage">${__("AUTORIZADO CON FALTANTES")}</span>
					<span>${__("Autorizado por {0} el {1}. Las cantidades pendientes siguen por alistar físicamente.", [
						frappe.utils.escape_html(d.shortage_authorized_by || "—"),
						d.shortage_authorized_on ? frappe.datetime.str_to_user(d.shortage_authorized_on) : "—",
					])}</span>
				</div>`
			: "";

		// Facturación masiva: the checklist was not marked -- say so plainly.
		const automatic_html =
			is_facturado && d.fg_invoicing_validation
				? `<div class="fg-fact-review-automatic">
					<span class="fg-badge fg-badge--fact-automatic">${__("VALIDACIÓN AUTOMÁTICA")}</span>
					<span>${__("Facturado mediante la facturación masiva {0}. Los productos no se revisaron físicamente línea por línea.", [
						frappe.utils.escape_html(d.fg_invoicing_bulk_batch || ""),
					])}</span>
				</div>`
				: "";

		// HOTFIX cantidades divididas: one review line per COMMERCIAL line.
		this._review_lines = review_lines(d);
		const items_html = this._review_lines.length
			? `${automatic_html}${shortage_html}<div class="fg-fact-review-table">
					<div class="fg-fact-review-table-head">
						<span class="fg-fact-review-col-idx">#</span>
						<span class="fg-fact-review-col-product">${__("Producto")}</span>
						<span class="fg-fact-review-col-code">${__("Código")}</span>
						<span class="fg-fact-review-col-qty">${__("Cantidad")}</span>
						<span class="fg-fact-review-col-uom">${__("Unidad")}</span>
						<span class="fg-fact-review-col-public">${__("Precio público")}</span>
						<span class="fg-fact-review-col-final">${__("Precio final")}</span>
						<span class="fg-fact-review-col-total">${__("Total")}</span>
						<span class="fg-fact-review-col-status">${__("Estado")}</span>
					</div>
					<div class="fg-fact-review-table-body">${this._review_lines
						.map((item, idx) => this.render_review_item_row(item, idx + 1, is_facturado))
						.join("")}</div>
				</div>`
			: `<div class="fg-empty fg-empty--sm">${__("Sin productos.")}</div>`;

		dialog.fields_dict.review_html.$wrapper.html(`
			<div class="fg-fact-review-info">
				<div class="fg-fact-review-info-main">
					<div class="fg-fact-review-pedido-icon">${icon("shopping-cart")}</div>
					<div class="fg-fact-review-pedido-block">
						<div class="fg-fact-review-pedido-title">${__("PEDIDO")} #${frappe.utils.escape_html(pedido_label)}</div>
						<div class="fg-fact-review-info-grid">
							<div class="fg-fact-review-info-item">
								<div class="fg-fact-review-info-label">${__("Cliente")}</div>
								<div class="fg-fact-review-info-value">${customer_label}</div>
							</div>
							<div class="fg-fact-review-info-item">
								<div class="fg-fact-review-info-label">${__("Empresa / Tipo")}</div>
								<div class="fg-fact-review-info-value">${render_company_type_badge(d.fg_customer_company_type)}</div>
								${company_type_warning_html}
							</div>
							<div class="fg-fact-review-info-item">
								<div class="fg-fact-review-info-label">${__("EMPRESA EMISORA")}</div>
								<div class="fg-fact-review-info-value">${this.render_review_issuer_html(d, is_facturado)}</div>
							</div>
							<div class="fg-fact-review-info-item">
								<div class="fg-fact-review-info-label">${__("Pick List")}</div>
								<div class="fg-fact-review-info-value fg-fact-review-info-value--link">
									${frappe.utils.escape_html(d.pick_list)}
									<button type="button" class="fg-fact-review-copy-btn" title="${__("Copiar")}">${icon("copy", "fg-icon-sm")}</button>
								</div>
							</div>
						</div>
					</div>
				</div>
				<div class="fg-fact-review-summary-cards">
					<div class="fg-fact-review-summary-card fg-fact-review-summary-card--products">
						<div class="fg-fact-review-summary-icon">${icon("box")}</div>
						<div class="fg-fact-review-summary-label">${__("Productos")}</div>
						<div class="fg-fact-review-summary-value fg-fact-review-summary-value--products">${d.total_items}</div>
						<div class="fg-fact-review-summary-unit">${d.total_items === 1 ? __("producto") : __("productos")}</div>
					</div>
					<div class="fg-fact-review-summary-card fg-fact-review-summary-card--qty">
						<div class="fg-fact-review-summary-icon">${icon("boxes")}</div>
						<div class="fg-fact-review-summary-label">${__("Cantidad total")}</div>
						<div class="fg-fact-review-summary-value fg-fact-review-summary-value--qty">${format_qty(d.total_qty)}</div>
						<div class="fg-fact-review-summary-unit">${__("unidades")}</div>
					</div>
					<div class="fg-fact-review-summary-card fg-fact-review-summary-card--progress">
						<div class="fg-fact-review-summary-icon">${icon("clipboard-list")}</div>
						<div class="fg-fact-review-summary-label">${__("Progreso")}</div>
						<div class="fg-fact-review-summary-value fg-fact-review-summary-value--progress">${format_qty(pct)}%</div>
						<div class="fg-fact-review-summary-unit fg-fact-review-summary-unit--progress">${d.checked_items} ${__(
			"de"
		)} ${d.total_items} ${__("revisados")}</div>
					</div>
				</div>
			</div>

			${this.render_review_payment_html()}

			${observations_html}

			<div class="fg-fact-review-progress-card ${pct >= 100 ? "is-complete" : ""}">
				<div class="fg-fact-review-progress-head">
					<span>${__("Progreso de revisión")}</span>
					<span class="fg-fact-review-progress-count">${d.checked_items} ${__("de")} ${d.total_items} ${__("productos revisados")}</span>
				</div>
				<div class="fg-fact-review-progress-track">
					<div class="fg-fact-review-progress-fill" style="width:${pct}%"></div>
					<span class="fg-fact-review-progress-pct">${format_qty(pct)}%</span>
				</div>
			</div>

			${this.render_review_pricing_section_html()}

			${items_html}

			<div class="fg-fact-review-callout">
				${icon("info", "fg-icon-sm")}
				<span>${__(
					"Marca cada producto conforme lo revisas. Cuando todos estén revisados, podrás confirmar la facturación."
				)}</span>
			</div>

			${
				is_facturado
					? `<div class="fg-fact-review-readonly-note">${icon("check", "fg-icon-sm")} ${__(
							"Este pedido ya fue facturado -- el checklist es de solo lectura."
					  )}</div>`
					: ""
			}
		`);

		this.bind_review_dialog_events();
		this.refresh_review_primary_action();
	}

	// =====================================================================
	// Commit 25.25 -- precios de factura (get_invoicing_pricing()/
	// apply_invoice_price_mode()/set_invoice_line_price()). Todo número
	// mostrado viene del servidor; el JS solo formatea.
	// =====================================================================
	review_pricing_line(row_name) {
		const p = this._review_pricing;
		const line = p ? (p.lines || []).find((l) => l.row_name === row_name) : null;
		const group = (this._review_lines || []).find((l) => l.row_name === row_name && (l.row_names || []).length > 1);
		if (!line || !group) return line;
		// HOTFIX: the commercial line's total = sum of its internal rows.
		const members = (p.lines || []).filter((l) => group.row_names.includes(l.row_name));
		const amounts = members.map((l) => l.amount);
		const total = amounts.some((a) => a === null || a === undefined)
			? null
			: Math.round(amounts.reduce((acc, a) => acc + Math.round(flt(a) * 100), 0)) / 100;
		return Object.assign({}, line, { amount: total });
	}

	render_review_pricing_section_html() {
		const p = this._review_pricing;
		if (!p) {
			return `<div class="fg-fact-pricing fg-fact-pricing--empty">${__("No se pudieron cargar los precios.")}</div>`;
		}
		const lines = p.lines || [];
		const common_mode = lines.length && lines.every((l) => l.price_mode === lines[0].price_mode) ? lines[0].price_mode : null;
		const modes_html = p.locked
			? `<span class="fg-fact-pricing-locked">${icon("lock", "fg-icon-sm")} ${__("Precios congelados al facturar")}</span>`
			: p.order_adjustments
			? `<span class="fg-fact-pricing-locked">${icon("lock", "fg-icon-sm")} ${__("Precios del pedido (no editables)")}</span>`
			: (p.modes || [])
					.map(
						(m) =>
							`<button type="button" class="fg-fact-price-mode-btn ${common_mode === m.label ? "is-active" : ""}" data-mode="${
								m.code
							}" ${this._review_pricing_busy ? "disabled" : ""}>${frappe.utils.escape_html(price_mode_button_label(m))}</button>`
					)
					.join("");
		const t = p.totals || {};
		const adjustment_html =
			t.adjustment === null || t.adjustment === undefined
				? __("N/D")
				: `${t.adjustment > 0 ? "+" : ""}${money(t.adjustment)}`;
		const warnings = [];
		if ((p.missing_price_items || []).length) {
			warnings.push(
				__("Sin precio: {0}. Define un precio especial para poder facturar.", [
					frappe.utils.escape_html(p.missing_price_items.join(", ")),
				])
			);
		}
		if (p.order_adjustments) {
			warnings.push(
				__(
					"El pedido tiene impuestos o descuento global: sus precios no pueden modificarse desde Facturación sin una regla fiscal definida."
				)
			);
		}
		return `
			<div class="fg-fact-pricing">
				<div class="fg-fact-pricing-modes">
					<span class="fg-fact-pricing-label">${__("Precio general")}</span>
					<div class="fg-fact-pricing-mode-btns">${modes_html}</div>
				</div>
				<div class="fg-fact-pricing-summary">
					<div class="fg-fact-pricing-summary-item">
						<span>${__("Subtotal público")}</span><strong>${money(t.public_subtotal)}</strong>
					</div>
					<div class="fg-fact-pricing-summary-item">
						<span>${__("Ajuste comercial")}</span><strong>${adjustment_html}</strong>
					</div>
					<div class="fg-fact-pricing-summary-item fg-fact-pricing-summary-item--total">
						<span>${__("Total final")}</span><strong>${money(t.total)}</strong>
					</div>
				</div>
				${warnings.map((w) => `<div class="fg-fact-pricing-warning">${icon("triangle-alert", "fg-icon-sm")} ${w}</div>`).join("")}
			</div>
		`;
	}

	render_review_price_cells_html(row_name) {
		const line = this.review_pricing_line(row_name);
		const p = this._review_pricing;
		if (!line) {
			return `
				<span class="fg-fact-review-col-public" data-label="${__("Precio público")}">—</span>
				<span class="fg-fact-review-col-final" data-label="${__("Precio final")}">—</span>
				<span class="fg-fact-review-col-total" data-label="${__("Total")}">—</span>
			`;
		}
		const final_html = line.final_rate
			? `<strong>${money(line.final_rate)}</strong>`
			: `<strong class="fg-fact-price-missing">${__("SIN PRECIO")}</strong>`;
		const mode_html = line.price_mode
			? `<span class="fg-fact-price-mode-tag ${line.is_special ? "is-special" : ""}">${frappe.utils.escape_html(
					line.is_special ? __("PRECIO ESPECIAL") : line.price_mode
			  )}</span>`
			: "";
		const edit_html =
			p && !p.locked && !p.order_adjustments
				? `<button type="button" class="fg-fact-price-edit-btn" title="${__("Editar precio final")}" ${
						this._review_pricing_busy ? "disabled" : ""
				  }>${icon("pencil", "fg-icon-sm")} ${__("Editar")}</button>`
				: "";
		return `
			<span class="fg-fact-review-col-public" data-label="${__("Precio público")}">${
				line.public_rate ? money(line.public_rate) : `<span class="fg-fact-price-na">${__("SIN PRECIO")}</span>`
			}</span>
			<span class="fg-fact-review-col-final" data-label="${__("Precio final")}">
				<span class="fg-fact-price-final">${final_html}${mode_html}</span>
				${edit_html}
			</span>
			<span class="fg-fact-review-col-total" data-label="${__("Total")}">${
				line.amount === null || line.amount === undefined ? "—" : `<strong>${money(line.amount)}</strong>`
			}</span>
		`;
	}

	// Reemplaza solo la sección comercial y las 3 celdas de precio de cada
	// fila -- nunca el modal completo ni el contenedor con scroll.
	refresh_review_pricing(pricing) {
		if (pricing) this._review_pricing = pricing;
		const dialog = this._review_dialog;
		if (!dialog) return;
		const $wrap = dialog.fields_dict.review_html.$wrapper;
		$wrap.find(".fg-fact-pricing").replaceWith(this.render_review_pricing_section_html());
		$wrap.find(".fg-fact-review-row").each((_i, el) => {
			const $row = $(el);
			$row.find(".fg-fact-review-col-public, .fg-fact-review-col-final, .fg-fact-review-col-total").remove();
			$row.find(".fg-fact-review-col-uom").after(this.render_review_price_cells_html($row.data("row")));
		});
		this.refresh_review_primary_action();
	}

	set_review_pricing_busy(is_busy) {
		this._review_pricing_busy = !!is_busy;
		if (this._review_dialog) {
			this._review_dialog.fields_dict.review_html.$wrapper
				.find(".fg-fact-price-mode-btn, .fg-fact-price-edit-btn")
				.prop("disabled", !!is_busy);
		}
		this.refresh_review_primary_action();
	}

	// Descuento general. Sin replace_special, si hay precios especiales el
	// servidor NO modifica nada y responde requires_confirmation; solo tras
	// confirmar se repite con replace_special=1 (el servidor lo exige).
	apply_review_price_mode(price_mode, replace_special) {
		const pick_list_name = this._review_pick_list;
		if (!price_mode || !pick_list_name || this._review_pricing_busy) return;
		this.set_review_pricing_busy(true);
		this.call("apply_invoice_price_mode", {
			pick_list_name: pick_list_name,
			price_mode: price_mode,
			replace_special: replace_special ? 1 : 0,
		})
			.then((result) => {
				if (this._review_pick_list !== pick_list_name) return;
				if (result.requires_confirmation) {
					frappe.confirm(
						__("Este cambio reemplazará los precios especiales establecidos manualmente. ¿Deseas continuar?"),
						() => this.apply_review_price_mode(price_mode, true)
					);
					return;
				}
				this.refresh_review_pricing(result.pricing);
				if (result.changed) {
					frappe.show_alert({ message: __("Precios actualizados."), indicator: "green" }, 3);
				}
			})
			.catch(() => {})
			.finally(() => this.set_review_pricing_busy(false));
	}

	open_line_price_dialog(row_name) {
		const line = this.review_pricing_line(row_name);
		const pick_list_name = this._review_pick_list;
		const p = this._review_pricing;
		if (!line || !pick_list_name || !p || p.locked || p.order_adjustments) return;

		const price_dialog = new frappe.ui.Dialog({
			title: __("Precio especial"),
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "info_html",
					options: `
						<div class="fg-fact-price-dialog-info">
							<div><span>${__("Producto")}</span><strong>${frappe.utils.escape_html(
								line.item_name || line.item_code
							)}</strong></div>
							<div><span>${__("Precio público")}</span><strong>${
								line.public_rate ? money(line.public_rate) : __("SIN PRECIO")
							}</strong></div>
							<div><span>${__("Precio actual")}</span><strong>${
								line.final_rate ? money(line.final_rate) : __("SIN PRECIO")
							}</strong></div>
						</div>
					`,
				},
				{ fieldtype: "Currency", fieldname: "rate", label: __("Nuevo precio especial"), reqd: 1 },
			],
			primary_action_label: __("GUARDAR"),
			primary_action: (values) => {
				if (!(flt(values.rate) > 0)) {
					frappe.msgprint(__("El precio debe ser mayor que cero."));
					return;
				}
				price_dialog.disable_primary_action();
				this.set_review_pricing_busy(true);
				this.call("set_invoice_line_price", {
					pick_list_name: pick_list_name,
					pick_list_item: row_name,
					rate: values.rate,
				})
					.then((result) => {
						price_dialog.hide();
						if (this._review_pick_list !== pick_list_name) return;
						this.refresh_review_pricing(result.pricing);
					})
					.catch(() => price_dialog.enable_primary_action())
					.finally(() => this.set_review_pricing_busy(false));
			},
			secondary_action_label: __("CANCELAR"),
			secondary_action: () => price_dialog.hide(),
		});
		price_dialog.$wrapper.addClass("fg-fact-price-dialog");
		price_dialog.show();
		if (line.final_rate) price_dialog.set_value("rate", line.final_rate);
	}

	render_review_item_row(item, idx, is_readonly) {
		const checked = !!cint(item.checked);
		const shortage_qty_html = this._review_detail && this._review_detail.authorized_with_shortage
			? `<span class="fg-fact-review-shortage-qty">
					<span>${__("Pedido")}: ${format_qty(item.ordered_qty)}</span>
					<span>${__("Alistado")}: ${format_qty(item.picked_qty)}</span>
					<span>${__("Pendiente")}: ${format_qty(item.pending_qty)}</span>
				</span>`
			: "";
		return `
			<div class="fg-fact-review-row ${checked ? "is-checked" : ""}" data-row="${frappe.utils.escape_html(item.row_name)}"${
				item.group ? ` data-group="${frappe.utils.escape_html(item.group)}"` : ""
			}>
				<span class="fg-fact-review-col-idx">${idx}</span>
				<span class="fg-fact-review-col-product">
					<label class="fg-fact-review-checkbox-wrap">
						<input type="checkbox" class="fg-fact-review-checkbox" ${checked ? "checked" : ""} ${
			is_readonly ? "disabled" : ""
		}>
					</label>
					<span class="fg-fact-review-item-name">${frappe.utils.escape_html(item.item_name || item.item_code)}</span>
				</span>
				<span class="fg-fact-review-col-code" data-label="${__("Código")}">${frappe.utils.escape_html(item.item_code)}</span>
				<span class="fg-fact-review-col-qty" data-label="${__("Cantidad")}">${format_qty(item.qty)}${shortage_qty_html}</span>
				<span class="fg-fact-review-col-uom" data-label="${__("Unidad")}">${frappe.utils.escape_html(item.uom || "—")}</span>
				${this.render_review_price_cells_html(item.row_name)}
				<span class="fg-fact-review-col-status" data-label="${__("Estado")}">
					<span class="fg-fact-review-status-badge ${checked ? "is-revisado" : "is-pendiente"}">
						${checked ? icon("check", "fg-icon-sm") : icon("circle", "fg-icon-sm")}
						${checked ? __("Revisado") : __("Pendiente")}
					</span>
					<span class="fg-fact-review-item-feedback"></span>
				</span>
			</div>
		`;
	}

	bind_review_dialog_events() {
		const dialog = this._review_dialog;
		if (!dialog) return;
		const $wrap = dialog.fields_dict.review_html.$wrapper;

		// Delegated -- rows are replaced individually (never the whole list)
		// on each toggle, so this single binding survives every update.
		$wrap.off("change", ".fg-fact-review-checkbox").on("change", ".fg-fact-review-checkbox", (e) => {
			const $checkbox = $(e.currentTarget);
			const $row = $checkbox.closest(".fg-fact-review-row");
			const row_name = $row.data("row");
			this.toggle_review_item(row_name, $checkbox.is(":checked"));
		});

		// Commit 25.25 -- precios. Delegados sobre el wrapper: las celdas se
		// reemplazan en sitio (refresh_review_pricing()) y siguen funcionando.
		$wrap.off("click", ".fg-fact-price-mode-btn").on("click", ".fg-fact-price-mode-btn", (e) => {
			this.apply_review_price_mode($(e.currentTarget).data("mode"));
		});
		$wrap.off("click", ".fg-fact-price-edit-btn").on("click", ".fg-fact-price-edit-btn", (e) => {
			this.open_line_price_dialog($(e.currentTarget).closest(".fg-fact-review-row").data("row"));
		});

		$wrap.off("click", ".fg-fact-review-copy-btn").on("click", ".fg-fact-review-copy-btn", () => {
			frappe.utils.copy_to_clipboard(this._review_detail.pick_list);
		});

		// Ajuste numeración por empresa -- dialog state only; sent with
		// mark_as_invoiced(). Nothing is saved and no number is consumed here.
		$wrap.off("change", ".fg-fact-review-issuer").on("change", ".fg-fact-review-issuer", (e) => {
			this._review_issuer = $(e.currentTarget).val() || null;
			this.refresh_review_primary_action();
		});

		// Forma de pago y vencimiento -- delegados: la sección se reemplaza
		// en sitio (refresh_review_payment()) y siguen funcionando.
		$wrap.off("click", ".fg-fact-payment-method").on("click", ".fg-fact-payment-method", (e) => {
			const method = $(e.currentTarget).data("method");
			const d = this._review_detail;
			if (!d || !method) return;
			// Cada forma de pago propone su plazo (Contado/Efectivo/
			// Transferencia: mismo día; Crédito: 30 días); editable después.
			const days = cint((d.payment_suggested_days || {})[method]);
			this.save_review_payment_terms(method, add_days_iso(d.invoice_billing_date, days));
		});
		$wrap.off("click", ".fg-fact-payment-quick").on("click", ".fg-fact-payment-quick", (e) => {
			const d = this._review_detail;
			if (!d || !this._review_payment_method) return;
			const days = cint($(e.currentTarget).data("days"));
			this.save_review_payment_terms(this._review_payment_method, add_days_iso(d.invoice_billing_date, days));
		});
		$wrap.off("change", ".fg-fact-payment-due-input").on("change", ".fg-fact-payment-due-input", (e) => {
			const d = this._review_detail;
			const value = $(e.currentTarget).val();
			if (!d || !this._review_payment_method) return;
			const days = value ? payment_due_days(d.invoice_billing_date, value) : null;
			if (days === null || days < 0 || days > cint(d.max_due_days)) {
				frappe.msgprint(
					days !== null && days < 0
						? __("La fecha de vencimiento no puede ser anterior a la fecha de facturación ({0}).", [
								format_date_co(d.invoice_billing_date),
						  ])
						: __("Selecciona una fecha de vencimiento válida (máximo {0} días).", [d.max_due_days])
				);
				$(e.currentTarget).val(this._review_due_date || "");
				return;
			}
			this.save_review_payment_terms(this._review_payment_method, value);
		});
	}

	// =====================================================================
	// Forma de pago y vencimiento (Revisar pedido). Obligatorios para
	// CONFIRMAR FACTURACIÓN en un pedido nuevo. Cada cambio se guarda de
	// inmediato (set_invoice_payment_terms()) para conservarse al cerrar y
	// reabrir; el servidor valida opciones y fechas. Informativos: nunca
	// registran pagos ni tocan Cartera, y no consumen número de factura.
	// Fechas siempre AAAA-MM-DD desde el servidor (zona horaria del sitio).
	// =====================================================================
	render_review_payment_html() {
		const d = this._review_detail;
		if (!d) return "";
		const method = this._review_payment_method;
		const due = this._review_due_date;
		const billing = d.invoice_billing_date;
		const days = due ? payment_due_days(billing, due) : null;

		if (!d.payment_terms_editable) {
			// Facturado: solo lectura. Un histórico sin forma de pago lo dice
			// tal cual -- nunca se le asigna una.
			const body = method
				? `${this.render_review_payment_summary_html(method, due, days)}`
				: `<div class="fg-fact-payment-empty">${__("Sin forma de pago registrada (pedido facturado antes de esta función).")}</div>`;
			return `
				<div class="fg-fact-payment is-readonly">
					<div class="fg-fact-payment-head">
						<span class="fg-fact-payment-title">${icon("wallet", "fg-icon-sm")} ${__("Forma de pago y vencimiento")}</span>
						<span class="fg-fact-payment-lock">${icon("lock", "fg-icon-sm")} ${__("Fijado al facturar")}</span>
					</div>
					${body}
				</div>
			`;
		}

		const busy = this._review_payment_saving;
		const methods_html = (d.payment_methods || [])
			.map((m) => {
				const selected = m === method;
				return `<button type="button" class="fg-fact-payment-method ${selected ? "is-selected" : ""}" data-method="${frappe.utils.escape_html(
					m
				)}" role="radio" aria-checked="${selected ? "true" : "false"}" ${busy ? "disabled" : ""}>
						${icon(PAYMENT_METHOD_ICONS[m] || "wallet")}
						<span>${__(m)}</span>
					</button>`;
			})
			.join("");
		const quick_html = (d.due_quick_days || [])
			.map((n) => {
				const active = method && days === n;
				return `<button type="button" class="fg-fact-payment-quick ${active ? "is-active" : ""}" data-days="${n}" ${
					!method || busy ? "disabled" : ""
				}>${n === 0 ? __("Hoy") : __("{0} días", [n])}</button>`;
			})
			.join("");
		const max_date = add_days_iso(billing, cint(d.max_due_days));
		const status_html = busy
			? `${icon("loader-circle", "fg-icon-sm fg-spin")} ${__("Guardando...")}`
			: method && due
			? `${icon("circle-check", "fg-icon-sm")} ${__("Forma de pago seleccionada:")} <strong>${frappe.utils.escape_html(__(method))}</strong>`
			: `${icon("info", "fg-icon-sm")} ${__("Selecciona la forma de pago para poder confirmar la facturación.")}`;

		return `
			<div class="fg-fact-payment ${method ? "" : "is-missing"}">
				<div class="fg-fact-payment-head">
					<span class="fg-fact-payment-title">${icon("wallet", "fg-icon-sm")} ${__("Forma de pago")}</span>
					<span class="fg-fact-payment-required">${__("Obligatorio")}</span>
				</div>
				<div class="fg-fact-payment-methods" role="radiogroup" aria-label="${__("Forma de pago")}">${methods_html}</div>
				<div class="fg-fact-payment-status ${method && due && !busy ? "is-ok" : ""}">${status_html}</div>

				<div class="fg-fact-payment-due">
					<div class="fg-fact-payment-title">${icon("calendar-days", "fg-icon-sm")} ${__("Fecha de vencimiento")}</div>
					<div class="fg-fact-payment-billing">${__("Fecha de facturación:")} <strong>${format_date_co(billing)}</strong></div>
					<div class="fg-fact-payment-quick-row">${quick_html}</div>
					<label class="fg-fact-payment-custom">
						<span>${__("Seleccionar fecha personalizada")}</span>
						<input type="date" class="fg-fact-payment-due-input" value="${due || ""}" min="${billing}" max="${max_date}" ${
			!method || busy ? "disabled" : ""
		}>
					</label>
				</div>

				${method && due ? this.render_review_payment_summary_html(method, due, days) : ""}
			</div>
		`;
	}

	render_review_payment_summary_html(method, due, days) {
		const term = days === null ? "—" : days === 0 ? __("Mismo día") : days === 1 ? __("1 día") : __("{0} días", [days]);
		return `
			<div class="fg-fact-payment-summary">
				<div class="fg-fact-payment-summary-title">${__("Resumen de facturación")}</div>
				<div class="fg-fact-payment-summary-row"><span>${__("Forma de pago")}</span><strong>${frappe.utils.escape_html(
					__(method || "—")
				)}</strong></div>
				<div class="fg-fact-payment-summary-row"><span>${__("Vencimiento")}</span><strong>${
					due ? format_date_co(due) : "—"
				}</strong></div>
				<div class="fg-fact-payment-summary-row"><span>${__("Plazo")}</span><strong>${term}</strong></div>
			</div>
		`;
	}

	refresh_review_payment() {
		const dialog = this._review_dialog;
		if (!dialog) return;
		dialog.fields_dict.review_html.$wrapper.find(".fg-fact-payment").replaceWith(this.render_review_payment_html());
		this.refresh_review_primary_action();
	}

	// Optimista con reversión: la UI muestra la elección mientras se guarda
	// (controles deshabilitados -- un solo request en vuelo); si el servidor
	// rechaza, vuelve a lo último guardado. CONFIRMAR queda deshabilitado
	// mientras tanto, así que nunca se factura con un valor sin persistir.
	save_review_payment_terms(method, due_date) {
		const d = this._review_detail;
		if (!d || !d.payment_terms_editable || this._review_payment_saving) return;
		if (method === this._review_payment_method && due_date === this._review_due_date) return;
		const pick_list_name = this._review_pick_list;
		const previous = { method: this._review_payment_method, due: this._review_due_date };

		this._review_payment_method = method;
		this._review_due_date = due_date;
		this._review_payment_saving = true;
		this.refresh_review_payment();

		this.call("set_invoice_payment_terms", {
			pick_list_name: pick_list_name,
			payment_method: method,
			due_date: due_date,
		})
			.then((result) => {
				if (this._review_pick_list !== pick_list_name || !this._review_detail) return;
				this._review_payment_method = result.fg_invoice_payment_method;
				this._review_due_date = result.fg_invoice_due_date;
				this._review_detail.invoice_billing_date = result.invoice_billing_date;
				this._review_detail.fg_invoice_payment_method = result.fg_invoice_payment_method;
				this._review_detail.fg_invoice_due_date = result.fg_invoice_due_date;
			})
			.catch(() => {
				if (this._review_pick_list !== pick_list_name) return;
				this._review_payment_method = previous.method;
				this._review_due_date = previous.due;
			})
			.finally(() => {
				if (this._review_pick_list !== pick_list_name) return;
				this._review_payment_saving = false;
				this.refresh_review_payment();
			});
	}

	// One row, one immediate server call -- "guardado inmediato" per the
	// brief, no separate save button. A per-row in-flight guard (never a
	// page-wide one) blocks a second toggle on the SAME row while its own
	// request is out, so a fast double-click can't race two writes against
	// each other; other rows stay fully interactive meanwhile. Only the
	// touched row + the summary/progress widgets are patched in place --
	// the modal is never fully re-rendered on a toggle.
	toggle_review_item(row_name, checked) {
		if (!row_name || this._review_saving_rows.has(row_name)) return;
		const pick_list_name = this._review_pick_list;
		const dialog = this._review_dialog;
		if (!dialog) return;

		this._review_saving_rows.add(row_name);
		const $row = dialog.fields_dict.review_html.$wrapper.find(
			`.fg-fact-review-row[data-row="${frappe.utils.escape_html(row_name)}"]`
		);
		$row.find(".fg-fact-review-checkbox").prop("disabled", true);
		$row.find(".fg-fact-review-item-feedback").html(icon("loader-circle", "fg-icon-sm fg-spin"));

		const line = (this._review_lines || []).find((i) => i.row_name === row_name);
		const request = line && line.group
			? this.call("set_invoicing_group_checked", { pick_list: pick_list_name, group: line.group, checked: checked ? 1 : 0 })
			: this.call("set_invoicing_item_checked", { pick_list: pick_list_name, pick_list_item: row_name, checked: checked ? 1 : 0 });
		request
			.then((result) => {
				if (this._review_pick_list !== pick_list_name || !this._review_detail) return;
				const names = result.row_names || [row_name];
				for (const i of this._review_detail.items || []) if (names.includes(i.row_name)) i.checked = result.checked;
				if (line) line.checked = result.checked;
				this._review_detail.checked_items = result.checked_items;
				this._review_detail.total_items = result.total_items;

				const is_checked = !!result.checked;
				$row.toggleClass("is-checked", is_checked);
				$row.find(".fg-fact-review-checkbox").prop("checked", is_checked).prop("disabled", false);
				$row
					.find(".fg-fact-review-status-badge")
					.toggleClass("is-revisado", is_checked)
					.toggleClass("is-pendiente", !is_checked)
					.html(
						`${is_checked ? icon("check", "fg-icon-sm") : icon("circle", "fg-icon-sm")} ${
							is_checked ? __("Revisado") : __("Pendiente")
						}`
					);
				$row.find(".fg-fact-review-item-feedback").html(`${icon("check", "fg-icon-sm")} ${__("Guardado")}`);
				setTimeout(() => {
					$row.find(".fg-fact-review-item-feedback").fadeOut(200, function () {
						$(this).html("").show();
					});
				}, 1200);

				this.refresh_review_progress();
			})
			.catch(() => {
				// The server already showed the real error via frappe.call()'s
				// own default error dialog -- revert the checkbox to its last
				// known-good state rather than trusting the failed click.
				const item = (this._review_lines || []).find((i) => i.row_name === row_name);
				$row
					.find(".fg-fact-review-checkbox")
					.prop("checked", !!(item && item.checked))
					.prop("disabled", false);
				$row.find(".fg-fact-review-item-feedback").html("");
			})
			.finally(() => {
				this._review_saving_rows.delete(row_name);
			});
	}

	// Patches the progress card, the "Progreso" summary card and the
	// primary action's enabled state -- never a full modal re-render, per
	// the brief's own "NO recargar todo el modal si no es necesario".
	refresh_review_progress() {
		const dialog = this._review_dialog;
		const d = this._review_detail;
		if (!dialog || !d) return;
		const pct = review_progress_pct(d);
		const $wrap = dialog.fields_dict.review_html.$wrapper;

		$wrap
			.find(".fg-fact-review-progress-count")
			.text(`${d.checked_items} ${__("de")} ${d.total_items} ${__("productos revisados")}`);
		$wrap.find(".fg-fact-review-progress-fill").css("width", `${pct}%`);
		$wrap.find(".fg-fact-review-progress-pct").text(`${format_qty(pct)}%`);
		$wrap.find(".fg-fact-review-progress-card").toggleClass("is-complete", pct >= 100);

		$wrap.find(".fg-fact-review-summary-value--progress").text(`${format_qty(pct)}%`);
		$wrap
			.find(".fg-fact-review-summary-unit--progress")
			.text(`${d.checked_items} ${__("de")} ${d.total_items} ${__("revisados")}`);
		$wrap.find(".fg-fact-review-summary-card--progress").toggleClass("is-complete", pct >= 100);

		this.refresh_review_primary_action();
	}

	// Ajuste numeración por empresa -- the issuer is chosen HERE, before
	// CONFIRMAR FACTURACIÓN: mark_as_invoiced() receives it and assigns the
	// invoice number from that issuer's series in the same transaction.
	// Choosing it only updates this dialog's state (nothing is saved, no
	// number is consumed); once the Pick List is Facturado it is read-only.
	render_review_issuer_html(d, is_facturado) {
		if (is_facturado || d.fg_invoice_number) {
			return `${frappe.utils.escape_html(d.fg_invoice_issuer ? invoice_issuer_label(d.fg_invoice_issuer) : "—")}${
				d.fg_invoice_number ? ` · ${__("FACTURA No.")} <strong>${frappe.utils.escape_html(String(invoice_number_text(d)))}</strong>` : ""
			}`;
		}
		const current = this._review_issuer || "";
		const options = [`<option value="" ${current ? "" : "selected"}>${__("Selecciona...")}</option>`]
			.concat(
				INVOICE_ISSUERS.map(
					(issuer) =>
						`<option value="${issuer}" ${issuer === current ? "selected" : ""}>${invoice_issuer_label(issuer)}</option>`
				)
			)
			.join("");
		return `<select class="fg-fact-review-issuer">${options}</select>`;
	}

	// Server-side is the real gate (mark_as_invoiced() throws
	// ChecklistIncompleteError otherwise) -- this only mirrors that in the
	// UI so the user isn't told "listo" until it actually is.
	refresh_review_primary_action() {
		const dialog = this._review_dialog;
		const d = this._review_detail;
		if (!dialog || !d) return;
		// Commit 25.25 -- también exige precio final en todas las líneas
		// (mark_as_invoiced() lo re-valida en el servidor).
		const p = this._review_pricing;
		const prices_ok = !!p && !(p.missing_price_items || []).length && !this._review_pricing_busy;
		const complete =
			d.total_items > 0 &&
			d.checked_items === d.total_items &&
			d.fg_invoicing_status !== "Facturado" &&
			prices_ok &&
			!!this._review_issuer &&
			!!this._review_payment_method &&
			!!this._review_due_date &&
			!this._review_payment_saving;
		if (complete) {
			dialog.enable_primary_action();
		} else {
			dialog.disable_primary_action();
		}
	}

	confirm_facturacion_from_dialog() {
		const d = this._review_detail;
		if (!d || d.total_items === 0 || d.checked_items !== d.total_items || d.fg_invoicing_status === "Facturado") {
			return;
		}
		if (!this._review_issuer) {
			frappe.msgprint(__("Selecciona la empresa emisora de la factura."));
			return;
		}
		if (!this._review_payment_method || !this._review_due_date) {
			frappe.msgprint(__("Selecciona la forma de pago y la fecha de vencimiento de la factura."));
			return;
		}
		if (this._review_payment_saving) return;
		this.submit_mark_as_invoiced(this._review_pick_list, this._review_issuer);
	}

	// The one write that actually flips fg_invoicing_status -- pick_list_name
	// only, nothing else. On success: closes the review modal, patches the
	// matching card to ✓ FACTURADO in place (no full reload/flicker),
	// refreshes the KPI/tab counts from the server, and shows the exact
	// toast text the brief asks for. Stays on this Page throughout -- no
	// Sales Invoice form, no Desk contable.
	submit_mark_as_invoiced(pick_list_name, issuer) {
		if (this.busy) return;
		this.set_busy(true);
		if (this._review_dialog) this._review_dialog.disable_primary_action();

		this.call("mark_as_invoiced", {
			pick_list_name: pick_list_name,
			issuer: issuer,
			payment_method: this._review_payment_method,
			due_date: this._review_due_date,
		})
			.then((result) => {
				if (this._review_dialog) this._review_dialog.hide();

				const row = this.rows.find((r) => r.name === pick_list_name);
				if (row) {
					row.fg_invoicing_status = result.fg_invoicing_status;
					row.fg_invoiced_on = result.fg_invoiced_on;
					row.fg_invoiced_by = result.fg_invoiced_by;
					row.fg_invoiced_by_fullname = result.fg_invoiced_by_fullname;
					row.fg_invoice_issuer = result.fg_invoice_issuer;
					row.fg_invoice_number = result.fg_invoice_number;
					row.fg_invoice_number_display = result.fg_invoice_number_display;
					this.$body
						.find(`.fg-fact-queue-card[data-name="${frappe.utils.escape_html(pick_list_name)}"]`)
						.replaceWith(this.render_queue_card(row));
				}
				frappe.show_alert(
					{
						message:
							"✓ " +
							__("Pedido marcado como facturado correctamente.") +
							(result.fg_invoice_number ? " " + __("Factura No. {0}", [invoice_number_text(result)]) : ""),
						indicator: "green",
					},
					5
				);
				return this.refresh_summary();
			})
			.catch(() => {
				// The server already showed the real error via frappe.call()'s
				// own default error dialog (including "Debes revisar todos los
				// productos..." if the checklist somehow wasn't complete, and
				// "Este pedido ya fue marcado como facturado." for the
				// idempotent double-confirm case) -- nothing here assumes the
				// write succeeded.
				if (this._review_dialog) this.refresh_review_primary_action();
			})
			.finally(() => this.set_busy(false));
	}

	// =====================================================================
	// Commit 25.13 -- Revisar cotización (Facturación). Same "HTML field
	// dialog, content rendered server-response-driven, no full-modal
	// re-render on a small action" convention as open_review_dialog()/
	// render_review_dialog_body() above, applied to
	// get_quotation_billing_detail()'s own response instead of
	// get_invoicing_detail()'s.
	// =====================================================================
	// Commit 25.13.1 -- full visual rewrite of this dialog. Root cause of
	// the broken layout (giant icons, table rendered as running text,
	// DEVOLVER A VENDEDORA oversized, huge empty gaps): EVERY rule this
	// dialog's content relied on was written as `.fg-facturacion .fg-fact-
	// billing-*` in facturacion.css -- but `frappe.ui.Dialog` renders its
	// modal OUTSIDE `.fg-facturacion` (appended straight to `<body>`,
	// exactly like the sibling "Revisar pedido" dialog's own long-standing
	// comment already documents in facturacion.css) so NONE of that CSS
	// ever matched anything in here, `.fg-icon` sizing included -- the
	// dialog rendered as fully unstyled Bootstrap defaults. Every class
	// used below is now styled under `.fg-fact-billing-review-dialog`
	// (this dialog's own `$wrapper` class) in facturacion.css -- see that
	// file's own matching comment for the full audit.
	//
	// "DEVOLVER A VENDEDORA" is now added via the native
	// `dialog.add_custom_action()` (confirmed by reading frappe/public/js/
	// frappe/ui/dialog.js directly: it appends into the SAME `.modal-
	// footer` as the framework's own CERRAR/APROBAR buttons, `.custom-
	// actions` alongside `.standard-actions`) -- never injected into the
	// modal BODY as a giant standalone element, this fix's own first
	// draft's mistake.
	open_billing_review_dialog(name) {
		if (!name) return;

		this._billing_review_quotation = name;
		this._billing_review_detail = null;
		this._billing_review_selected_mode = null;
		this._billing_review_applying = false;

		const dialog = new frappe.ui.Dialog({
			title: __("Revisar cotización"),
			size: "large",
			fields: [{ fieldtype: "HTML", fieldname: "billing_review_html" }],
			primary_action_label: __("Aprobar"),
			primary_action: () => this.confirm_approve_from_dialog(),
			secondary_action_label: __("Cerrar"),
			secondary_action: () => dialog.hide(),
		});
		dialog.$wrapper.addClass("fg-fact-billing-review-dialog");
		dress_dialog_button(dialog.get_primary_btn(), "check");
		dialog.add_custom_action(
			__("Devolver a vendedora"),
			// Commit 25.14 -- reads `this._billing_review_quotation`, NEVER
			// the closure-captured `name` parameter: apply_billing_price_
			// mode() re-points that to a NEW (amended) document name after
			// a successful price adjustment, and DEVOLVER must always act
			// on whatever is CURRENTLY open in this dialog, not the
			// original, possibly already-cancelled one.
			() => this.open_return_quotation_dialog(this._billing_review_quotation),
			"fg-fact-billing-return-btn"
		);
		dress_dialog_button(dialog.$wrapper.find(".fg-fact-billing-return-btn"), "corner-up-left");
		dialog.fields_dict.billing_review_html.$wrapper.html(
			`<div class="fg-fact-review-loading">${__("Cargando...")}</div>`
		);
		dialog.show();
		this._billing_review_dialog = dialog;

		this.call_cotizaciones("get_quotation_billing_detail", { name: name })
			.then((detail) => {
				if (this._billing_review_quotation !== name) return; // dialog closed/reopened meanwhile
				this._billing_review_detail = detail;
				// Section 3 -- detected FROM the actual rate/reference_rate on
				// each line, never simply trusted from `fg_billing_price_mode`
				// alone (that field can be stale/blank for a historical
				// Quotation never adjusted through this mechanism) -- opening
				// the dialog NEVER changes a single price, only reads.
				this._billing_review_selected_mode = this.detect_billing_price_mode(detail);
				this.render_billing_review_dialog_body();
			})
			.catch(() => dialog.hide());
	}

	// Header (#COTIZACION-N + Cliente/Asesora/Fecha/Total mini-cards),
	// Disponibilidad ERP banner, price-list note, then the product table
	// -- section 7/8's own explicit column list. "Disponibilidad ERP" is
	// spelled out exactly that way everywhere (never "física") -- this is
	// informational-only, never a substitute for Bodega's later physical
	// check. Desktop renders `.fg-fact-billing-review-table` as a real
	// grid; the SAME row markup collapses to a stacked card at <=860px
	// via `facturacion.css`'s own media query (`data-label` attributes
	// below feed that, same technique the sibling review dialog's own
	// `.fg-fact-review-row` already established) -- one render, no
	// separate mobile branch here.
	render_billing_review_dialog_body() {
		const dialog = this._billing_review_dialog;
		const d = this._billing_review_detail;
		if (!dialog || !d) return;

		const customer_label = frappe.utils.escape_html(d.customer_name || d.customer || __("Sin cliente"));
		const asesora_label = frappe.utils.escape_html(d.owner_fullname || d.owner || "—");
		const total_label = frappe.format(d.grand_total, { fieldtype: "Currency" });
		const price_list_label = frappe.utils.escape_html((d.items && d.items[0] && d.items[0].price_list) || "—");
		// Commit 25.22, section 9 -- classification of the Customer behind
		// this Cotización, in the same header as "Cliente". Never modifies
		// pricing/billing review -- display only, exactly like every other
		// info_card in this array.
		const company_type_value =
			render_company_type_badge(d.fg_customer_company_type) +
			(d.fg_customer_company_type
				? ""
				: `<div class="fg-fact-billing-review-company-type-warning">${__(
						"Este cliente no tiene Empresa / Tipo de facturación definido. Actualízalo en Gestión de Clientes antes de facturar."
				  )}</div>`);

		const info_cards = [
			{ label: __("Cliente"), value: customer_label },
			{ label: __("Empresa / Tipo"), value: company_type_value },
			{ label: __("Asesora"), value: asesora_label },
			{ label: __("Fecha"), value: frappe.datetime.str_to_user(d.transaction_date) },
			{ label: __("Total"), value: total_label },
		]
			.map(
				(c) => `
					<div class="fg-fact-billing-review-info-card">
						<div class="fg-fact-billing-review-info-label">${c.label}</div>
						<div class="fg-fact-billing-review-info-value">${c.value}</div>
					</div>
				`
			)
			.join("");

		const selected_mode = this._billing_review_selected_mode;
		const rows_html = (d.items || []).map((item) => this.render_billing_review_row(item, selected_mode)).join("");

		dialog.fields_dict.billing_review_html.$wrapper.html(`
			<div class="fg-fact-billing-review-id">#${frappe.utils.escape_html(d.name)}</div>
			<div class="fg-fact-billing-review-info-grid">${info_cards}</div>
			<div class="fg-fact-billing-review-note">
				<strong>${__("Disponibilidad ERP")}</strong>
				<span>${__("Información de referencia. No reemplaza la validación física posterior de Bodega.")}</span>
			</div>
			<div class="fg-fact-billing-review-pricelist">
				${__("Lista de precios de referencia")}: <strong>${price_list_label}</strong>
			</div>
			${this.render_billing_price_mode_section(d, selected_mode)}
			<div class="fg-fact-billing-review-table">
				<div class="fg-fact-billing-review-thead">
					<span>${__("Producto")}</span>
					<span>${__("Cant.")}</span>
					<span>${__("Base")}</span>
					<span>${__("Actual")}</span>
					<span>${__("Ajustado")}</span>
					<span>${__("Dif. vs base")}</span>
					<span>${__("Disponibilidad ERP")}</span>
				</div>
				<div class="fg-fact-billing-review-tbody">${rows_html}</div>
			</div>
		`);

		dialog.$wrapper.find(".fg-fact-billing-pricemode-btn").on("click", (e) => {
			this.select_billing_price_mode($(e.currentTarget).data("mode"));
		});
		dialog.$wrapper.find(".fg-fact-billing-apply-price-btn").on("click", () => {
			this.apply_billing_price_mode();
		});
	}

	// Hotfix 25.20.4 -- THE enable/disable rule for "APLICAR PRECIOS", in
	// one place. Reads the SERVER's own per-mode answer
	// (`price_mode_changes`, computed by has_price_mode_changes() in
	// api/cotizaciones.py from the persisted rate/price_list_rate/
	// discount_percentage of every line) -- never re-derived from this
	// file's own preview multipliers, and never from the
	// `fg_billing_price_mode` audit label, which can disagree with the
	// rates and must never win over them.
	//
	// Returns false (button disabled) ONLY for the three cases the brief
	// allows: a call is already in flight (section 11), the Quotation is
	// not eligible by state/permission (`can_apply_price_mode`, the same
	// "submitted + Pendiente de Facturación" apply_quotation_price_mode()
	// re-validates server-side regardless), or applying the selected mode
	// would not change a single persisted price. `price_mode_changes`
	// missing entirely (an older cached payload) falls back to "enabled
	// whenever a mode is selected" -- the pre-hotfix behaviour, never a
	// silently dead button.
	can_apply_billing_price_mode(d, selected_mode) {
		if (!d || !selected_mode) return false;
		if (this._billing_review_applying) return false;
		if (d.can_apply_price_mode === false) return false;
		if (!d.price_mode_changes) return true;
		return !!d.price_mode_changes[selected_mode];
	}

	// Commit 25.14 -- "PRECIOS AJUSTADOS" segmented control + live preview
	// summary. Purely a render helper (called from render_billing_review_
	// dialog_body() above) -- no state of its own, no server call.
	// "Precio personalizado / sin ajustar" (section 3's own exact wording)
	// shows whenever `selected_mode` is null -- either nothing matched on
	// open (detect_billing_price_mode()) or nothing has been explicitly
	// clicked yet; APLICAR PRECIOS stays disabled in that state (never
	// lets a click apply "nothing").
	// Hotfix 25.20.4 -- the button is no longer enabled merely because a
	// mode is selected: can_apply_billing_price_mode() above decides, and
	// whenever it says no BECAUSE the prices already match the selected
	// mode, the preview line says so explicitly ("Los precios ya
	// corresponden a esta modalidad.") -- a disabled button with no reason
	// next to it is exactly what made this bug unreadable in the first
	// place.
	render_billing_price_mode_section(d, selected_mode) {
		const can_apply = this.can_apply_billing_price_mode(d, selected_mode);
		const applying = !!this._billing_review_applying;
		const options = [
			{ mode: "FULL", label: __("Precio completo") },
			{ mode: "DISCOUNT_10", label: __("-10%") },
			{ mode: "DISCOUNT_15", label: __("-15%") },
			{ mode: "DISCOUNT_20", label: __("-20%") },
			{ mode: "DISCOUNT_25", label: __("-25%") },
		]
			.map(
				(o) => `
					<button type="button" class="fg-fact-billing-pricemode-btn ${
						selected_mode === o.mode ? "is-active" : ""
					}" data-mode="${o.mode}" ${applying ? "disabled" : ""}>
						${o.label}
					</button>
				`
			)
			.join("");

		const items_with_reference = (d.items || []).filter((item) => item.reference_rate != null);
		const state_html = selected_mode
			? (() => {
					const multiplier = PRICE_MODE_MULTIPLIERS[selected_mode];
					const preview_subtotal = items_with_reference.reduce(
						(sum, item) => sum + flt(item.reference_rate) * multiplier * flt(item.qty),
						0
					);
					// Only "ya aplicado" explains a disabled button here;
					// an ineligible Quotation or an in-flight call are both
					// already obvious from the rest of the dialog.
					const already_applied =
						!can_apply && !applying && d.can_apply_price_mode !== false && !!d.price_mode_changes;
					const reason_html = already_applied
						? `<span class="fg-fact-billing-review-pricemode-applied">${__(
								"Los precios ya corresponden a esta modalidad."
						  )}</span>`
						: "";
					return `
						<div class="fg-fact-billing-review-pricemode-preview">
							<span>${__("Subtotal estimado")}: <strong>${frappe.format(preview_subtotal, {
						fieldtype: "Currency",
					})}</strong></span>
							<span class="fg-fact-billing-review-pricemode-note">${__("Impuestos se recalculan al aplicar.")}</span>
							${reason_html}
						</div>
					`;
			  })()
			: `<div class="fg-fact-billing-review-pricemode-custom">${__("Precio personalizado / sin ajustar")}</div>`;

		return `
			<div class="fg-fact-billing-review-pricemode">
				<div class="fg-fact-billing-review-pricemode-title">${__("Precios ajustados")}</div>
				<div class="fg-fact-billing-review-pricemode-row">
					<div class="fg-fact-billing-review-pricemode-options">${options}</div>
					<button type="button" class="fg-btn fg-btn--solid-primary fg-fact-billing-apply-price-btn" ${
						can_apply ? "" : "disabled"
					}>
						${icon("tag", "fg-icon-sm")} ${applying ? __("APLICANDO...") : __("APLICAR PRECIOS")}
					</button>
				</div>
				${state_html}
			</div>
		`;
	}

	// Selecting a mode is a pure client-side preview (section 4's own
	// "no persistir todavía solo por cambiar visualmente el selector") --
	// re-renders the SAME already-fetched detail with a new
	// `selected_mode`, never a server round-trip. `apply_billing_price_
	// mode()` (below) is the only path that ever calls the server.
	select_billing_price_mode(mode) {
		if (!this._billing_review_detail) return;
		this._billing_review_selected_mode = mode;
		this.render_billing_review_dialog_body();
	}

	// Section 3 -- "si la cotización coincide con [modo] -> seleccionar
	// [modo]; si no coincide con ninguno -> personalizado". Compares every
	// line's own already-quoted `rate` against `reference_rate *
	// multiplier` for each of the 5 modes, in order -- ONLY a Quotation
	// where every priced line matches the SAME mode counts as that mode; a
	// mix, or nothing with a reference price at all, is "personalizado"
	// (null). Never trusts the persisted `fg_billing_price_mode` alone --
	// that field can be blank/stale for a historical Quotation this
	// mechanism never touched.
	detect_billing_price_mode(detail) {
		const items = (detail.items || []).filter((item) => item.reference_rate != null);
		if (!items.length) return null;
		for (const mode of ["FULL", "DISCOUNT_10", "DISCOUNT_15", "DISCOUNT_20", "DISCOUNT_25"]) {
			const multiplier = PRICE_MODE_MULTIPLIERS[mode];
			const all_match = items.every((item) => Math.abs(flt(item.rate) - flt(item.reference_rate) * multiplier) < 0.01);
			if (all_match) return mode;
		}
		return null;
	}

	// One line of the product table. Price: `null` reference_rate shows an
	// explicit "Sin precio de referencia" sentence (never a bare "N/D"),
	// diff==0 is styled neutral/success, otherwise visibly colored -- never
	// blocking APROBAR on its own (section 7's own explicit instruction).
	// Hotfix 25.20.4 AUDIT (brief section 8) -- the "Diferencia" column was
	// reported as suspicious for showing $0,00 while "Ajustado" showed a
	// discounted price. Its FORMULA IS CORRECT AND UNCHANGED: the server's
	// `rate_difference` is "Actual - Base" (the persisted rate vs the
	// current Item Price on the Quotation's own selling_price_list), NOT
	// "Actual - Ajustado" -- "Ajustado" is an unpersisted client-side
	// preview of a mode the user is merely trying on, so there is nothing
	// persisted to difference it against. $0,00 there is the TRUE and
	// useful reading: "this line is still quoted at exactly catalog price"
	// -- i.e. the -25% has NOT been applied yet, which is precisely the
	// state in which APLICAR PRECIOS must be enabled. Only the column
	// HEADER changed, to "Dif. vs base", so the number can no longer be
	// misread as belonging to the "Ajustado" column next to it.
	// "Ajustado" (Commit 25.14): the CLIENT-computed preview for whichever
	// mode is currently selected -- `reference_rate * multiplier`, plus
	// the resulting discount % and adjusted amount (`qty * adjusted_rate`)
	// -- "—" whenever no mode is selected or this line has no reference
	// price to adjust from (never a fabricated number). Availability: no
	// warehouse resolved shows a neutral "Almacén sin definir" badge
	// (never fabricated Disponible/Faltante numbers next to it); otherwise
	// a success badge when fully available, a warning/danger badge when
	// short -- always with real Solicitado/Disponible/Faltante numbers and
	// the warehouse name, never a bare "N/D".
	render_billing_review_row(item, selected_mode) {
		const rate_label = frappe.format(item.rate, { fieldtype: "Currency" });

		let reference_html;
		let diff_html;
		if (item.reference_rate == null) {
			reference_html = `<span class="fg-fact-billing-review-muted">${__("Sin precio de referencia")}</span>`;
			diff_html = `<span class="fg-fact-billing-review-muted">—</span>`;
		} else {
			reference_html = frappe.format(item.reference_rate, { fieldtype: "Currency" });
			const diff = flt(item.rate_difference);
			const diff_class = diff === 0 ? "is-neutral" : diff > 0 ? "is-above" : "is-below";
			diff_html = `<span class="fg-fact-billing-review-diff ${diff_class}">${frappe.format(diff, {
				fieldtype: "Currency",
			})}</span>`;
		}

		let adjusted_html;
		if (!selected_mode || item.reference_rate == null) {
			adjusted_html = `<span class="fg-fact-billing-review-muted">—</span>`;
		} else {
			const multiplier = PRICE_MODE_MULTIPLIERS[selected_mode];
			const discount_pct = PRICE_MODE_DISCOUNTS[selected_mode];
			const adjusted_rate = flt(item.reference_rate) * multiplier;
			const adjusted_amount = adjusted_rate * flt(item.qty);
			adjusted_html = `
				<div class="fg-fact-billing-review-adjusted-rate">${frappe.format(adjusted_rate, { fieldtype: "Currency" })}</div>
				<div class="fg-fact-billing-review-adjusted-meta">${discount_pct}% · ${frappe.format(adjusted_amount, {
				fieldtype: "Currency",
			})}</div>
			`;
		}

		let availability_html;
		if (!item.warehouse) {
			availability_html = `
				<div class="fg-fact-billing-review-avail-line">${__("Solicitado")}: ${format_qty(item.requested_qty)}</div>
				<span class="fg-badge fg-badge--billing-avail-neutral">${__("Almacén sin definir")}</span>
			`;
		} else {
			const has_shortage = flt(item.shortage_qty) > 0;
			const badge_class = has_shortage ? "fg-badge--billing-avail-short" : "fg-badge--billing-avail-ok";
			const badge_label = has_shortage ? __("Faltante") : __("Disponible");
			availability_html = `
				<div class="fg-fact-billing-review-avail-line">${__("Solicitado")}: ${format_qty(item.requested_qty)}</div>
				<div class="fg-fact-billing-review-avail-line">${__("Disponible")}: ${format_qty(item.available_qty)}</div>
				<div class="fg-fact-billing-review-avail-line">${__("Faltante")}: ${format_qty(item.shortage_qty)}</div>
				<span class="fg-badge ${badge_class}">${badge_label}</span>
				<div class="fg-fact-billing-review-warehouse">${frappe.utils.escape_html(item.warehouse)}</div>
			`;
		}

		return `
			<div class="fg-fact-billing-review-row">
				<div class="fg-fact-billing-review-cell fg-fact-billing-review-cell-product" data-label="${__("Producto")}">
					<div class="fg-fact-billing-review-row-name">${frappe.utils.escape_html(item.item_name)}</div>
					<div class="fg-fact-billing-review-row-code">${frappe.utils.escape_html(item.item_code)}</div>
				</div>
				<div class="fg-fact-billing-review-cell" data-label="${__("Cant.")}">${format_qty(item.qty)} ${frappe.utils.escape_html(
			item.stock_uom || ""
		)}</div>
				<div class="fg-fact-billing-review-cell" data-label="${__("Base")}">${reference_html}</div>
				<div class="fg-fact-billing-review-cell" data-label="${__("Actual")}">${rate_label}</div>
				<div class="fg-fact-billing-review-cell" data-label="${__("Ajustado")}">${adjusted_html}</div>
				<div class="fg-fact-billing-review-cell" data-label="${__("Dif. vs base")}">${diff_html}</div>
				<div class="fg-fact-billing-review-cell fg-fact-billing-review-cell-avail" data-label="${__(
					"Disponibilidad ERP"
				)}">${availability_html}</div>
			</div>
		`;
	}

	// Commit 25.14, section 5/17 -- APLICAR PRECIOS. Confirmation text is
	// exactly the brief's own wording per mode; success re-fetches the
	// dialog's content from the server under the NEW (amended) name --
	// apply_quotation_price_mode() always cancels the original and
	// creates a fresh document, section 9's own cancel+amend requirement
	// -- and refreshes the tray in the background so its own card (still
	// "Pendiente de Facturación") reflects the new totals too. Never
	// calls approve_quotation_billing() -- section 5's own explicit "NO
	// aprobar automáticamente por ajustar precios".
	apply_billing_price_mode() {
		const d = this._billing_review_detail;
		const mode = this._billing_review_selected_mode;
		// Hotfix 25.20.4, section 11 -- re-checked here, not only in the
		// rendered `disabled` attribute: a keyboard/programmatic click, or
		// a click landing between the confirm dialog and the re-render,
		// must never start a second cancel+amend cycle either.
		if (!this.can_apply_billing_price_mode(d, mode)) return;

		const confirm_messages = {
			FULL: __("Se restaurarán los precios de venta completos de todos los productos."),
			DISCOUNT_10: __(
				"Se aplicará un descuento del 10% sobre el precio de venta de todos los productos de esta cotización. ¿Deseas continuar?"
			),
			DISCOUNT_15: __(
				"Se aplicará un descuento del 15% sobre el precio de venta de todos los productos de esta cotización. ¿Deseas continuar?"
			),
			DISCOUNT_20: __(
				"Se aplicará un descuento del 20% sobre el precio de venta de todos los productos de esta cotización. ¿Deseas continuar?"
			),
			DISCOUNT_25: __(
				"Se aplicará un descuento del 25% sobre el precio de venta de todos los productos de esta cotización. ¿Deseas continuar?"
			),
		};

		frappe.confirm(confirm_messages[mode], () => {
			if (this._billing_review_applying) return;
			this._billing_review_applying = true;
			this.render_billing_review_dialog_body(); // APLICANDO..., both button groups disabled
			this.set_busy(true);
			this.call_cotizaciones("apply_quotation_price_mode", { quotation_name: d.name, price_mode: mode })
				.then((result) => {
					frappe.show_alert({ message: __("Precios actualizados correctamente."), indicator: "green" }, 5);
					this._billing_review_quotation = result.name;
					return this.call_cotizaciones("get_quotation_billing_detail", { name: result.name });
				})
				.then((detail) => {
					this._billing_review_detail = detail;
					this._billing_review_selected_mode = this.detect_billing_price_mode(detail);
					this.render_billing_review_dialog_body();
					return this.refresh_billing_queue();
				})
				.catch(() => {
					// The server already showed the real error via frappe.call()'s
					// own default error dialog (e.g. "El producto X no tiene
					// precio de referencia..." -- section 12) -- nothing here
					// assumes the write succeeded.
				})
				.finally(() => {
					// Hotfix 25.20.4, section 11 -- runs on BOTH paths, so a
					// failed apply always gives the button back instead of
					// leaving it dead. The re-render also repaints the
					// enabled/disabled state from whatever `detail` is now
					// current (the amended document's on success, the
					// untouched original's on error).
					this._billing_review_applying = false;
					this.set_busy(false);
					this.render_billing_review_dialog_body();
				});
		});
	}

	confirm_approve_from_dialog() {
		const d = this._billing_review_detail;
		if (!d) return;
		this.approve_billing_review(d.name);
	}

	// APROBAR -- no note collected inline here (the brief's own optional
	// "note" parameter on approve_quotation_billing() is left null from
	// this button; nothing in the brief asks for a UI text box on the
	// approve path specifically, unlike DEVOLVER's own mandatory reason).
	// Never creates a Sales Order -- this only calls
	// approve_quotation_billing(), nothing else.
	approve_billing_review(name) {
		if (!name) return;
		this.set_busy(true);
		if (this._billing_review_dialog) this._billing_review_dialog.disable_primary_action();

		this.call_cotizaciones("approve_quotation_billing", { quotation_name: name })
			.then((result) => {
				if (this._billing_review_dialog) this._billing_review_dialog.hide();
				frappe.show_alert({ message: "✓ " + __("Cotización aprobada correctamente."), indicator: "green" }, 5);
				// Commit 25.15, section 22 -- `result.name` is ALWAYS the
				// NEW, vigente, just-approved document: if a price
				// adjustment created an amendment earlier in this same
				// review (apply_billing_price_mode() already re-pointed
				// `name` -- the parameter this function received -- to
				// it), approve_quotation_billing() approved THAT
				// document, never the original, now-superseded one.
				frappe.msgprint({
					title: __("Cotización aprobada"),
					message: __("La cotización quedó aprobada correctamente."),
					primary_action: {
						label: __("VER PDF"),
						action: () => open_fabrigray_quotation_pdf(result.name),
					},
				});
				return this.refresh_billing_queue();
			})
			.catch(() => {
				if (this._billing_review_dialog) this._billing_review_dialog.enable_primary_action();
			})
			.finally(() => this.set_busy(false));
	}

	// DEVOLVER A VENDEDORA -- reason is `reqd: 1` (section 10's own
	// "reason obligatorio"), and Dialog.get_values() itself already
	// refuses to invoke primary_action at all while it is empty
	// (confirmed by reading frappe/public/js/frappe/ui/dialog.js directly
	// -- same guarantee Commit 25.12's own cancel-reason dialog in
	// page/ventas/ventas.js relies on) -- return_quotation_from_billing()
	// re-validates server-side regardless, never trusting this alone.
	open_return_quotation_dialog(name) {
		if (!name) return;

		const dialog = new frappe.ui.Dialog({
			title: __("Devolver cotización a la Vendedora"),
			fields: [
				{
					fieldtype: "Small Text",
					fieldname: "reason",
					label: __("Motivo de la devolución"),
					reqd: 1,
				},
			],
			primary_action_label: __("Devolver"),
			primary_action: (values) => {
				dialog.disable_primary_action();
				this.call_cotizaciones("return_quotation_from_billing", {
					quotation_name: name,
					reason: values.reason,
				})
					.then(() => {
						dialog.hide();
						if (this._billing_review_dialog) this._billing_review_dialog.hide();
						frappe.show_alert({ message: __("Cotización devuelta a la Vendedora."), indicator: "orange" }, 5);
						return this.refresh_billing_queue();
					})
					.catch(() => dialog.enable_primary_action());
			},
			secondary_action_label: __("Cancelar"),
			secondary_action: () => dialog.hide(),
		});

		dialog.show();
	}
};

// -------------------------------------------------------------------------
// Small render helpers -- pure presentation, no server calls, no state.
// Intentionally duplicated (not imported) from ventas.js/bodega.js/
// jefe_de_bodega.js/cotizaciones.js, same reasoning as Commit 6: a few
// lines each, zero business logic, keeps this Page's asset loading
// independent of theirs.
// -------------------------------------------------------------------------
const PAGE_SIZE = 10;

// Commit 25.14 -- CLIENT-SIDE PREVIEW ONLY. Mirrors api/cotizaciones.py's
// own `PRICE_MODE_DISCOUNTS` exactly (0/5/10), but this copy never
// decides what actually gets persisted -- apply_quotation_price_mode()
// re-resolves and re-validates everything server-side regardless of
// what this preview showed (section 6's own "no confiar en reference_
// rate enviado desde browser", generalized to the whole preview).
// Commit 25.15 review fix, section 6 -- final closed set is FULL/10%/15%/
// 20%/25%; "DISCOUNT_5" (5%) never shipped to a committed state and is
// removed here, matching api/cotizaciones.py's own PRICE_MODE_DISCOUNTS.
const PRICE_MODE_DISCOUNTS = { FULL: 0, DISCOUNT_10: 10, DISCOUNT_15: 15, DISCOUNT_20: 20, DISCOUNT_25: 25 };
const PRICE_MODE_MULTIPLIERS = { FULL: 1, DISCOUNT_10: 0.9, DISCOUNT_15: 0.85, DISCOUNT_20: 0.8, DISCOUNT_25: 0.75 };

// Commit 25.20 -- unified search bar markup, same shape/classes as every
// other operational Page's own copy (page/ventas/ventas.js's own
// render_search_bar_html() carries the full "why reproduced, not
// imported" comment).
function render_search_bar_html(value) {
	const has_value = !!(value && value.trim());
	return `
		<div class="fg-search-bar">
			${icon("search", "fg-search-icon")}
			<input type="text" class="fg-search-input" placeholder="${__("Buscar por cliente o fecha...")}" value="${frappe.utils.escape_html(
				value || ""
			)}">
			<button type="button" class="fg-search-clear ${has_value ? "is-visible" : ""}" title="${__("Limpiar")}">${icon("x", "fg-icon-sm")}</button>
		</div>
	`;
}

function render_search_empty_html() {
	return `
		<div class="fg-search-empty">
			<strong>${__("No se encontraron resultados")}</strong>
			<div>${__("Prueba buscando por nombre del cliente o fecha.")}</div>
		</div>
	`;
}

function icon(name, extra_class) {
	return `<svg class="fg-icon ${extra_class || ""}"><use href="#icon-${name}"></use></svg>`;
}

// Icono de FabriGray en un botón de frappe.ui.Dialog. Frappe v16 trata la
// etiqueta de los botones del diálogo como TEXTO: set_primary_action() la
// pasa por frappe.ui.button.dress() (escape_html dentro de
// .es-button__label), set_secondary_action_label() hace $label.text(), y
// add_custom_action() usa frappe.ui.button({label}) -- un `<svg>` dentro
// de la etiqueta se mostraba literalmente como código. Las builds
// anteriores de v16 usaban .html(label) y por eso no fallaba en todas
// partes. Por eso la etiqueta viaja en texto plano (escapada por Frappe,
// sin tocar su sanitización) y el icono se inserta aquí como nodo DOM,
// antes de la etiqueta: funciona con ambos esquemas de botón y es
// idempotente (nunca duplica el icono).
function dress_dialog_button($btn, icon_name, css_class) {
	if (!$btn || !$btn.length) return;
	if (css_class) $btn.addClass(css_class);
	$btn.addClass("fg-dialog-btn");
	$btn.children("svg.fg-dialog-btn-icon").remove();
	$btn.find(".es-button__label").siblings("svg.fg-dialog-btn-icon").remove();
	const $icon = $(icon(icon_name, "fg-icon-sm fg-dialog-btn-icon")).attr("aria-hidden", "true");
	const $label = $btn.find(".es-button__label").first();
	if ($label.length) {
		$label.before($icon);
	} else {
		$btn.prepend($icon);
	}
}

// Commit 25.22 -- "EMPRESA DEL CLIENTE" classification badge, shared by
// every place in this Page a Customer appears: both queue cards
// (render_queue_card()/render_billing_queue_card()) and both review
// dialogs (render_review_dialog_body()/render_billing_review_dialog_
// body()). `company_type` is whatever the server already resolved
// (get_invoicing_queue()/get_invoicing_detail()/get_pending_billing_
// review_quotations()/get_quotation_billing_detail(), all four straight
// off Customer.fg_customer_company_type -- section 10's own "backend
// debe resolverlo desde el Customer real") -- this helper never guesses/
// defaults a value itself, only renders it. Falsy (null/""/undefined --
// a historical Customer never classified) renders "SIN CLASIFICAR" in
// the warning modifier, never blank/hidden (section 11's own explicit
// "no bloquear la visualización... mostrar SIN CLASIFICAR y una
// advertencia visual"). Deliberately NOT reusing `.fg-badge` as-is here
// without its own CSS: see facturacion.css's own comment on
// `.fg-company-type-badge` for why (the two review dialogs render
// outside `.fg-shell`, the exact scoping trap Hotfix 25.20.4's own
// header comment documents for `.fg-btn`).
function render_company_type_badge(company_type) {
	if (!company_type) {
		return `<span class="fg-company-type-badge fg-company-type-badge--missing">${__("Sin clasificar")}</span>`;
	}
	return `<span class="fg-company-type-badge">${frappe.utils.escape_html(company_type)}</span>`;
}

// Commit 25.15 review fix, section 2/4 -- NEVER builds the `/printview`
// URL from just a `name` any more (that would skip server-side
// validation up front) -- calls `get_fabrigray_quotation_pdf_view_url()`
// FIRST (a real server-side "Aprobada"/not-cancelled/same-Company check,
// api/cotizaciones.py), and only navigates to the URL it hands back. A
// blank tab is opened SYNCHRONOUSLY on the click itself, before the async
// call starts, and only its own `.location` is set once the server
// responds -- a tab opened later, inside a `.then()` callback, gets
// silently blocked as a popup by most browsers. Intentionally duplicated
// from page/cotizaciones/cotizaciones.js's own identical helper -- same
// "each Page's asset loading stays independent" convention as every
// other small render helper in this file.
function open_fabrigray_quotation_pdf(name) {
	if (!name) return;
	const tab = window.open("about:blank");
	// frappe.xcall() -- unlike a bare frappe.call(), returns a REAL
	// Promise (confirmed by reading frappe/public/js/frappe/request.js
	// directly) that resolves straight to `r.message`, already unwrapped.
	frappe
		.xcall("fabergray_erp.api.cotizaciones.get_fabrigray_quotation_pdf_view_url", { quotation_name: name })
		.then((url) => {
			if (url && tab) {
				tab.location = url;
			} else if (tab) {
				tab.close();
			}
		})
		.catch(() => {
			if (tab) tab.close();
		});
}

// Commit 25.23 -- whitelist de emisores para el select. El servidor
// (fabergray_erp/invoice_issuers.py::INVOICE_ISSUERS) es la fuente de verdad
// y rechaza cualquier otro valor; esta copia solo pinta las opciones.
const INVOICE_ISSUERS = ["integrandoMAS", "ecoluminar", "3CORAZONESCAFES"];
// Etiqueta visible (invoice_issuers.py::INVOICE_ISSUER_LABELS); el valor
// guardado/enviado sigue siendo la clave ASCII de INVOICE_ISSUERS.
const INVOICE_ISSUER_LABELS = { "3CORAZONESCAFES": "3CORAZONESCAFÉS" };

function invoice_issuer_label(issuer) {
	return INVOICE_ISSUER_LABELS[issuer] || issuer;
}

// Número tal como lo formatea el servidor (invoice_issuers.format_invoice_number:
// 0001 para 3CORAZONESCAFES); el entero solo como respaldo.
function invoice_number_text(row) {
	return (row && (row.fg_invoice_number_display || row.fg_invoice_number)) || null;
}

// Ajuste numeración por empresa -- número interno ya asignado (o nada).
function invoice_number_badge_html(number) {
	if (!number) return "";
	return `<div class="fg-fact-invoice-number">${__("FACTURA No.")} <strong>${frappe.utils.escape_html(String(number))}</strong></div>`;
}

// Mismo patrón anti-popup-blocker que open_fabrigray_quotation_pdf():
// pestaña en blanco abierta sincrónicamente en el click, validación
// server-side (get_invoice_pdf_view_url()), y solo entonces se navega a la
// URL devuelta. Si el servidor rechaza, se cierra la pestaña vacía (el
// error ya lo muestra frappe.xcall()).
function open_fabrigray_invoice_pdf(name) {
	if (!name) return;
	const tab = window.open("about:blank");
	frappe
		.xcall("fabergray_erp.api.facturacion.get_invoice_pdf_view_url", { pick_list_name: name })
		.then((url) => {
			if (url && tab) {
				tab.location = url;
			} else if (tab) {
				tab.close();
			}
		})
		.catch(() => {
			if (tab) tab.close();
		});
}

// DESCARGAR PDF -- navega directo al endpoint dedicado, que valida todo
// antes de generar y fija el Print Format en el servidor.
function download_fabrigray_invoice_pdf(name) {
	if (!name) return;
	window.open(
		frappe.urllib.get_full_url(
			"/api/method/fabergray_erp.api.facturacion.download_invoice_pdf?pick_list_name=" + encodeURIComponent(name)
		)
	);
}

// Forma de pago -> icono (sprite lucide de Frappe). La lista de opciones y
// los plazos sugeridos vienen del servidor (get_invoicing_detail()).
const PAYMENT_METHOD_ICONS = {
	Contado: "wallet",
	"Crédito": "calendar-clock",
	Efectivo: "banknote",
	Transferencia: "landmark",
};

// "2026-12-25" -> "25/12/2026". Solo texto: nunca pasa por Date() (sin
// corrimientos de zona horaria del navegador).
function format_date_co(iso) {
	if (!iso) return "—";
	const [y, m, d] = String(iso).slice(0, 10).split("-");
	return d && m && y ? `${d}/${m}/${y}` : "—";
}

// Días entre dos fechas AAAA-MM-DD (UTC puro, sin horario de verano).
function payment_due_days(from_iso, to_iso) {
	const parse = (iso) => {
		const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso || ""));
		return m ? Date.UTC(+m[1], +m[2] - 1, +m[3]) : null;
	};
	const a = parse(from_iso);
	const b = parse(to_iso);
	return a === null || b === null ? null : Math.round((b - a) / 86400000);
}

// "2026-11-25" + 30 -> "2026-12-25" (UTC puro: sin zona horaria ni DST del
// navegador). frappe.datetime.add_days() devuelve fecha-hora con zona, no
// una fecha AAAA-MM-DD.
function add_days_iso(iso, days) {
	const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso || ""));
	if (!m) return null;
	return new Date(Date.UTC(+m[1], +m[2] - 1, +m[3] + cint(days))).toISOString().slice(0, 10);
}

function get_initials(name) {
	const parts = (name || "").trim().split(/\s+/).filter(Boolean);
	if (!parts.length) return "?";
	const first = parts[0][0] || "";
	const second = parts.length > 1 ? parts[1][0] : "";
	return (first + second).toUpperCase();
}

function cint(v) {
	return frappe.utils.cint ? frappe.utils.cint(v) : parseInt(v, 10) || 0;
}

function flt(v) {
	return frappe.utils.flt ? frappe.utils.flt(v) : parseFloat(v) || 0;
}

// Commit 25.25 -- formato de dinero solo para mostrar valores del servidor.
function money(v) {
	return v === null || v === undefined ? __("N/D") : frappe.format(v, { fieldtype: "Currency" });
}

// "PRECIO COMPLETO" / "-10%" ... -- misma presentación que el selector de
// Cotizaciones; la etiqueta persistida sigue siendo la del servidor.
function price_mode_button_label(mode) {
	return mode.code === "FULL" ? __("PRECIO COMPLETO") : mode.label.replace(/^Descuento /, "-");
}

function format_qty(v) {
	const n = flt(v);
	return Number.isInteger(n) ? String(n) : n.toFixed(2);
}

// Shared by render_review_dialog_body()/refresh_review_progress() so the
// percentage shown in the progress card and the "Progreso" summary card
// can never drift apart -- one formula, read from get_invoicing_detail()/
// set_invoicing_item_checked()'s own checked_items/total_items, never
// recomputed from anything else.
function review_progress_pct(d) {
	return d && d.total_items ? (d.checked_items / d.total_items) * 100 : 0;
}

// HOTFIX cantidades divididas -- the review's COMMERCIAL lines (backend
// `groups`): one per Sales Order line, quantities in the line's unit; each
// keeps its internal row names (price cells and checks act on all of them).
// A server without groups (older build) falls back to the rows.
function review_lines(d) {
	if (!d || !(d.groups || []).length) return (d && d.items) || [];
	return d.groups.map((g) => Object.assign({}, g, { row_name: (g.row_names || [])[0] || g.group }));
}

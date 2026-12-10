// Copyright (c) 2026, Fabrigray SAS and contributors
// For license information, please see license.txt

frappe.provide("fabergray_erp");

frappe.pages["jefe-de-bodega"].on_page_load = function (wrapper) {
	var page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Jefe de Bodega"),
		single_column: true,
	});
	new fabergray_erp.JefeDeBodega(page);
};

// Read-only supervision screen (Commit 6) -- all server communication goes
// through fabergray_erp.api.jefe_bodega.* endpoints; nothing here queries
// Pick List/Reporte de Faltante directly or computes bucketing.
// "VER PICK LIST"/quick access still navigate to frappe's own standard
// Form/List/Tree views -- no duplicated screens for those.
//
// Commit 22.8 -- "VER FALTANTE" now opens this Page's own operational modal
// (open_shortage_detail()) instead of routing straight to the native
// Reporte de Faltante form: shows the same read-only detail plus a
// "COMPRA / MERCANCÍA RECIBIDA" section wired to receive_shortage_purchase().
// The native form is still one click away (open_shortage_detail()'s own
// secondary action) -- this Page never stops being able to fall back to it,
// it just isn't the first thing "VER FALTANTE" does anymore. Every
// server-side rule (permissions, qty/rate validation, the accounting-account
// safety check) lives entirely in api/jefe_bodega.py -- this file only
// renders what the server already decided and disables its own submit
// button while a request is in flight, exactly like page/clientes/
// clientes.js's own dialogs already do; it is never the real security
// boundary.
//
// Navigation (Centro de Faltantes): header + the five KPIs, then a
// horizontal tab bar -- Gestión de faltantes (default) | Gestión de Bodega |
// Hojas de compras | Pedidos | Inventario. The purchasing tabs are the SAME shared
// component as /app/compras-faltantes (public/js/compras_faltantes_panel.js),
// mounted once and kept alive while switching tabs (selection, filters and
// unsaved edits survive); each table row opens this page's own "VER
// FALTANTE" detail (open_shortage_detail), so the previous procedure is one
// click away. Interface only: no endpoint, permission or rule changed.
const JB_TABS = [
	{ key: "gestion", label: __("Gestión de faltantes"), icon: "triangle-alert" },
	{ key: "bodega", label: __("Gestión de Bodega"), icon: "warehouse" },
	{ key: "hojas", label: __("Hojas de compras"), icon: "file-text" },
	{ key: "pedidos", label: __("Pedidos"), icon: "clipboard-list" },
	{ key: "inventario", label: __("Inventario"), icon: "package" },
];
// Tabs served by the shared purchasing component (one instance).
const JB_PURCHASE_TABS = ["gestion", "bodega", "hojas"];
const JB_PANEL_ASSETS = [
	"/assets/fabergray_erp/js/compras_faltantes_panel.js",
	"/assets/fabergray_erp/css/compras_faltantes_panel.css",
];

fabergray_erp.JefeDeBodega = class JefeDeBodega {
	constructor(page) {
		this.page = page;
		this.method_prefix = "fabergray_erp.api.jefe_bodega.";
		this.busy = false;
		this.tab = "gestion";

		this.$app = $('<div class="fg-shell fg-jefe-bodega">').appendTo(this.page.body);
		this.render_shell();
		this.render_layout();
		this.mount_panel();
		this.load_all();
	}

	call(method, args) {
		return frappe.call({ method: this.method_prefix + method, args: args || {} }).then((r) => r.message);
	}

	load_all() {
		this.set_busy(true);
		this.render_skeleton();
		if (this.panel) this.panel.refresh();
		return Promise.all([
			this.call("get_summary"),
			this.call("get_active_pick_lists"),
			this.call("get_force_complete_without_stock"),
		])
			.then(([summary, active_pick_lists, force_policy]) => {
				this.summary = summary;
				this.active_pick_lists = active_pick_lists;
				this.force_policy = force_policy;
				this.render_body();
			})
			.finally(() => this.set_busy(false));
	}

	// Static layout, rendered once: only its parts are refreshed later, so
	// the embedded purchasing component is never destroyed by a refresh.
	render_layout() {
		const tabs = JB_TABS.map(
			(t) =>
				`<button type="button" role="tab" class="cf2-tab ${t.key === this.tab ? "is-active" : ""}" data-tab="${t.key}" aria-selected="${t.key === this.tab}">${icon(t.icon)} <span>${t.label}</span></button>`
		).join("");
		this.$body.html(`
			<div class="fg-jb-top"></div>
			<nav class="fg-cf2 fg-jb-nav" aria-label="${__("Secciones de Jefe de Bodega")}"><div class="cf2-tabs" role="tablist">${tabs}</div></nav>
			<div class="fg-jb-pane" data-pane="compras"></div>
			<div class="fg-jb-pane" data-pane="pedidos" hidden></div>
			<div class="fg-jb-pane" data-pane="inventario" hidden></div>
			<div class="fg-jb-quick"></div>
		`);
		this.$top = this.$body.find(".fg-jb-top");
		this.$body.find(".fg-jb-nav .cf2-tab").on("click", (e) => this.show_tab($(e.currentTarget).data("tab")));
		this.show_tab(this.tab);
	}

	show_tab(tab) {
		this.tab = tab;
		this.$body.find(".fg-jb-nav .cf2-tab").each((_, el) => {
			const on = $(el).data("tab") === tab;
			$(el).toggleClass("is-active", on).attr("aria-selected", on);
		});
		const pane = JB_PURCHASE_TABS.includes(tab) ? "compras" : tab;
		this.$body.find(".fg-jb-pane").each((_, el) => {
			el.hidden = $(el).data("pane") !== pane;
		});
		if (pane === "compras" && this.panel) this.panel.set_tab(tab);
	}

	mount_panel() {
		frappe.require(JB_PANEL_ASSETS).then(() => {
			this.panel = new fabergray_erp.ComprasFaltantes({
				parent: this.$body.find('.fg-jb-pane[data-pane="compras"]'),
				standalone: false,
				tab: JB_PURCHASE_TABS.includes(this.tab) ? this.tab : "gestion",
				on_open_report: (reporte) => this.open_shortage_detail(reporte),
			});
		});
	}

	// -------------------------------------------------------------------
	// Shell: header stays fixed, mirrors the Bodega header markup 1:1
	// (same classes, from the shared fg-shell.css) with the Jefe title.
	// -------------------------------------------------------------------
	render_shell() {
		const fullname = frappe.session.user_fullname || frappe.session.user;
		this.$app.html(`
			<div class="fg-header">
				<div class="fg-header-brand">
					<span class="fg-header-logo">FABRIGRAY</span>
					<span class="fg-header-sep">|</span>
					<span class="fg-header-title">${__("Jefe de Bodega")}</span>
				</div>
				<div class="fg-header-user">
					<div class="fg-header-user-info">
						<div class="fg-header-user-name">${frappe.utils.escape_html(fullname)}</div>
						<div class="fg-header-user-role">${__("Jefe de Bodega")}</div>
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
		this.$app.find(".fg-refresh-btn").prop("disabled", is_busy);
		this.$app.toggleClass("fg-loading", !!is_busy);
	}

	render_skeleton() {
		if (this.summary) return; // later refreshes keep the current numbers
		this.$top.html(`
			<div class="fg-skeleton-kpis">
				<div class="fg-skeleton"></div><div class="fg-skeleton"></div><div class="fg-skeleton"></div>
				<div class="fg-skeleton"></div><div class="fg-skeleton"></div>
			</div>
		`);
	}

	render_body() {
		this.$top.html(`${this.render_force_policy()}${this.render_kpis()}`);
		this.$body.find('.fg-jb-pane[data-pane="pedidos"]').html(this.render_active_section());
		this.$body.find('.fg-jb-pane[data-pane="inventario"]').html(this.render_inventory_section());
		this.$body.find(".fg-jb-quick").html(this.render_quick_actions());
		this.bind_events();
	}

	// -------------------------------------------------------------------
	// KPI row -- Pendientes/En alistamiento/Con faltantes are informative
	// only (no faithful native filter exists for those buckets without
	// reimplementing get_queue()'s shortage join, so they never navigate).
	// Listos/Faltantes abiertos map exactly onto a filter of our own Pages
	// (jefe-pick-lists "Listos" / centro-faltantes "Abiertos") and are the
	// only two rendered as clickable buttons.
	// -------------------------------------------------------------------
	render_kpis() {
		const s = this.summary || {};
		const cards = [
			{ bucket: "pendientes", label: __("Pendientes"), icon: "clipboard-list", clickable: false },
			{ bucket: "en_alistamiento", label: __("En alistamiento"), icon: "clock", clickable: false },
			{ bucket: "con_faltantes", label: __("Con faltantes"), icon: "triangle-alert", clickable: false },
			{ bucket: "listos", label: __("Listos"), icon: "circle-check-big", clickable: true },
			{ bucket: "faltantes_abiertos", label: __("Faltantes abiertos"), icon: "triangle-alert", clickable: true },
		];

		const html = cards
			.map((c) => {
				const tag = c.clickable ? "button" : "div";
				const type_attr = c.clickable ? 'type="button"' : "";
				const action_attr = c.clickable ? `data-action="${c.bucket}"` : "";
				const link_html = c.clickable
					? `<span class="fg-kpi-link">${__("Ver")} ${icon("chevron-right", "fg-icon-sm")}</span>`
					: "";
				return `
					<${tag} ${type_attr} class="fg-kpi fg-kpi--${c.bucket}" ${action_attr}>
						<div class="fg-kpi-icon">${icon(c.icon)}</div>
						<div class="fg-kpi-number">${s[c.bucket] ?? 0}</div>
						<div class="fg-kpi-label">${c.label}</div>
						${link_html}
					</${tag}>
				`;
			})
			.join("");

		return `<div class="fg-kpis">${html}</div>`;
	}

	// "Requieren atención" cards were replaced by the Gestión de faltantes
	// table (every row keeps "Ver faltante" -> open_shortage_detail()).

	// -------------------------------------------------------------------
	// Alistamientos activos.
	// -------------------------------------------------------------------
	render_active_section() {
		const pick_lists = this.active_pick_lists || [];
		const rows = pick_lists.length
			? pick_lists.map((pl) => this.render_active_row(pl)).join("")
			: `<div class="fg-empty">${__("No hay alistamientos activos en este momento.")}</div>`;

		return `
			<div class="fg-section-head">
				<div class="fg-section-title">${__("Alistamientos activos")}</div>
			</div>
			<div class="fg-active-list">${rows}</div>
		`;
	}

	render_active_row(pl) {
		const customer = pl.customer ? frappe.utils.escape_html(pl.customer) : __("Sin cliente");
		const bodeguero = pl.fg_started_by_fullname
			? frappe.utils.escape_html(pl.fg_started_by_fullname)
			: __("—");
		const inicio = pl.fg_started_on ? frappe.datetime.str_to_user(pl.fg_started_on) : "—";
		const progreso =
			pl.items_totales != null && pl.items_completos != null
				? `<div class="fg-active-row-progress">${pl.items_completos} / ${pl.items_totales} ${__(
						"productos"
				  )}</div>`
				: "";

		return `
			<div class="fg-active-row" data-name="${frappe.utils.escape_html(pl.name)}">
				<div class="fg-active-row-main">
					<div class="fg-active-row-id">${__("PEDIDO")} #${frappe.utils.escape_html(pl.name)}</div>
					<div class="fg-active-row-customer">${customer}</div>
				</div>
				<div class="fg-active-row-meta">
					<div>${icon("user", "fg-icon-sm")} ${__("Bodeguero")}: ${bodeguero}</div>
					<div>${icon("clock", "fg-icon-sm")} ${__("Inicio")}: ${inicio}</div>
					<div>${icon("package", "fg-icon-sm")} ${pl.item_count} ${
			pl.item_count === 1 ? __("producto") : __("productos")
		}</div>
				</div>
				${progreso}
				<button type="button" class="fg-btn fg-btn--outline-success fg-active-row-btn">${__(
					"VER PICK LIST"
				)}</button>
			</div>
		`;
	}

	// -------------------------------------------------------------------
	// Inventario tab: entry points to the existing inventory Pages (never a
	// second inventory module).
	// -------------------------------------------------------------------
	render_inventory_section() {
		const card = (route, ico, title, text) => `
			<button type="button" class="fg-jb-link-card" data-route="${route}">
				<span class="fg-jb-link-icon">${icon(ico)}</span>
				<span class="fg-jb-link-text"><strong>${title}</strong><span>${text}</span></span>
				${icon("chevron-right", "fg-icon-sm")}
			</button>`;
		return `
			<div class="fg-jb-links">
				${card("inventario", "package", __("Inventario"), __("Existencias por producto y bodega, movimientos y ajustes."))}
				${card("almacenes", "house", __("Almacenes"), __("Bodegas y su estructura."))}
			</div>`;
	}

	// -------------------------------------------------------------------
	// Accesos rápidos. Commit 22.9 -- Pick Lists/Reportes de Faltante/
	// Almacenes now open their own visual modules (see bind_events() below)
	// instead of a native List/Tree view; Inventario opens the existing
	// Page as-is (Commit 22.4/22.6), never a second inventory module.
	// -------------------------------------------------------------------
	render_quick_actions() {
		// "Validar pedidos con faltantes resueltos" -- solo Jefe de Bodega /
		// System Manager (el servidor vuelve a exigirlo: frappe.only_for).
		const validate_btn = can_validate_resolved_shortages()
			? `<button type="button" class="fg-btn fg-btn--solid-primary" data-action="validate_resolved_shortages">${icon(
					"circle-check-big"
			  )} ${__("Validar pedidos con faltantes resueltos")}</button>`
			: "";
		return `
			<div class="fg-section-head">
				<div class="fg-section-title">${__("Accesos rápidos")}</div>
			</div>
			<div class="fg-quick-actions">
				${validate_btn}
				<button type="button" class="fg-btn fg-btn--solid-primary" data-quick="pick_lists">${icon(
					"clipboard-list"
				)} ${__("Pick Lists")}</button>
				<button type="button" class="fg-btn fg-btn--solid-primary" data-quick="shortage_reports">${icon(
					"triangle-alert"
				)} ${__("Reportes de Faltante")}</button>
				<button type="button" class="fg-btn fg-btn--ghost" data-quick="inventory">${icon(
					"package"
				)} ${__("Inventario")}</button>
				<button type="button" class="fg-btn fg-btn--ghost" data-quick="warehouses">${icon(
					"house"
				)} ${__("Almacenes")}</button>
				<button type="button" class="fg-btn fg-btn--ghost" data-quick="reports">${icon(
					"file-text"
				)} ${__("Reportes")}</button>
			</div>
		`;
	}

	// -------------------------------------------------------------------
	// Events / navigation -- operational screens are always our own Pages;
	// only a single document is opened as a native Form. Nothing is
	// duplicated.
	// -------------------------------------------------------------------
	// "Completar pedidos sin importar inventario" -- política global de
	// Bodega (fulfillment.bodega_settings). El servidor decide `can_change`
	// (Jefe de Bodega / System Manager) y vuelve a exigirlo al cambiarla.
	render_force_policy() {
		const p = this.force_policy;
		if (!p) return "";
		return `
			<div class="fg-force-policy ${p.enabled ? "is-on" : "is-off"}">
				<div class="fg-force-policy-row">
					<span class="fg-force-policy-label">${frappe.utils.escape_html(p.label)}</span>
					${
						p.can_change
							? `<button type="button" class="fg-force-policy-toggle">${p.enabled ? __("Desactivar") : __("Activar")}</button>`
							: ""
					}
				</div>
				${p.enabled ? `<div class="fg-force-policy-warning">${icon("triangle-alert")} ${frappe.utils.escape_html(p.warning || "")}</div>` : ""}
			</div>`;
	}

	toggle_force_policy($btn) {
		const p = this.force_policy;
		if (!p) return;
		const enable = !p.enabled;
		$btn.prop("disabled", true);
		frappe.confirm(
			enable
				? __("¿Activar 'Completar pedidos sin importar inventario'? Los pedidos podrán finalizarse aunque no exista inventario suficiente.")
				: __("¿Desactivar 'Completar pedidos sin importar inventario'? Los pedidos volverán a exigir inventario suficiente."),
			() => {
				this.call("set_force_complete_without_stock", { enabled: enable ? 1 : 0 })
					.then((fresh) => {
						this.force_policy = fresh;
						frappe.show_alert({ message: enable ? __("Modo ACTIVADO.") : __("Modo DESACTIVADO."), indicator: enable ? "orange" : "green" }, 4);
						this.render_body();
					})
					.catch(() => $btn.prop("disabled", false));
			},
			() => $btn.prop("disabled", false)
		);
	}

	bind_events() {
		this.$body.find(".fg-force-policy-toggle").on("click", (e) => this.toggle_force_policy($(e.currentTarget)));
		// Listos abre jefe-pick-lists en su pestaña "Listos", sin filtro de
		// fecha: el KPI sale de get_queue()["listos"] (todo Pick List sometido,
		// de cualquier fecha), el mismo _pick_list_bucket() que usa esa Page.
		this.$body.find('.fg-kpi[data-action="listos"]').on("click", () => {
			frappe.set_route("jefe-pick-lists", { status: "listos", date_preset: "todas" });
		});
		// Faltantes abiertos abre el Centro de Faltantes propio (pestaña
		// ABIERTOS), nunca el List View nativo de Reporte de Faltante. El
		// estado viaja como route option -> query string (?status=...), así
		// sobrevive a un refresh de la Page destino.
		this.$body.find('.fg-kpi[data-action="faltantes_abiertos"]').on("click", () => {
			frappe.set_route("centro-faltantes", { status: "Abierto" });
		});

		this.$body.find(".fg-active-row-btn").on("click", (e) => {
			const name = $(e.currentTarget).closest(".fg-active-row").data("name");
			frappe.set_route("Form", "Pick List", name);
		});

		// Commit 22.9 -- los 4 accesos rápidos ahora abren sus propios módulos
		// visuales (jefe-pick-lists/centro-faltantes/almacenes) en vez de las
		// vistas nativas de lista/árbol; Inventario abre la Page ya existente
		// (Commit 22.4/22.6), nunca un segundo módulo de inventario.
		this.$body.find('[data-quick="pick_lists"]').on("click", () => frappe.set_route("jefe-pick-lists"));
		this.$body.find('[data-quick="shortage_reports"]').on("click", () => frappe.set_route("centro-faltantes"));
		this.$body.find(".fg-jb-link-card").on("click", (e) => frappe.set_route($(e.currentTarget).data("route")));
		this.$body.find('[data-quick="inventory"]').on("click", () => frappe.set_route("inventario"));
		this.$body.find('[data-quick="warehouses"]').on("click", () => frappe.set_route("almacenes"));
		// Hotfix "Reporte PDF de faltantes" -- read-only PDF report by period.
		this.$body.find('[data-quick="reports"]').on("click", () => frappe.set_route("reporte-faltantes"));
		this.$body
			.find('[data-action="validate_resolved_shortages"]')
			.on("click", (e) => this.validate_resolved_shortages($(e.currentTarget)));
	}

	// =====================================================================
	// "Validar pedidos con faltantes resueltos" -- toda la lógica (qué
	// pedidos, stock, permisos, transacción por Pick List) vive en
	// api/jefe_bodega.py::validate_resolved_shortage_orders(); aquí solo
	// confirmación, botón deshabilitado en vuelo, resumen y refresco.
	// =====================================================================
	validate_resolved_shortages($btn) {
		// Un solo intento a la vez: el flag cubre también la ventana del
		// diálogo (dos clics no abren dos diálogos). Nada se ejecuta hasta
		// elegir un modo y pulsar "Procesar pedidos".
		if (this.validating_resolved) return;
		this.validating_resolved = true;
		$btn.prop("disabled", true);
		let processing = false;
		const release = () => {
			this.validating_resolved = false;
			$btn.prop("disabled", false);
		};
		const modes = [
			{
				value: "strict_stock",
				label: __("Completar solo si hay inventario suficiente"),
				help: __("Solo se finalizarán pedidos con stock completo."),
			},
			{
				value: "allow_invoice_with_shortage",
				label: __("Permitir facturación aunque falte inventario"),
				help: __(
					"Los pedidos podrán pasar a Facturación con faltantes físicos pendientes. No se generarán salidas de inventario por cantidades inexistentes."
				),
			},
		];
		const options_html = modes
			.map(
				(m, i) => `
				<label class="fg-resolved-mode">
					<input type="radio" name="fg_resolved_mode" value="${m.value}" ${i === 0 ? "checked" : ""}>
					<span class="fg-resolved-mode-text">
						<strong>${m.label}</strong>
						<span class="fg-resolved-mode-help">${m.help}</span>
					</span>
				</label>`
			)
			.join("");
		const dialog = new frappe.ui.Dialog({
			title: __("Validar pedidos con faltantes resueltos"),
			fields: [{ fieldtype: "HTML", fieldname: "modes_html", options: `<div class="fg-resolved-modes">${options_html}</div>` }],
			primary_action_label: __("Procesar pedidos"),
			primary_action: () => {
				const mode = dialog.$wrapper.find('input[name="fg_resolved_mode"]:checked').val() || "strict_stock";
				processing = true;
				dialog.hide();
				this.run_resolved_validation(mode, release);
			},
			secondary_action_label: __("Cancelar"),
			secondary_action: () => dialog.hide(),
		});
		dialog.onhide = () => {
			if (!processing) release();
		};
		dialog.$wrapper.addClass("fg-resolved-mode-dialog");
		dialog.show();
	}

	run_resolved_validation(mode, release) {
		this.set_busy(true);
		// Promise.resolve(): frappe.call() devuelve un jqXHR; así
		// .finally() siempre corre, también si el endpoint falla.
		Promise.resolve(
			frappe.call({
				method: this.method_prefix + "validate_resolved_shortage_orders",
				type: "POST",
				args: { mode },
				freeze: true,
				freeze_message: __("Validando pedidos..."),
			})
		)
			.then((r) => {
				this.show_resolved_validation_result((r && r.message) || {});
				this.load_all();
			})
			.catch(() => {
				// frappe.call() ya mostró su propio diálogo de error real.
			})
			.finally(() => {
				release();
				this.set_busy(false);
			});
	}

	show_resolved_validation_result(result) {
		const s = result.summary || {};
		const rows = (result.results || [])
			.map(
				(r) => `
				<tr>
					<td>${frappe.utils.escape_html(r.pick_list || "—")}</td>
					<td>${frappe.utils.escape_html(r.pedido || r.sales_order || "—")}</td>
					<td>${frappe.utils.escape_html(r.customer || "—")}</td>
					<td><span class="fg-resolved-status" data-status="${frappe.utils.escape_html(
						r.status
					)}">${frappe.utils.escape_html(r.status)}</span></td>
					<td>${frappe.utils.escape_html(r.material_issue || "—")}</td>
					<td class="fg-resolved-detail">${frappe.utils.escape_html(r.detail || "")}</td>
				</tr>`
			)
			.join("");
		const remaining = cint(result.remaining_count)
			? `<div class="fg-resolved-remaining">${__(
					"Quedan {0} pedidos por revisar. Ejecuta de nuevo la validación.",
					[cint(result.remaining_count)]
			  )}</div>`
			: "";
		// Errores históricos (revisión administrativa): no ocupan el cupo
		// del lote; el servidor lista un máximo y dice cuántos más hay.
		const error_remaining = cint(result.error_remaining_count)
			? `<div class="fg-resolved-remaining">${__(
					"Hay {0} errores más que requieren revisión administrativa.",
					[cint(result.error_remaining_count)]
			  )}</div>`
			: "";
		const table = rows
			? `<div class="fg-resolved-table-wrap"><table class="fg-resolved-table">
					<thead><tr>
						<th>${__("Pick List")}</th><th>${__("Pedido")}</th><th>${__("Cliente")}</th>
						<th>${__("Estado")}</th><th>${__("Material Issue")}</th><th>${__("Detalle")}</th>
					</tr></thead>
					<tbody>${rows}</tbody>
				</table></div>`
			: `<div class="fg-resolved-empty">${__("No hay pedidos pendientes con faltantes resueltos para validar.")}</div>`;

		const dialog = new frappe.ui.Dialog({
			title: __("Validación terminada"),
			size: "extra-large",
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "result_html",
					options: `
						<div class="fg-resolved-summary">
							<div>${__("Completados")}: <strong>${cint(s.completed)}</strong></div>
							<div>${__("Autorizados con faltantes")}: <strong>${cint(s.authorized_with_shortage)}</strong></div>
							<div>${__("Aún con faltantes")}: <strong>${cint(s.still_short)}</strong></div>
							<div>${__("Ya completados")}: <strong>${cint(s.already_completed)}</strong></div>
							<div>${__("Errores")}: <strong>${cint(s.errors)}</strong></div>
						</div>
						${remaining}
						${error_remaining}
						${table}
					`,
				},
			],
			primary_action_label: __("CERRAR"),
			primary_action: () => dialog.hide(),
		});
		dialog.$wrapper.addClass("fg-resolved-validation-dialog");
		dialog.show();
	}

	// =====================================================================
	// Commit 22.8 -- "VER FALTANTE": detalle + "COMPRA / MERCANCÍA RECIBIDA".
	// Un solo Dialog operativo propio, con la Reporte de Faltante nativa
	// siempre a un clic de distancia (secondary_action). Toda regla de
	// negocio (permisos, validaciones, la cuenta contable) vive en
	// api/jefe_bodega.py -- este Dialog solo refleja lo que el servidor ya
	// decidió y deshabilita su propio botón mientras la request está en
	// vuelo, igual que page/clientes/clientes.js.
	// =====================================================================
	open_shortage_detail(name) {
		this.set_busy(true);
		return this.call("get_shortage_purchase_status", { shortage_report: name })
			.then((status) => this.render_shortage_receive_dialog(status))
			.catch(() => {
				// frappe.call() ya mostró su propio diálogo de error real.
			})
			.finally(() => this.set_busy(false));
	}

	render_shortage_receive_dialog(status) {
		const total_html = (qty, rate) => `
			<div class="fg-shortage-receive-total">
				${format_qty(qty)} × ${frappe.format(rate, { fieldtype: "Currency" })}
				= <strong>${frappe.format(qty * rate, { fieldtype: "Currency" })}</strong>
			</div>
		`;

		const dialog = new frappe.ui.Dialog({
			title: `${__("Faltante")} ${status.shortage_report}`,
			fields: [
				{ fieldtype: "HTML", fieldname: "info_html", options: this.render_shortage_info_html(status) },
				{ fieldtype: "Section Break", label: __("COMPRA / MERCANCÍA RECIBIDA") },
				{
					fieldtype: "Float",
					fieldname: "qty",
					label: __("Cantidad recibida"),
					reqd: 1,
					onchange: () => refresh_total(),
				},
				{
					fieldtype: "Currency",
					fieldname: "purchase_rate",
					label: __("Valor de compra unitario"),
					reqd: 1,
					onchange: () => refresh_total(),
				},
				{ fieldtype: "Column Break" },
				{
					// Commit 22.8, revisado: este flujo resuelve UN faltante
					// específico -- el almacén nunca es editable aquí (evita
					// recibir por accidente en un almacén distinto, p.ej.
					// Devoluciones, mientras se cree estar resolviendo un
					// faltante de Producto Terminado). Solo lectura, no se
					// envía al servidor -- api/jefe_bodega.py siempre usa el
					// warehouse del propio Reporte de Faltante y rechaza
					// cualquier otro.
					fieldtype: "Link",
					fieldname: "warehouse",
					label: __("Almacén destino"),
					options: "Warehouse",
					default: status.warehouse,
					read_only: 1,
				},
				{ fieldtype: "Data", fieldname: "purchase_reference", label: __("Referencia de compra") },
				{ fieldtype: "Small Text", fieldname: "note", label: __("Observación") },
				{ fieldtype: "Section Break" },
				{ fieldtype: "HTML", fieldname: "total_html", options: total_html(0, 0) },
			],
			primary_action_label: __("REGISTRAR EN INVENTARIO"),
			primary_action: (values) => {
				if (flt(values.qty) <= 0) {
					frappe.msgprint(__("La cantidad recibida debe ser mayor que cero."));
					return;
				}
				if (flt(values.purchase_rate) <= 0) {
					frappe.msgprint(__("El valor de compra unitario debe ser mayor que cero."));
					return;
				}
				if (flt(values.qty) > flt(status.remaining_qty)) {
					frappe.msgprint(
						__("La cantidad recibida supera el faltante pendiente ({0}).", [
							format_qty(status.remaining_qty),
						])
					);
					return;
				}
				dialog.disable_primary_action();
				this.call("receive_shortage_purchase", {
					shortage_report: status.shortage_report,
					qty: values.qty,
					purchase_rate: values.purchase_rate,
					// warehouse deliberadamente NO se envía -- ver el
					// comentario del campo "warehouse" arriba.
					purchase_reference: values.purchase_reference || null,
					note: values.note || null,
				})
					.then((result) => {
						dialog.hide();
						this.load_all(); // refresca KPIs/tarjetas en segundo plano
						this.show_receipt_confirmation(result);
					})
					.catch(() => dialog.enable_primary_action());
			},
			secondary_action_label: __("VER FALTANTE (NATIVO)"),
			secondary_action: () => {
				dialog.hide();
				frappe.set_route("Form", "Reporte de Faltante", status.shortage_report);
			},
		});

		const refresh_total = () => {
			const values = dialog.get_values(true) || {};
			dialog.fields_dict.total_html.set_value(total_html(flt(values.qty), flt(values.purchase_rate)));
		};

		dialog.$wrapper.addClass("fg-shortage-receive-dialog");
		dialog.show();
	}

	render_shortage_info_html(status) {
		const pedido = status.sales_order
			? `${__("Pedido")} #${frappe.utils.escape_html(status.sales_order)}`
			: __("Sin pedido asociado");
		const alistamiento = status.pick_list ? frappe.utils.escape_html(status.pick_list) : "—";
		const progreso =
			status.received_qty > 0
				? `
					<div class="fg-shortage-receive-progress">
						<span>${__("Solicitado")}: ${format_qty(status.qty_faltante)}</span>
						<span>${__("Recibido para este faltante")}: ${format_qty(status.received_qty)}</span>
						<span>${__("Pendiente")}: ${format_qty(status.remaining_qty)}</span>
					</div>
				`
				: "";

		return `
			<div class="fg-shortage-receive-info">
				${this._info_row(__("Producto"), status.item_name)}
				${this._info_row(__("Item Code"), status.item_code)}
				${this._info_row(__("Pedido"), pedido, true)}
				${this._info_row(__("Lista de Alistamiento"), alistamiento, true)}
				${this._info_row(__("Almacén"), status.warehouse)}
				${this._info_row(__("Cantidad solicitada"), format_qty(status.qty_solicitada), true)}
				${this._info_row(__("Cantidad disponible"), format_qty(status.qty_disponible), true)}
				${this._info_row(__("Cantidad faltante"), format_qty(status.qty_faltante), true)}
				${this._info_row(__("Motivo"), status.shortage_reason || "—")}
				${progreso}
			</div>
		`;
	}

	show_receipt_confirmation(result) {
		const dialog = new frappe.ui.Dialog({
			title: __("Compra registrada correctamente"),
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "confirm_html",
					options: `
						<div class="fg-shortage-receive-info">
							${this._info_row(__("Producto"), result.item_name)}
							${this._info_row(__("Item Code"), result.item_code)}
							${this._info_row(__("Cantidad recibida"), format_qty(result.qty))}
							${this._info_row(__("Precio unitario"), frappe.format(result.purchase_rate, { fieldtype: "Currency" }))}
							${this._info_row(__("Total"), frappe.format(result.amount, { fieldtype: "Currency" }))}
							${this._info_row(__("Movimiento"), result.stock_entry)}
							${this._info_row(__("Stock actual"), format_qty(result.current_stock))}
							${this._info_row(__("Faltante pendiente"), format_qty(result.remaining_qty))}
							${this._info_row(__("Estado"), result.status)}
						</div>
					`,
				},
			],
			primary_action_label: __("VER MOVIMIENTO"),
			primary_action: () => {
				dialog.hide();
				frappe.set_route("Form", "Stock Entry", result.stock_entry);
			},
			secondary_action_label: __("VOLVER AL DASHBOARD"),
			secondary_action: () => dialog.hide(),
		});
		dialog.$wrapper.addClass("fg-shortage-receive-dialog");
		dialog.show();
	}

	_info_row(label, value, already_safe) {
		const safe_value = already_safe ? value : frappe.utils.escape_html(value == null ? "—" : value);
		return `<div class="fg-shortage-receive-info-row"><span>${label}</span><strong>${safe_value}</strong></div>`;
	}
};

// -------------------------------------------------------------------------
// Small render helpers -- pure presentation, no server calls, no state.
// Intentionally duplicated (not imported) from bodega.js: 3-4 lines each,
// zero business logic, and importing would couple this Page's asset loading
// to bodega.js's file existing/being unchanged.
// -------------------------------------------------------------------------
function icon(name, extra_class) {
	return `<svg class="fg-icon ${extra_class || ""}"><use href="#icon-${name}"></use></svg>`;
}

function get_initials(name) {
	const parts = (name || "").trim().split(/\s+/).filter(Boolean);
	if (!parts.length) return "?";
	const first = parts[0][0] || "";
	const second = parts.length > 1 ? parts[1][0] : "";
	return (first + second).toUpperCase();
}

function can_validate_resolved_shortages() {
	return frappe.user.has_role(["Jefe de Bodega", "System Manager"]);
}

function cint(v) {
	return parseInt(v, 10) || 0;
}

function flt(v) {
	return frappe.utils.flt ? frappe.utils.flt(v) : parseFloat(v) || 0;
}

function format_qty(v) {
	const n = flt(v);
	return Number.isInteger(n) ? String(n) : n.toFixed(2);
}

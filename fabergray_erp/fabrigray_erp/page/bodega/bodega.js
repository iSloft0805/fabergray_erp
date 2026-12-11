// Copyright (c) 2026, Fabrigray SAS and contributors
// For license information, please see license.txt

frappe.provide("fabergray_erp");

frappe.pages["bodega"].on_page_load = function (wrapper) {
	var page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Bodega"),
		single_column: true,
	});
	new fabergray_erp.Bodega(page);
};

// All server communication in this file goes through get_queue_page() (one
// page of the queue at a time -- BODEGA-OPT), get_pick_list(),
// get_shortages(), get_inventory(), start_picking(), set_picked_qty(),
// report_shortage() and finish_picking() -- nothing here queries Bin, Item,
// Reporte de Faltante or Pick List directly, computes permissions, decides
// shortage rules, or touches Sales Order. That logic lives entirely in
// fabergray_erp.api.bodega. This file only changes how that data is rendered
// and navigated -- no new business rules.
fabergray_erp.Bodega = class Bodega {
	constructor(page) {
		this.page = page;
		this.method_prefix = "fabergray_erp.api.bodega.";
		// Qty-stepper coalescing state (see request_picked_qty/sync_row below):
		// desired_qty is the latest value the user has asked for per row,
		// updated synchronously on every click; inflight_rows tracks which
		// rows currently have a set_picked_qty request in flight. At most one
		// request is ever in flight per row_name -- other rows are untouched.
		this.desired_qty = new Map();
		this.inflight_rows = new Set();
		this.busy = false;
		this.last_changed_row = null;

		// Bottom-nav sections: "home" | "orders" | "shortages" | "history" | "more".
		// view: "list" (whatever the active section shows) | "detail" (a Pick
		// List opened from any section). return_section is which section's
		// list the back button (or finishing/cancelling out of a detail)
		// goes back to -- captured at the moment a detail is opened, since a
		// Pick List can be reached from Inicio, Pedidos, or Faltantes.
		this.state = {
			section: "home",
			view: "list",
			return_section: "home",
			// BODEGA-OPT: last get_queue_page() response (policy banner, the four
			// card counts, nav badge) + each list's own filters/page/data.
			queue: null,
			lists: { home: Bodega.list_defaults("home"), orders: Bodega.list_defaults("orders"), history: Bodega.list_defaults("history") },
			shortages: null, // get_shortages() -- fetched once, filtered client-side by chip
			shortages_filter: null,
			shortages_search: "", // Faltantes' own search box -- independent of Pedidos/Historial
			shortages_page: 1,
			more_view: "menu", // "menu" | "inventory" | "profile" | "help"
			inventory: null, // get_inventory() -- fetched once, filtered client-side by search
			inventory_search: "",
			pick_list: null,
			detail: null,
		};

		this.$app = $('<div class="fg-bodega">').appendTo(this.page.body);
		this.render_shell();
		this.load_queue();
	}

	// -------------------------------------------------------------------
	// Thin API wrappers -- the only place that talks to the server.
	//
	// frappe.call() itself does NOT return a real Promise -- it returns the
	// jQuery Deferred/jqXHR from $.ajax(), whose promise object only
	// implements state/always/catch/pipe/then/done/fail/progress/notify
	// (see node_modules/jquery/dist/jquery.js, Deferred's `promise` object)
	// -- there is no .finally(). call() wraps it in `new Promise(...)`,
	// exactly like frappe's own frappe.xcall(), so every .then()/.catch()/
	// .finally() below behaves like a standard Promise.
	// -------------------------------------------------------------------
	call(method, args) {
		return new Promise((resolve, reject) => {
			frappe.call({
				method: this.method_prefix + method,
				args: args || {},
				callback: (r) => resolve(r.message),
				error: (r) => reject(r),
			});
		});
	}

	// -------------------------------------------------------------------
	// Data loaders. Each one only fetches + stores state + re-renders --
	// none of them decide navigation (section/view), so they are safe to
	// call from go_to_section(), refresh_active_section() or a failure
	// fallback without fighting over what should be on screen.
	// -------------------------------------------------------------------
	load_queue() {
		// Refreshes the list on screen (or Inicio's when another section is
		// active): every caller -- refresh button, policy toggle, back from a
		// completed order -- gets fresh counts and the current page.
		return this.load_list(this.is_list_section(this.state.section) ? this.state.section : "home");
	}

	load_shortages() {
		this.set_shell_busy(true);
		if (this.$body) this.render_skeleton_list();
		return this.call("get_shortages")
			.then((data) => {
				this.state.shortages = data;
				this.render_body();
			})
			.finally(() => this.set_shell_busy(false));
	}

	load_inventory() {
		this.set_shell_busy(true);
		if (this.$body) this.render_skeleton_list();
		return this.call("get_inventory")
			.then((data) => {
				this.state.inventory = data;
				this.render_body();
			})
			.finally(() => this.set_shell_busy(false));
	}

	load_detail(pick_list) {
		// Commit 25.20.3 -- an in-place refresh of an ALREADY-open detail for
		// the SAME pick_list (qty +/-, reportar faltante, or the manual
		// "Actualizar" tap while already viewing it) is now treated
		// differently from a fresh navigation into a detail: no skeleton --
		// the operator's current cards stay on screen, untouched, for the
		// whole round trip (never the height-collapsing flash that made
		// Hotfix 25.20.2's fix a no-op) -- and scroll is captured/restored
		// against whatever the REAL scrollable ancestor turns out to be at
		// runtime (see get_detail_scroll_container()'s own docstring).
		// Auto-detected from state rather than a new caller-supplied option
		// (none of sync_row()/open_report_shortage_dialog()/
		// refresh_active_section() need to change) -- state.pick_list still
		// pointing at the SAME pick_list while state.view is already
		// "detail" IS the refresh signal.
		const is_refresh = this.state.view === "detail" && this.state.pick_list === pick_list && !!this.state.detail;
		this.set_shell_busy(true);
		const scroll_ctx = is_refresh ? this.capture_detail_scroll_anchor() : null;
		if (!is_refresh && this.$body) this.render_skeleton_detail();
		return this.call("get_pick_list", { name: pick_list })
			.then((data) => {
				this.state.view = "detail";
				this.state.pick_list = pick_list;
				this.state.detail = data;
				this.render_body();
				if (is_refresh) this.restore_detail_scroll_anchor(scroll_ctx);
			})
			.finally(() => this.set_shell_busy(false));
	}

	// -------------------------------------------------------------------
	// Shell: header (logo, title, user, refresh) stays fixed across every
	// section and view -- only this.$body's content changes.
	//
	// Refresh button: same SPA refresh pattern as page/ventas/ventas.js's
	// own .fg-refresh-btn -- click -> re-call the real endpoint(s) for
	// whatever is currently on screen -> replace local state with the
	// fresh response -> re-render, never a cached or stale render, never
	// window.location.reload(). set_shell_busy() is the exact same
	// disable-button + toggle(".fg-loading") pair ventas.js's own
	// set_busy() uses. The calls below have no explicit .catch(): frappe's
	// own native error dialog already covers failures, and .finally()
	// (a real Promise now, see call() above) always restores the button.
	// -------------------------------------------------------------------
	render_shell() {
		const fullname = frappe.session.user_fullname || frappe.session.user;
		this.$app.html(`
			<div class="fg-header">
				<div class="fg-header-brand">
					<span class="fg-header-logo">FABRIGRAY</span>
					<span class="fg-header-sep">|</span>
					<span class="fg-header-title">${__("Bodega")}</span>
				</div>
				<div class="fg-header-user">
					<div class="fg-header-user-info">
						<div class="fg-header-user-name">${frappe.utils.escape_html(fullname)}</div>
						<div class="fg-header-user-role">${__("Bodega")}</div>
					</div>
					<div class="fg-header-avatar">${get_initials(fullname)}</div>
					<button type="button" class="fg-refresh-btn" title="${__("Actualizar")}">${icon("refresh-cw")}</button>
				</div>
			</div>
			<div class="fg-body"></div>
		`);
		this.$body = this.$app.find(".fg-body");
		this.$app.find(".fg-refresh-btn").on("click", () => {
			this.refresh_active_section();
		});
	}

	set_shell_busy(is_busy) {
		this.$app.find(".fg-refresh-btn").prop("disabled", is_busy);
		this.$app.toggleClass("fg-loading", !!is_busy);
	}

	// Re-fetches whatever endpoint backs the section/view currently on
	// screen. Never window.location.reload(). Independent of the stepper's
	// own per-row pending state -- this only ever touches state.queue/
	// shortages/inventory/detail, never desired_qty/inflight_rows.
	refresh_active_section() {
		if (this.state.view === "detail" && this.state.pick_list) {
			return this.load_detail(this.state.pick_list);
		}
		switch (this.state.section) {
			case "home":
			case "orders":
			case "history":
				return this.load_queue();
			case "shortages":
				return this.load_shortages();
			case "more":
				if (this.state.more_view === "inventory") {
					return this.load_inventory();
				}
				return Promise.resolve();
			default:
				return Promise.resolve();
		}
	}

	// -------------------------------------------------------------------
	// Bottom-nav navigation.
	// -------------------------------------------------------------------
	go_to_section(section) {
		if (this.state.section === section && this.state.view === "list") {
			return; // already there -- no redundant re-fetch on a repeat tap
		}
		this.state.section = section;
		this.state.view = "list";
		this.state.pick_list = null;
		this.state.detail = null;
		if (section === "more") this.state.more_view = "menu";
		if (this.is_list_section(section)) {
			// Always fresh (one page is cheap): show the last page at once, then
			// refresh it in place.
			if (this.state.lists[section].data) this.render_body();
			this.load_list(section, { partial: true });
			return;
		}
		if (section === "shortages" && !this.state.shortages) {
			this.load_shortages();
			return;
		}
		this.render_body();
	}

	// Every place that opens a Pick List detail (from Inicio, Pedidos or
	// Faltantes) goes through this so the back button always knows which
	// section's list to return to.
	open_pick_list_from(section, pick_list, bucket) {
		this.state.return_section = section;
		this.open_pick_list(pick_list, bucket);
	}

	back_to_list() {
		this.state.view = "list";
		this.state.pick_list = null;
		this.state.detail = null;
		this.state.section = this.state.return_section || "home";
		this.render_body();
	}

	// -------------------------------------------------------------------
	// Body dispatcher -- the one place that decides what this.$body shows.
	// The bottom nav itself is appended here, unconditionally, so it is
	// never lost switching sections or opening/closing a detail.
	// -------------------------------------------------------------------
	// "Completar pedidos sin importar inventario" -- política global de
	// Bodega, guardada en el servidor (fulfillment.bodega_settings). Todos la
	// ven; solo Jefe de Bodega / System Manager (`can_change`, decidido en el
	// servidor) ven el botón, y el servidor vuelve a exigirlo al cambiarla.
	force_policy() {
		const source = this.state.view === "detail" ? this.state.detail : this.state.queue;
		return (source && source.force_complete_without_stock) || null;
	}

	render_force_policy_html() {
		const policy = this.force_policy();
		if (!policy) return "";
		const toggle = policy.can_change
			? `<button type="button" class="fg-force-policy-toggle">${
					policy.enabled ? __("Desactivar") : __("Activar")
			  }</button>`
			: "";
		const warning = policy.enabled
			? `<div class="fg-force-policy-warning">${icon("triangle-alert")} ${frappe.utils.escape_html(
					policy.warning || ""
			  )}</div>`
			: "";
		return `
			<div class="fg-force-policy ${policy.enabled ? "is-on" : "is-off"}">
				<div class="fg-force-policy-row">
					<span class="fg-force-policy-label">${frappe.utils.escape_html(policy.label)}</span>
					${toggle}
				</div>
				${warning}
			</div>`;
	}

	bind_force_policy_events() {
		this.$body.find(".fg-force-policy-toggle").on("click", (e) => {
			const policy = this.force_policy();
			if (!policy || this.busy) return;
			const enable = !policy.enabled;
			const $btn = $(e.currentTarget).prop("disabled", true);
			frappe.confirm(
				enable
					? __("¿Activar 'Completar pedidos sin importar inventario'? Los pedidos podrán finalizarse aunque no exista inventario suficiente.")
					: __("¿Desactivar 'Completar pedidos sin importar inventario'? Los pedidos volverán a exigir inventario suficiente."),
				() => {
					frappe
						.call({
							method: "fabergray_erp.api.jefe_bodega.set_force_complete_without_stock",
							type: "POST",
							args: { enabled: enable ? 1 : 0 },
							freeze: true,
						})
						.then((r) => {
							const fresh = r && r.message;
							if (fresh) {
								if (this.state.queue) this.state.queue.force_complete_without_stock = fresh;
								if (this.state.detail) this.state.detail.force_complete_without_stock = fresh;
							}
							frappe.show_alert({ message: enable ? __("Modo ACTIVADO.") : __("Modo DESACTIVADO."), indicator: enable ? "orange" : "green" }, 4);
							return this.state.view === "detail" ? this.load_detail(this.state.pick_list) : this.load_queue();
						})
						.always(() => $btn.prop("disabled", false));
				},
				() => $btn.prop("disabled", false)
			);
		});
	}

	render_body() {
		let content_html;
		if (this.state.view === "detail") {
			content_html = this.render_detail_html();
		} else {
			switch (this.state.section) {
				case "orders":
					content_html = this.render_orders_html();
					break;
				case "shortages":
					content_html = this.render_shortages_html();
					break;
				case "history":
					content_html = this.render_history_html();
					break;
				case "more":
					content_html = this.render_more_html();
					break;
				default:
					content_html = this.render_home_html();
			}
		}

		this.$body.html(this.render_force_policy_html() + content_html + this.render_bottom_nav_html());
		this.bind_bottom_nav_events();
		this.bind_force_policy_events();

		if (this.state.view === "detail") {
			this.bind_detail_events();
		} else {
			switch (this.state.section) {
				case "orders":
					this.bind_orders_events();
					break;
				case "shortages":
					this.bind_shortages_events();
					break;
				case "history":
					this.bind_history_events();
					break;
				case "more":
					this.bind_more_events();
					break;
				default:
					this.bind_home_events();
			}
		}
	}

	render_skeleton_queue() {
		this.$body.html(`
			<div class="fg-skeleton-kpis">
				<div class="fg-skeleton"></div><div class="fg-skeleton"></div>
				<div class="fg-skeleton"></div><div class="fg-skeleton"></div>
			</div>
			<div class="fg-skeleton-cards">
				<div class="fg-skeleton"></div><div class="fg-skeleton"></div><div class="fg-skeleton"></div>
			</div>
			${this.render_bottom_nav_html()}
		`);
	}

	// Generic list skeleton for every section that isn't Inicio's KPI
	// dashboard (Pedidos, Faltantes, Historial, Inventario).
	render_skeleton_list() {
		this.$body.html(`
			<div class="fg-skeleton" style="height:38px;margin-bottom:16px;"></div>
			<div class="fg-skeleton-cards">
				<div class="fg-skeleton"></div><div class="fg-skeleton"></div><div class="fg-skeleton"></div>
			</div>
			${this.render_bottom_nav_html()}
		`);
	}

	render_skeleton_detail() {
		this.$body.html(`
			<div class="fg-skeleton" style="height:88px;margin-bottom:22px;"></div>
			<div class="fg-skeleton" style="height:104px;margin-bottom:22px;"></div>
			<div class="fg-skeleton-cards">
				<div class="fg-skeleton" style="height:108px;"></div>
				<div class="fg-skeleton" style="height:108px;"></div>
				<div class="fg-skeleton" style="height:108px;"></div>
			</div>
			${this.render_bottom_nav_html()}
		`);
	}

	// -------------------------------------------------------------------
	// Bottom nav -- now real navigation, not decorative. Section state
	// lives on `this`, so it always reflects whatever is actually showing.
	// -------------------------------------------------------------------
	render_bottom_nav_html() {
		const faltantes_count = this.stats().con_faltantes || 0;
		const active = this.state.view === "detail" ? this.state.return_section : this.state.section;
		const items = [
			{ key: "home", icon_name: "house", label: __("Inicio") },
			{ key: "orders", icon_name: "clipboard-list", label: __("Pedidos") },
			{ key: "shortages", icon_name: "triangle-alert", label: __("Faltantes"), badge: faltantes_count },
			{ key: "history", icon_name: "clock", label: __("Historial") },
			{ key: "more", icon_name: "ellipsis", label: __("Más") },
		];
		const items_html = items
			.map(
				(it) => `
					<button type="button" class="fg-nav-item ${active === it.key ? "is-active" : ""}" data-section="${it.key}">
						${icon(it.icon_name)}<span>${it.label}</span>
						${it.badge ? `<span class="fg-nav-badge">${it.badge}</span>` : ""}
					</button>
				`
			)
			.join("");
		return `<div class="fg-bottom-nav">${items_html}</div>`;
	}

	bind_bottom_nav_events() {
		this.$body.find(".fg-nav-item").on("click", (e) => {
			const section = $(e.currentTarget).data("section");
			this.go_to_section(section);
		});
	}

	// -------------------------------------------------------------------
	// Inicio -- "Pedidos por gestionar" (BODEGA-OPT): the four KPI cards
	// (global counts; each one opens its state), the search/filter bar and
	// one server-side page of operational orders -- see the lists block
	// right below. Completed orders only on explicit request.
	// -------------------------------------------------------------------
	static bucket_meta() {
		return {
			pendientes: { label: __("Pendientes"), icon: "clipboard-list" },
			en_alistamiento: { label: __("En alistamiento"), icon: "clock" },
			con_faltantes: { label: __("Con faltantes"), icon: "triangle-alert" },
			listos: { label: __("Listos"), icon: "circle-check-big" },
		};
	}

	// -------------------------------------------------------------------
	// BODEGA-OPT -- server-side lists (Inicio "Pedidos por gestionar",
	// Pedidos, Historial). Each list keeps its own filters/page in
	// state.lists[key] and asks api.bodega.get_queue_page() for ONE page
	// at a time: search, date range, state and pagination all run in the
	// database (permissions and company included) -- the browser never
	// receives the hundreds of orders get_queue() returns. A response that
	// arrives after a newer request for the same list is ignored (seq).
	// -------------------------------------------------------------------
	static list_defaults(key) {
		return {
			scope: key === "history" ? "listos" : "activos",
			search: "",
			date_from: "",
			date_to: "",
			page: 1,
			page_length: 20,
			data: null,
			loading: false,
			seq: 0,
		};
	}

	static scope_options(key) {
		if (key === "history") return [];
		return [
			{ value: "activos", label: __("Todos activos") },
			{ value: "pendientes", label: __("Pendientes") },
			{ value: "en_alistamiento", label: __("En alistamiento") },
			{ value: "con_faltantes", label: __("Con faltantes") },
			{ value: "listos", label: __("Listos (históricos)") },
			{ value: "todos", label: __("Todos, incluidos históricos") },
		];
	}

	is_list_section(section) {
		return section === "home" || section === "orders" || section === "history";
	}

	list_args(key) {
		const L = this.state.lists[key];
		return {
			scope: L.scope,
			search: (L.search || "").trim(),
			date_from: L.date_from || null,
			date_to: L.date_to || null,
			page: L.page,
			page_length: L.page_length,
		};
	}

	load_list(key, opts) {
		const L = this.state.lists[key];
		const seq = ++L.seq;
		const on_screen = () => this.state.view === "list" && this.state.section === key;
		L.loading = true;
		this.set_shell_busy(true);
		if (on_screen() && this.$body) {
			if (!L.data) {
				if (key === "home") this.render_skeleton_queue();
				else this.render_skeleton_list();
			} else {
				this.toggle_list_loading(key, true);
			}
		}
		return this.call("get_queue_page", this.list_args(key))
			.then((data) => {
				if (seq !== L.seq) return; // a newer request for this list already went out
				L.data = data;
				L.page = data.page;
				this.state.queue = data; // policy banner, stats, nav badge
				if (!on_screen()) return;
				if (opts && opts.partial && this.$body.find(`.fg-q[data-list="${key}"]`).length) {
					this.refresh_list_results(key);
				} else {
					this.render_body();
				}
			})
			.catch(() => {
				// frappe.call already showed the server message; keep the
				// last good page on screen.
			})
			.finally(() => {
				if (seq !== L.seq) return;
				L.loading = false;
				this.set_shell_busy(false);
				this.toggle_list_loading(key, false);
			});
	}

	toggle_list_loading(key, on) {
		if (!this.$body) return;
		this.$body.find(`.fg-q-results[data-list="${key}"]`).toggleClass("is-loading", !!on).attr("aria-busy", on ? "true" : "false");
	}

	refresh_list_results(key) {
		const $q = this.$body.find(`.fg-q[data-list="${key}"]`);
		$q.find(`.fg-q-results[data-list="${key}"]`).html(this.render_list_results_html(key));
		if (key === "home") $q.find(".fg-kpis").replaceWith(this.render_kpis_html());
		$q.find(".fg-q-scope").val(this.state.lists[key].scope);
		$q.find(".fg-q-clear").prop("disabled", !this.list_has_filters(key));
		this.$body.find(".fg-bottom-nav").replaceWith(this.render_bottom_nav_html());
		this.bind_bottom_nav_events();
	}

	list_has_filters(key) {
		const L = this.state.lists[key];
		const default_scope = Bodega.list_defaults(key).scope;
		return !!((L.search || "").trim() || L.date_from || L.date_to || L.scope !== default_scope);
	}

	stats() {
		return (this.state.queue && this.state.queue.stats) || {};
	}

	render_kpis_html() {
		const stats = this.stats();
		const meta = Bodega.bucket_meta();
		const scope = this.state.lists.home.scope;
		const order = ["con_faltantes", "en_alistamiento", "pendientes", "listos"];
		const cards = order
			.map((bucket) => {
				const count = stats[bucket] || 0;
				return `
					<button type="button" class="fg-kpi fg-kpi--${bucket} ${scope === bucket ? "is-active" : ""}" data-bucket="${bucket}" aria-pressed="${scope === bucket}">
						<div class="fg-kpi-icon">${icon(meta[bucket].icon)}</div>
						<div class="fg-kpi-number">${count}</div>
						<div class="fg-kpi-label">${meta[bucket].label}</div>
						<span class="fg-kpi-link">${__("Ver pedidos")} ${icon("chevron-right", "fg-icon-sm")}</span>
					</button>
				`;
			})
			.join("");
		return `<div class="fg-kpis">${cards}</div>`;
	}

	render_list_toolbar_html(key) {
		const L = this.state.lists[key];
		const d = L.data || {};
		const esc = frappe.utils.escape_html;
		const scope_options = Bodega.scope_options(key);
		const scope_select = scope_options.length
			? `<label class="fg-q-field fg-q-field--scope">
					<span class="fg-q-field-label">${__("Estado")}</span>
					<select class="fg-q-scope" aria-label="${__("Estado")}">
						${scope_options
							.map((o) => `<option value="${o.value}" ${L.scope === o.value ? "selected" : ""}>${o.label}</option>`)
							.join("")}
					</select>
			   </label>`
			: "";
		const bulk_btn =
			key !== "history" && d.can_bulk_complete
				? `<button type="button" class="fg-cm-open-btn">${icon("circle-check-big")} <span>${__(
						"COMPLETAR PEDIDOS EN ALISTAMIENTO"
				  )}</span></button>`
				: "";
		return `
			<div class="fg-q-toolbar" role="search">
				<div class="fg-orders-search-wrap fg-q-search-wrap">
					${icon("search", "fg-orders-search-icon")}
					<input type="search" class="fg-orders-search" data-list="${key}" placeholder="${__(
						"Buscar por cliente, número de pedido o Pick List..."
					)}" aria-label="${__("Buscar pedidos por cliente, número de pedido o Pick List")}" value="${esc(L.search || "")}" maxlength="100" autocomplete="off">
					<button type="button" class="fg-bodega-search-clear ${L.search ? "is-visible" : ""}" title="${__("Limpiar búsqueda")}">${icon(
						"x",
						"fg-icon-sm"
					)}</button>
				</div>
				<label class="fg-q-field fg-q-field--date">
					<span class="fg-q-field-label">${icon("calendar", "fg-icon-sm")} ${__("Desde")}</span>
					<input type="date" class="fg-q-date-from" aria-label="${__("Fecha desde")}" value="${esc(L.date_from || "")}">
				</label>
				<label class="fg-q-field fg-q-field--date">
					<span class="fg-q-field-label">${icon("calendar", "fg-icon-sm")} ${__("Hasta")}</span>
					<input type="date" class="fg-q-date-to" aria-label="${__("Fecha hasta")}" value="${esc(L.date_to || "")}">
				</label>
				${scope_select}
				<button type="button" class="fg-q-clear" ${this.list_has_filters(key) ? "" : "disabled"}>${icon("x", "fg-icon-sm")} ${__(
			"Limpiar filtros"
		)}</button>
				${bulk_btn}
			</div>
		`;
	}

	list_title(key) {
		const L = this.state.lists[key];
		const fmt = (v) => frappe.datetime.str_to_user(v);
		let dates = "";
		if (L.date_from && L.date_to) dates = __("del {0} al {1}", [fmt(L.date_from), fmt(L.date_to)]);
		else if (L.date_from) dates = __("desde el {0}", [fmt(L.date_from)]);
		else if (L.date_to) dates = __("hasta el {0}", [fmt(L.date_to)]);
		if (key === "history") {
			return {
				title: dates ? __("Alistamientos finalizados {0}", [dates]) : __("Alistamientos finalizados"),
				subtitle: __("Pedidos completados, más recientes primero"),
			};
		}
		const subtitles = {
			activos: __("Pendientes, en alistamiento y con faltantes · primero los faltantes y los más antiguos"),
			pendientes: __("Pendientes de iniciar alistamiento · más antiguos primero"),
			en_alistamiento: __("En alistamiento · más antiguos primero"),
			con_faltantes: __("Con faltantes pendientes · más antiguos primero"),
			listos: __("Pedidos completados (histórico) · más recientes primero"),
			todos: __("Activos primero; luego los completados (histórico)"),
		};
		return {
			title: dates ? __("Pedidos {0}", [dates]) : __("Pedidos por gestionar"),
			subtitle: subtitles[L.scope] || "",
		};
	}

	render_list_results_html(key) {
		const L = this.state.lists[key];
		const d = L.data || { rows: [], total: 0, counts: {}, page: 1, page_count: 1 };
		const meta = Bodega.bucket_meta();
		const heading = this.list_title(key);
		const start = d.total ? (d.page - 1) * d.page_length + 1 : 0;
		const end = d.total ? start + d.rows.length - 1 : 0;
		const showing = d.total
			? __("Mostrando {0} – {1} de {2} pedidos", [start, end, d.total])
			: __("0 pedidos");

		let chips = "";
		if (key !== "history") {
			const counts = d.counts || {};
			const keys = ["activos", "pendientes", "en_alistamiento", "con_faltantes"];
			if (L.scope === "listos" || L.scope === "todos") keys.push(L.scope);
			chips = `<div class="fg-q-chips" role="tablist">${keys
				.map((k) => {
					const label =
						k === "activos"
							? __("Todos activos")
							: k === "todos"
							? __("Todos")
							: meta[k]
							? meta[k].label
							: k;
					const count = k === "todos" ? (counts.activos || 0) + (counts.listos || 0) : counts[k] || 0;
					return `<button type="button" role="tab" class="fg-q-chip ${L.scope === k ? "is-active" : ""}" data-scope="${k}" aria-selected="${
						L.scope === k
					}">${label} (${count})</button>`;
				})
				.join("")}</div>`;
		}

		let rows_html;
		if (d.rows.length) {
			rows_html = d.rows
				.map((pl) => {
					if (key === "orders") return this.render_orders_card(pl, pl.bucket);
					if (key === "history") return this.render_history_card(pl);
					return this.render_qrow(pl);
				})
				.join("");
		} else {
			const filtered = this.list_has_filters(key);
			let message;
			if (key === "history") message = __("No hay alistamientos finalizados que coincidan.");
			else if (filtered) message = __("No hay pedidos que coincidan.");
			else message = __("No hay pedidos por gestionar. ¡Todo al día!");
			rows_html = `<div class="fg-q-empty">${icon(key === "history" ? "clock" : "clipboard-list")}<div>${message}</div>${
				filtered ? `<button type="button" class="fg-q-clear fg-q-clear--inline">${__("Limpiar filtros")}</button>` : ""
			}</div>`;
		}

		return `
			<div class="fg-q-head">
				<div>
					<h2 class="fg-section-title">${heading.title}</h2>
					<div class="fg-section-date">${heading.subtitle}</div>
				</div>
				<div class="fg-q-showing" aria-live="polite">${showing}</div>
			</div>
			${chips}
			<div class="fg-q-rows">${rows_html}</div>
			${this.render_list_pagination_html(key, d)}
			<div class="fg-q-spinner" aria-hidden="true"><span></span></div>
		`;
	}

	render_qrow(pl) {
		const bucket = pl.bucket;
		const meta = Bodega.bucket_meta()[bucket];
		const esc = frappe.utils.escape_html;
		const pedido = pl.commercial_name || pl.sales_order || pl.name;
		const customer = pl.customer_name || pl.customer || __("Sin cliente");
		const buttons = {
			pendientes: [__("INICIAR"), "fg-qrow-btn--primary"],
			en_alistamiento: [__("CONTINUAR"), "fg-qrow-btn--warning"],
			con_faltantes: [__("VER FALTANTES"), "fg-qrow-btn--danger"],
			listos: [__("VER DETALLE"), "fg-qrow-btn--success"],
		};
		const [label, cls] = buttons[bucket] || buttons.listos;
		const created = pl.creation ? frappe.datetime.str_to_user(pl.creation.slice(0, 10)) : "";
		return `
			<div class="fg-qrow fg-qrow--${bucket}" data-name="${esc(pl.name)}" data-bucket="${bucket}" role="button" tabindex="0">
				<div class="fg-qrow-icon">${icon(meta.icon)}</div>
				<div class="fg-qrow-main">
					<div class="fg-qrow-id">${esc(pedido)}</div>
					<div class="fg-qrow-customer">${esc(customer)}</div>
				</div>
				<div class="fg-qrow-meta">
					<span>${icon("package", "fg-icon-sm")} ${pl.item_count} ${pl.item_count === 1 ? __("producto") : __("productos")}</span>
					<span class="fg-qrow-sub">${esc(pl.name)}${created ? " · " + created : ""}</span>
				</div>
				<span class="fg-orders-badge fg-orders-badge--${bucket}">${meta.label}</span>
				<button type="button" class="fg-qrow-btn ${cls}">${label}</button>
			</div>
		`;
	}

	render_list_pagination_html(key, d) {
		const L = this.state.lists[key];
		const page = d.page || 1;
		const count = d.page_count || 1;
		const pages = [];
		const add = (p) => pages.push(p);
		const visible = new Set([1, count, page - 1, page, page + 1]);
		let last = 0;
		for (let p = 1; p <= count; p++) {
			if (!visible.has(p)) continue;
			if (p - last > 1) add("…");
			add(p);
			last = p;
		}
		const buttons = pages
			.map((p) =>
				p === "…"
					? `<span class="fg-q-page-gap">…</span>`
					: `<button type="button" class="fg-q-page ${p === page ? "is-active" : ""}" data-page="${p}" ${
							p === page ? 'aria-current="page"' : ""
					  }>${p}</button>`
			)
			.join("");
		return `
			<div class="fg-q-pagination">
				<label class="fg-q-page-length-wrap">${__("Pedidos por página")}:
					<select class="fg-q-page-length">${[20, 50, 100]
						.map((n) => `<option value="${n}" ${L.page_length === n ? "selected" : ""}>${n}</option>`)
						.join("")}</select>
				</label>
				<div class="fg-q-pages" role="navigation" aria-label="${__("Paginación")}">
					<button type="button" class="fg-q-page fg-q-page--prev" data-page="${page - 1}" ${page <= 1 ? "disabled" : ""} aria-label="${__(
			"Anterior"
		)}">${icon("chevron-left")}</button>
					${buttons}
					<button type="button" class="fg-q-page fg-q-page--next" data-page="${page + 1}" ${
			page >= count ? "disabled" : ""
		} aria-label="${__("Siguiente")}">${icon("chevron-right")}</button>
				</div>
			</div>
		`;
	}

	render_list_section_html(key) {
		const head = {
			orders: `
				<div class="fg-orders-head">
					<div class="fg-orders-icon">${icon("clipboard-list")}</div>
					<div>
						<div class="fg-orders-title">${__("Pedidos")}</div>
						<div class="fg-orders-subtitle">${__("Gestiona y da seguimiento a todos los pedidos")}</div>
					</div>
				</div>`,
			history: `
				<div class="fg-history-head">
					<div class="fg-history-icon">${icon("clock")}</div>
					<div>
						<div class="fg-history-title">${__("Historial")}</div>
						<div class="fg-history-subtitle">${__("Alistamientos ya finalizados")}</div>
					</div>
				</div>`,
		};
		const L = this.state.lists[key];
		return `
			<div class="fg-q fg-q--${key}" data-list="${key}">
				${key === "home" ? this.render_kpis_html() : head[key]}
				${this.render_list_toolbar_html(key)}
				<div class="fg-q-results ${L.loading ? "is-loading" : ""}" data-list="${key}" aria-busy="${L.loading ? "true" : "false"}">
					${this.render_list_results_html(key)}
				</div>
			</div>
		`;
	}

	render_home_html() {
		return this.render_list_section_html("home");
	}

	render_orders_html() {
		return this.render_list_section_html("orders");
	}

	render_history_html() {
		return this.render_list_section_html("history");
	}

	bind_home_events() {
		this.bind_list_events("home");
	}

	bind_orders_events() {
		this.bind_list_events("orders");
	}

	bind_history_events() {
		this.bind_list_events("history");
	}

	bind_list_events(key) {
		const L = this.state.lists[key];
		const $q = this.$body.find(`.fg-q[data-list="${key}"]`);
		const reload = () => {
			L.page = 1;
			this.load_list(key, { partial: true });
		};
		this._search_timers = this._search_timers || {};

		$q.find(".fg-orders-search").on("input", (e) => {
			L.search = $(e.currentTarget).val();
			$q.find(".fg-bodega-search-clear").toggleClass("is-visible", !!L.search.trim());
			$q.find(".fg-q-clear").prop("disabled", !this.list_has_filters(key));
			clearTimeout(this._search_timers[key]);
			this._search_timers[key] = setTimeout(reload, 350); // debounce
		});
		$q.find(".fg-orders-search").on("keydown", (e) => {
			if (e.key === "Enter") {
				clearTimeout(this._search_timers[key]);
				reload();
			}
		});
		$q.find(".fg-bodega-search-clear").on("click", () => {
			L.search = "";
			$q.find(".fg-orders-search").val("");
			$q.find(".fg-bodega-search-clear").removeClass("is-visible");
			clearTimeout(this._search_timers[key]);
			reload();
		});
		const on_date = (field) => (e) => {
			const value = $(e.currentTarget).val() || "";
			const other = field === "date_from" ? L.date_to : L.date_from;
			const from = field === "date_from" ? value : other;
			const to = field === "date_from" ? other : value;
			if (from && to && from > to) {
				frappe.show_alert({ message: __("La fecha «Desde» no puede ser posterior a «Hasta»."), indicator: "orange" }, 4);
				$(e.currentTarget).val(L[field] || "");
				return;
			}
			L[field] = value;
			reload();
		};
		$q.find(".fg-q-date-from").on("change", on_date("date_from"));
		$q.find(".fg-q-date-to").on("change", on_date("date_to"));
		$q.find(".fg-q-scope").on("change", (e) => {
			L.scope = $(e.currentTarget).val();
			reload();
		});
		$q.on("click", ".fg-q-clear", () => {
			const fresh = Bodega.list_defaults(key);
			Object.assign(L, { scope: fresh.scope, search: "", date_from: "", date_to: "", page: 1 });
			clearTimeout(this._search_timers[key]);
			this.render_body();
			this.load_list(key, { partial: true });
		});
		$q.on("click", ".fg-kpi", (e) => {
			const bucket = $(e.currentTarget).data("bucket");
			L.scope = L.scope === bucket ? "activos" : bucket;
			reload();
		});
		$q.on("click", ".fg-q-chip", (e) => {
			L.scope = $(e.currentTarget).data("scope");
			reload();
		});
		$q.on("click", ".fg-q-page", (e) => {
			const page = parseInt($(e.currentTarget).data("page"), 10);
			if (!page || page < 1 || $(e.currentTarget).prop("disabled")) return;
			L.page = page;
			this.load_list(key, { partial: true }).then(() => {
				const top = $q.find(".fg-q-results").offset();
				if (top && window.scrollY > top.top) window.scrollTo({ top: top.top - 80, behavior: "smooth" });
			});
		});
		$q.on("change", ".fg-q-page-length", (e) => {
			L.page_length = parseInt($(e.currentTarget).val(), 10) || 20;
			reload();
		});
		const open = ($row) => this.open_pick_list_from(key, $row.data("name"), $row.data("bucket") || "listos");
		$q.on("click", ".fg-qrow, .fg-orders-card, .fg-history-card", (e) => open($(e.currentTarget)));
		$q.on("keydown", ".fg-qrow", (e) => {
			if (e.key === "Enter" || e.key === " ") {
				e.preventDefault();
				open($(e.currentTarget));
			}
		});
		$q.find(".fg-cm-open-btn").on("click", () => this.open_bulk_complete());
	}

	open_bulk_complete() {
		if (this.bulk && this.bulk.is_open()) return;
		this.bulk = new fabergray_erp.BodegaCompletadoMasivo(this);
	}


	open_pick_list(pick_list, bucket) {
		if (bucket === "pendientes") {
			this.set_shell_busy(true);
			this.call("start_picking", { name: pick_list })
				.then(() => this.load_detail(pick_list))
				.catch(() => {
					this.state.view = "list";
					this.state.pick_list = null;
					return this.load_queue();
				})
				.finally(() => this.set_shell_busy(false));
		} else {
			this.load_detail(pick_list);
		}
	}

	// -------------------------------------------------------------------
	// Pedidos -- all Pick Lists visible to the user (get_queue()'s four
	// buckets, no date restriction), filterable by chip and free-text
	// search, paginated client-side. Fully isolated from Inicio: its own
	// card renderer (render_orders_card, not render_queue_card) and its
	// own fg-orders-* CSS namespace -- restyling Pedidos can never affect
	// Inicio, Faltantes or Historial, and vice versa. Only get_queue() is
	// shared as a data source (already the case before this redesign).
	// -------------------------------------------------------------------
	// Pedidos' own card markup -- deliberately not render_queue_card(). Same
	// underlying Pick List fields, same click target (open_pick_list_from),
	// but its own fg-orders-card-* classes so nothing here can ever change
	// how Inicio looks.
	render_orders_card(pl, bucket) {
		const meta = Bodega.bucket_meta()[bucket];
		const pedido_label = pl.commercial_name || pl.sales_order || pl.name;
		const customer = pl.customer ? frappe.utils.escape_html(pl.customer) : __("Sin cliente");
		const started_line =
			bucket !== "pendientes" && pl.fg_started_by
				? `<div class="fg-orders-card-meta">${icon("user", "fg-icon-sm")} ${__(
						"Iniciado por"
				  )} ${frappe.utils.escape_html(pl.fg_started_by)}</div>`
				: "";

		let button_label = __("VER DETALLE");
		let button_class = "fg-orders-card-btn--success";
		if (bucket === "pendientes") {
			button_label = __("INICIAR ALISTAMIENTO");
			button_class = "fg-orders-card-btn--primary";
		} else if (bucket === "en_alistamiento") {
			button_label = __("CONTINUAR");
			button_class = "fg-orders-card-btn--warning";
		} else if (bucket === "con_faltantes") {
			button_label = __("VER FALTANTES");
			button_class = "fg-orders-card-btn--danger";
		}

		return `
			<div class="fg-orders-card fg-orders-card--${bucket}" data-name="${frappe.utils.escape_html(
			pl.name
		)}" data-bucket="${bucket}">
				<div class="fg-orders-card-main">
					<div class="fg-orders-card-icon fg-orders-card-icon--${bucket}">${icon(meta.icon)}</div>
					<div>
						<div class="fg-orders-card-id">${__("PEDIDO")} #${frappe.utils.escape_html(pedido_label)}</div>
						<div class="fg-orders-card-customer">${customer}</div>
					</div>
				</div>
				<div class="fg-orders-card-info">
					<div class="fg-orders-card-meta">${icon("package", "fg-icon-sm")} ${pl.item_count} ${
			pl.item_count === 1 ? __("producto") : __("productos")
		}</div>
					${started_line}
				</div>
				<div class="fg-orders-card-progress">
					<span class="fg-orders-badge fg-orders-badge--${bucket}">${meta.label}</span>
					${orders_progress_markup(bucket)}
				</div>
				<button type="button" class="fg-orders-card-btn ${button_class}">${button_label} ${icon(
			"chevron-right",
			"fg-icon-sm"
		)}</button>
			</div>
		`;
	}

	// -------------------------------------------------------------------
	// Faltantes -- get_shortages(), fetched once per section entry/refresh,
	// filtered client-side by status chip and free-text search, paginated.
	// Fully isolated: its own fg-shortages-* CSS namespace and its own card
	// renderer (render_shortages_card) -- never reuses Pedidos'/Historial's
	// classes. reported_by_fullname is read as-is from get_shortages(),
	// already resolved server-side; no extra user lookup added here.
	// -------------------------------------------------------------------
	static shortage_status_meta() {
		return {
			Abierto: { slug: "abierto", label: __("Abierto"), icon: "triangle-alert" },
			"En Proceso": { slug: "en_proceso", label: __("En proceso"), icon: "clock" },
			Resuelto: { slug: "resuelto", label: __("Resuelto"), icon: "circle-check-big" },
		};
	}

	get_filtered_shortages() {
		const reports = this.state.shortages || [];
		const active_filter = this.state.shortages_filter || "todos";
		let items = active_filter === "todos" ? reports : reports.filter((r) => r.status === active_filter);

		const search = (this.state.shortages_search || "").trim().toLowerCase();
		if (search) {
			items = items.filter((r) => {
				const haystack = [r.commercial_name, r.sales_order, r.item_name, r.item_code]
					.filter(Boolean)
					.join(" ")
					.toLowerCase();
				return haystack.includes(search);
			});
		}
		return items;
	}

	render_shortages_html() {
		const chip_html = this.render_shortages_chips_html();
		const filtered = this.get_filtered_shortages();
		const paged = paginate(filtered, this.state.shortages_page, PAGE_SIZE);
		this.state.shortages_page = paged.page;

		const cards_html = paged.page_items.length
			? paged.page_items.map((r) => this.render_shortages_card(r)).join("")
			: `<div class="fg-shortages-empty">${__("No hay faltantes que coincidan.")}</div>`;

		return `
			<div class="fg-shortages-head">
				<div class="fg-shortages-icon">${icon("triangle-alert")}</div>
				<div>
					<div class="fg-shortages-title">${__("Faltantes")}</div>
					<div class="fg-shortages-subtitle">${__("Reportes de faltante y su estado de resolución")}</div>
				</div>
			</div>
			<div class="fg-shortages-toolbar">
				<div class="fg-shortages-search-wrap">
					${icon("search", "fg-shortages-search-icon")}
					<input type="text" class="fg-shortages-search" placeholder="${__(
						"Buscar pedido o producto..."
					)}" value="${frappe.utils.escape_html(this.state.shortages_search || "")}">
				</div>
			</div>
			<div class="fg-shortages-tabs">${chip_html}</div>
			<div class="fg-shortages-cards">${cards_html}</div>
			<div class="fg-shortages-pagination">${this.render_shortages_pagination_html(
				paged.total,
				paged.page,
				paged.page_count
			)}</div>
		`;
	}

	render_shortages_chips_html() {
		const reports = this.state.shortages || [];
		const statuses = ["Abierto", "En Proceso", "Resuelto"];
		const status_meta = Bodega.shortage_status_meta();
		const active_filter = this.state.shortages_filter || "todos";
		return ["todos", ...statuses]
			.map((key) => {
				const label = key === "todos" ? __("Todos") : status_meta[key].label;
				const icon_name = key === "todos" ? "layout-grid" : status_meta[key].icon;
				const count = key === "todos" ? reports.length : reports.filter((r) => r.status === key).length;
				return `<button type="button" class="fg-shortages-chip ${
					active_filter === key ? "is-active" : ""
				}" data-filter="${key}">${icon(icon_name, "fg-icon-sm")} ${label} (${count})</button>`;
			})
			.join("");
	}

	render_shortages_pagination_html(total, page, page_count) {
		if (!total) return "";
		const start = (page - 1) * PAGE_SIZE + 1;
		const end = Math.min(page * PAGE_SIZE, total);
		return `
			<div class="fg-shortages-pagination-info">${__("Mostrando {0} a {1} de {2} faltantes", [
			start,
			end,
			total,
		])}</div>
			<div class="fg-shortages-pagination-controls">
				<button type="button" class="fg-shortages-pagination-btn fg-shortages-pagination-prev" ${
					page <= 1 ? "disabled" : ""
				}>${icon("chevron-left")}</button>
				<span class="fg-shortages-pagination-page">${page}</span>
				<button type="button" class="fg-shortages-pagination-btn fg-shortages-pagination-next" ${
					page >= page_count ? "disabled" : ""
				}>${icon("chevron-right")}</button>
			</div>
		`;
	}

	render_shortages_card(r) {
		const status_meta = Bodega.shortage_status_meta()[r.status] || {
			slug: "abierto",
			label: r.status,
			icon: "triangle-alert",
		};
		const pedido_label = r.commercial_name || r.sales_order || null;
		return `
			<div class="fg-shortages-card fg-shortages-card--${status_meta.slug}" data-pick-list="${frappe.utils.escape_html(
			r.pick_list || ""
		)}">
				<div class="fg-shortages-card-main">
					<div class="fg-shortages-card-icon fg-shortages-card-icon--${status_meta.slug}">${icon(status_meta.icon)}</div>
					<div>
						<div class="fg-shortages-card-id">${
							pedido_label
								? __("PEDIDO") + " #" + frappe.utils.escape_html(pedido_label)
								: __("Sin pedido vinculado")
						}</div>
						<div class="fg-shortages-card-product">${frappe.utils.escape_html(r.item_name || r.item_code)}</div>
					</div>
				</div>
				<div class="fg-shortages-qty-grid">
					<div class="fg-shortages-qty-col">
						<div class="fg-shortages-qty-label">${__("Solicitado")}</div>
						<div class="fg-shortages-qty-value">${format_qty(r.qty_solicitada)}</div>
					</div>
					<div class="fg-shortages-qty-col">
						<div class="fg-shortages-qty-label">${__("Disponible")}</div>
						<div class="fg-shortages-qty-value">${format_qty(r.qty_disponible)}</div>
					</div>
					<div class="fg-shortages-qty-col fg-shortages-qty-col--danger">
						<div class="fg-shortages-qty-label">${__("Faltante")}</div>
						<div class="fg-shortages-qty-value">${format_qty(r.qty_faltante)}</div>
					</div>
				</div>
				<div class="fg-shortages-card-meta-block">
					<div class="fg-shortages-card-meta">${icon("hash", "fg-icon-sm")} ${__(
			"Código"
		)}: ${frappe.utils.escape_html(r.item_code || "—")}</div>
					<div class="fg-shortages-card-meta">${icon("clipboard-list", "fg-icon-sm")} ${__(
			"Motivo"
		)}: ${frappe.utils.escape_html(r.shortage_reason || "—")}</div>
					<div class="fg-shortages-card-meta">${icon("user", "fg-icon-sm")} ${__(
			"Reportado por"
		)} ${frappe.utils.escape_html(r.reported_by_fullname || "—")}</div>
					<div class="fg-shortages-card-meta">${icon("clock", "fg-icon-sm")} ${
			r.reported_on ? frappe.datetime.str_to_user(r.reported_on) : "—"
		}</div>
				</div>
				<div class="fg-shortages-card-status">
					<span class="fg-shortages-badge fg-shortages-badge--${status_meta.slug}">${frappe.utils.escape_html(
			r.status
		)}</span>
					${
						r.pick_list
							? `<button type="button" class="fg-shortages-card-btn fg-shortages-open-btn">${__(
									"VER PEDIDO"
							  )} ${icon("chevron-right", "fg-icon-sm")}</button>`
							: ""
					}
				</div>
			</div>
		`;
	}

	bind_shortages_events() {
		const rerender = () => {
			const filtered = this.get_filtered_shortages();
			const paged = paginate(filtered, this.state.shortages_page, PAGE_SIZE);
			this.state.shortages_page = paged.page;
			const cards_html = paged.page_items.length
				? paged.page_items.map((r) => this.render_shortages_card(r)).join("")
				: `<div class="fg-shortages-empty">${__("No hay faltantes que coincidan.")}</div>`;
			this.$body.find(".fg-shortages-cards").html(cards_html);
			this.$body
				.find(".fg-shortages-pagination")
				.html(this.render_shortages_pagination_html(paged.total, paged.page, paged.page_count));
		};

		this.$body.find(".fg-shortages-search").on("input", (e) => {
			this.state.shortages_search = $(e.currentTarget).val();
			this.state.shortages_page = 1;
			rerender();
		});

		this.$body.find(".fg-shortages-chip").on("click", (e) => {
			this.state.shortages_filter = $(e.currentTarget).data("filter");
			this.state.shortages_page = 1;
			this.render_body();
		});

		// Delegated on the stable containers -- survives rerender()'s .html()
		// swaps above without needing to be re-bound on every keystroke.
		this.$body.find(".fg-shortages-cards").on("click", ".fg-shortages-open-btn", (e) => {
			e.stopPropagation();
			const pick_list = $(e.currentTarget).closest(".fg-shortages-card").data("pick-list");
			if (pick_list) this.open_pick_list_from("shortages", pick_list, "con_faltantes");
		});
		this.$body.find(".fg-shortages-pagination").on("click", ".fg-shortages-pagination-prev", () => {
			this.state.shortages_page = Math.max(this.state.shortages_page - 1, 1);
			rerender();
		});
		this.$body.find(".fg-shortages-pagination").on("click", ".fg-shortages-pagination-next", () => {
			this.state.shortages_page = this.state.shortages_page + 1;
			rerender();
		});
	}

	// -------------------------------------------------------------------
	// Historial -- finished (docstatus=1) Pick Lists only, i.e. get_queue()
	// ["listos"] -- the same fetch Inicio/Pedidos already use, not a new
	// endpoint. Search/date filters are entirely client-side over that one
	// payload. Only fg_started_on is shown/filtered as a timestamp: there is
	// no reliable "finished at" field on Pick List (confirmed against its
	// doctype JSON -- no Date/Datetime field at all besides the standard
	// `modified`, which is a last-write timestamp, not a semantic
	// completion time, so it is deliberately never shown as one here).
	// -------------------------------------------------------------------
	// Fully isolated fg-history-* namespace and its own card renderer
	// (render_history_card already had its own name -- now also its own
	// classes) -- never reuses Pedidos'/Faltantes' classes. Only source is
	// get_queue()["listos"], same as before. modified is still never shown
	// as a completion timestamp -- Pick List has no reliable "finished at"
	// field (see original note this replaces, same reasoning holds).
	render_history_card(pl) {
		const pedido_label = pl.commercial_name || pl.sales_order || pl.name;
		const customer = pl.customer ? frappe.utils.escape_html(pl.customer) : __("Sin cliente");
		return `
			<div class="fg-history-card" data-name="${frappe.utils.escape_html(pl.name)}">
				<div class="fg-history-card-main">
					<div class="fg-history-card-icon">${icon("circle-check-big")}</div>
					<div>
						<div class="fg-history-card-id">${__("PEDIDO")} #${frappe.utils.escape_html(pedido_label)}</div>
						<div class="fg-history-card-customer">${customer}</div>
					</div>
				</div>
				<div class="fg-history-card-info">
					<div class="fg-history-card-meta">${icon("package", "fg-icon-sm")} ${pl.item_count} ${
			pl.item_count === 1 ? __("producto") : __("productos")
		}</div>
					${
						pl.fg_started_by
							? `<div class="fg-history-card-meta">${icon(
									"user",
									"fg-icon-sm"
							  )} ${__("Alistado por")} ${frappe.utils.escape_html(pl.fg_started_by)}</div>`
							: ""
					}
					${
						pl.fg_started_on
							? `<div class="fg-history-card-meta">${icon("clock", "fg-icon-sm")} ${__(
									"Inicio"
							  )}: ${frappe.datetime.str_to_user(pl.fg_started_on)}</div>`
							: ""
					}
				</div>
				<span class="fg-history-badge fg-history-badge--listo">${__("Listo")}</span>
				<button type="button" class="fg-history-card-btn fg-history-open-btn">${__("VER DETALLE")} ${icon(
			"chevron-right",
			"fg-icon-sm"
		)}</button>
			</div>
		`;
	}

	// -------------------------------------------------------------------
	// Más -- V1 menu: Inventario (read-only), Mi usuario, Ayuda. No
	// administrative configuration.
	// -------------------------------------------------------------------
	render_more_html() {
		switch (this.state.more_view) {
			case "inventory":
				return this.render_inventory_html();
			case "profile":
				return this.render_profile_html();
			case "help":
				return this.render_help_html();
			default:
				return this.render_more_menu_html();
		}
	}

	render_more_menu_html() {
		return `
			<div class="fg-section-head"><div class="fg-section-title">${__("Más")}</div></div>
			<div class="fg-more-menu">
				<button type="button" class="fg-more-menu-item" data-more="inventory">
					${icon("package")}<span>${__("Inventario")}</span>${icon("chevron-right", "fg-icon-sm")}
				</button>
				<button type="button" class="fg-more-menu-item" data-more="profile">
					${icon("user")}<span>${__("Mi usuario")}</span>${icon("chevron-right", "fg-icon-sm")}
				</button>
				<button type="button" class="fg-more-menu-item" data-more="help">
					${icon("circle-help")}<span>${__("Ayuda")}</span>${icon("chevron-right", "fg-icon-sm")}
				</button>
			</div>
		`;
	}

	render_more_subheader(title) {
		return `
			<div class="fg-more-subheader">
				<button type="button" class="fg-back-btn fg-more-back-btn">${icon("arrow-left")} ${__("Volver")}</button>
				<div class="fg-section-title">${title}</div>
			</div>
		`;
	}

	// Inventario: read-only. No Stock Entry, no adjustment control, no
	// write action anywhere in this markup -- get_inventory() itself only
	// ever reads Bin + Item (see api/bodega.py).
	render_inventory_html() {
		return `
			${this.render_more_subheader(__("Inventario"))}
			<input type="text" class="fg-inventory-search" placeholder="${__(
				"Buscar producto..."
			)}" value="${frappe.utils.escape_html(this.state.inventory_search || "")}">
			<div class="fg-inventory-list">${this.render_inventory_rows_html()}</div>
		`;
	}

	render_inventory_rows_html() {
		const items = this.state.inventory || [];
		const search = (this.state.inventory_search || "").trim().toLowerCase();
		const filtered = search
			? items.filter(
					(i) =>
						(i.item_name || "").toLowerCase().includes(search) || i.item_code.toLowerCase().includes(search)
			  )
			: items;
		if (!filtered.length) {
			return `<div class="fg-empty">${__("No hay productos que coincidan.")}</div>`;
		}
		return filtered
			.map(
				(i) => `
					<div class="fg-inventory-row">
						<div class="fg-inventory-row-main">
							<div class="fg-inventory-row-name">${frappe.utils.escape_html(i.item_name || i.item_code)}</div>
							<div class="fg-inventory-row-code">${frappe.utils.escape_html(i.item_code)} · ${frappe.utils.escape_html(
					i.warehouse
				)}</div>
						</div>
						<div class="fg-inventory-row-qty">
							<div><b>${format_qty(i.actual_qty)}</b> ${frappe.utils.escape_html(i.uom || "")}</div>
							<div class="fg-order-meta">${__("Disponible")}: ${format_qty(i.available_qty)}</div>
						</div>
					</div>
				`
			)
			.join("");
	}

	render_profile_html() {
		const fullname = frappe.session.user_fullname || frappe.session.user;
		return `
			${this.render_more_subheader(__("Mi usuario"))}
			<div class="fg-profile-card">
				<div class="fg-header-avatar fg-profile-avatar">${get_initials(fullname)}</div>
				<div class="fg-profile-name">${frappe.utils.escape_html(fullname)}</div>
				<div class="fg-profile-email">${frappe.utils.escape_html(frappe.session.user)}</div>
				<span class="fg-badge fg-badge--pendientes">${__("Bodega")}</span>
			</div>
		`;
	}

	render_help_html() {
		return `
			${this.render_more_subheader(__("Ayuda"))}
			<div class="fg-help-block">
				<p><b>${__("Inicio")}</b> — ${__(
			"KPIs y pedidos del día, con acceso rápido a iniciar o continuar un alistamiento."
		)}</p>
				<p><b>${__("Pedidos")}</b> — ${__("Todos los pedidos visibles para ti, filtrables por estado.")}</p>
				<p><b>${__("Faltantes")}</b> — ${__(
			"Reportes de faltante, filtrables por estado, con acceso al pedido relacionado."
		)}</p>
				<p><b>${__("Historial")}</b> — ${__(
			"Alistamientos ya finalizados, con búsqueda por pedido, cliente y fecha de inicio."
		)}</p>
				<p><b>${__("Inventario")}</b> — ${__("Existencias actuales de solo lectura para tu bodega.")}</p>
			</div>
		`;
	}

	bind_more_events() {
		if (this.state.more_view === "menu") {
			this.$body.find(".fg-more-menu-item").on("click", (e) => {
				const target = $(e.currentTarget).data("more");
				this.state.more_view = target;
				if (target === "inventory" && !this.state.inventory) {
					this.load_inventory();
					return;
				}
				this.render_body();
			});
			return;
		}

		this.$body.find(".fg-more-back-btn").on("click", () => {
			this.state.more_view = "menu";
			this.render_body();
		});

		if (this.state.more_view === "inventory") {
			this.$body.find(".fg-inventory-search").on("input", (e) => {
				this.state.inventory_search = $(e.currentTarget).val();
				this.$body.find(".fg-inventory-list").html(this.render_inventory_rows_html());
			});
		}
	}

	// -------------------------------------------------------------------
	// Commit 25.20.3 -- Hotfix 25.20.2's own window.scrollBy() fix did NOT
	// work (confirmed by the user): this Frappe Desk build renders every
	// Page's body inside `.main-section` (frappe/www/desk.html -- `<div
	// class="main-section"> ... <div id="body"></div> ... </div>`), and
	// frappe/public/scss/desk/main.scss gives that element `height: 100vh;
	// overflow: scroll; overflow-x: hidden;` -- per the CSS Overflow spec,
	// pairing a non-"visible" overflow-x with an "overflow-y: visible" on
	// the same box makes overflow-y COMPUTE to "auto", so `.main-section`
	// is genuinely the element that scrolls internally, and `window`
	// itself never scrolls at all in this Desk build. That is the real,
	// structurally-confirmed root cause of why the previous hotfix's fix
	// was a no-op against the wrong target -- not a timing issue.
	//
	// Rather than hardcode `.main-section` (fragile across Frappe
	// versions/themes), get_detail_scroll_container() discovers the real
	// scrollable ancestor at runtime: the first ancestor, walking up from
	// .fg-body, whose computed overflow-y is auto/scroll AND whose content
	// actually overflows (scrollHeight > clientHeight) -- falling back to
	// document.scrollingElement (the standard cross-browser way to address
	// "the page's own scroll") if none is found.
	get_detail_scroll_container() {
		let el = this.$body ? this.$body.get(0) : null;
		while (el && el !== document.documentElement) {
			const style = window.getComputedStyle(el);
			if ((style.overflowY === "auto" || style.overflowY === "scroll") && el.scrollHeight > el.clientHeight) {
				return el;
			}
			el = el.parentElement;
		}
		return document.scrollingElement || document.documentElement;
	}

	// Anchor identity is `row.row_name` -- the real Pick List Item child
	// row name, already the `data-row` attribute on every .fg-item-card
	// (render_item_card() below) -- never a visual index, which could
	// point at a different product if the server ever returns rows in a
	// different order. `this.last_changed_row` is the same field
	// render_item_card()'s own (pre-existing, unrelated) flash-highlight
	// check reads -- set by sync_row() and open_report_shortage_dialog()'s
	// primary_action right before they call load_detail() to re-sync from
	// the server. Also captures the container's own raw scrollTop as a
	// fallback (see restore below) for the rare case where that exact row
	// can no longer be found after the render.
	capture_detail_scroll_anchor() {
		if (!this.$body) return null;
		const container = this.get_detail_scroll_container();
		const container_scroll_top = container.scrollTop;
		const row_name = this.last_changed_row;
		const el = row_name ? this.find_item_card_el(row_name) : null;
		if (!el) return { row_name: null, anchor_top: null, container_scroll_top };
		const container_top = container === document.scrollingElement ? 0 : container.getBoundingClientRect().top;
		return {
			row_name,
			anchor_top: el.getBoundingClientRect().top - container_top,
			container_scroll_top,
		};
	}

	// Waits two animation frames before measuring/correcting -- not
	// immediately after this.$body.html() -- since Frappe Desk's own
	// chrome can still recompute layout on the frame right after a large
	// DOM swap; two frames is the standard, safe way to measure
	// post-layout geometry without depending on any one particular Desk
	// internal event.
	restore_detail_scroll_anchor(ctx) {
		if (!ctx) return;
		requestAnimationFrame(() => {
			requestAnimationFrame(() => {
				const container = this.get_detail_scroll_container();
				if (ctx.row_name) {
					const el = this.find_item_card_el(ctx.row_name);
					if (el) {
						const container_top =
							container === document.scrollingElement ? 0 : container.getBoundingClientRect().top;
						const new_top = el.getBoundingClientRect().top - container_top;
						const delta = new_top - ctx.anchor_top;
						if (delta) container.scrollTop += delta;
						return;
					}
				}
				// Fallback: the row is gone for some reason -- restore the
				// raw scrollTop instead of jumping to the top.
				if (container.scrollTop !== ctx.container_scroll_top) {
					container.scrollTop = ctx.container_scroll_top;
				}
			});
		});
	}

	find_item_card_el(row_name) {
		if (!row_name || !this.$body) return null;
		const cards = this.$body.get(0).querySelectorAll(".fg-item-card");
		for (const el of cards) {
			if (el.dataset.row === row_name) return el;
		}
		return null;
	}

	// -------------------------------------------------------------------
	// Detail / picking view -- unchanged content and behaviour (including
	// the qty stepper below), only the back button now returns to
	// return_section instead of always going to Inicio.
	// -------------------------------------------------------------------
	render_detail_html() {
		const detail = this.state.detail;
		if (!detail) return "";

		const is_open = detail.docstatus === 0;
		// HOTFIX cantidades divididas: one card per COMMERCIAL line (Sales
		// Order line); its internal rows are shown on demand inside the card.
		const rows = commercial_rows(detail);
		const picked_lines = rows.filter((r) => flt(r.qty_alistada) >= flt(r.qty_solicitada)).length;
		const pct = rows.length ? Math.round((picked_lines / rows.length) * 100) : 0;
		const pedido_label = detail.commercial_name || detail.sales_order || detail.name;

		const started_banner = detail.fg_started_by
			? `
				<div class="fg-started-banner">
					${icon("user")} ${__("Alistamiento iniciado por")} <b>${frappe.utils.escape_html(detail.fg_started_by)}</b>
					<span class="fg-started-banner-time">${
						detail.fg_started_on ? frappe.datetime.str_to_user(detail.fg_started_on) : ""
					}</span>
				</div>
			`
			: "";

		const done_banner = !is_open
			? `<div class="fg-done-banner">${icon("circle-check-big")} ${__("Pedido alistado correctamente")}</div>`
			: "";

		const subtitle_parts = [];
		if (detail.customer) subtitle_parts.push(frappe.utils.escape_html(detail.customer));
		// Fase 28.4A.3 -- multi-warehouse order: no parent_warehouse, show its lines' warehouses.
		const warehouse_label = detail.parent_warehouse || (detail.warehouses || []).join(", ");
		if (warehouse_label) subtitle_parts.push(frappe.utils.escape_html(warehouse_label));

		this.last_changed_row = null;

		return `
			<div class="fg-detail-top">
				<div>
					<button type="button" class="fg-back-btn">${icon("arrow-left")} ${__("Volver a pedidos")}</button>
					<div class="fg-detail-heading">
						<div class="fg-detail-title">${__("PEDIDO")} #${frappe.utils.escape_html(pedido_label)}</div>
						<div class="fg-detail-subtitle">${subtitle_parts.join(" · ") || "—"}</div>
					</div>
				</div>
				${started_banner}${done_banner}
			</div>

			${render_invoiced_with_shortage_html(detail)}
			${render_order_observations_html(detail.order_observations)}

			<div class="fg-progress-card">
				<div>
					<div class="fg-progress-card-head">${__("Progreso del alistamiento")}</div>
					<div class="fg-progress-card-count">${picked_lines} / ${rows.length} <small>${__("productos")}</small></div>
				</div>
				<div class="fg-progress-card-bar">
					<div class="fg-progress-track"><div class="fg-progress-fill" style="--fg-progress-width:${pct}%"></div></div>
				</div>
				<div class="fg-progress-card-pct">${pct}%</div>
			</div>

			<div class="fg-item-cards">${rows.map((row) => this.render_item_card(row, is_open)).join("")}</div>

			${
				is_open
					? `
				<div class="fg-finish-bar">
					<button type="button" class="fg-finish-btn">${icon("circle-check-big")} ${__("TERMINAR ALISTAMIENTO")}</button>
					<div class="fg-finish-note">${icon("lock", "fg-icon-sm")} ${__(
							"Se validarán cantidades y faltantes antes de finalizar"
					  )}</div>
				</div>
			`
					: ""
			}
		`;
	}

	bind_detail_events() {
		const is_open = this.state.detail && this.state.detail.docstatus === 0;
		this.$body.find(".fg-back-btn").on("click", () => this.back_to_list());
		if (is_open) {
			this.bind_item_card_events();
			this.$body.find(".fg-finish-btn").on("click", () => this.finish_picking());
		}
	}

	render_item_card(row, is_open) {
		const solicitada = flt(row.qty_solicitada);
		const disponible = flt(row.qty_disponible);
		const alistada = flt(row.qty_alistada);
		const uom = row.uom || "";
		const complete = solicitada > 0 ? alistada >= solicitada : true;
		const shortfall = Math.max(solicitada - alistada, 0);
		const disponible_short = disponible < solicitada;
		const flash = row.row_name === this.last_changed_row ? "fg-row-flash" : "";

		let status_html;
		if (row.has_shortage_report) {
			status_html = `<span class="fg-status-pill fg-status-pill--warn">${icon("triangle-alert", "fg-icon-sm")} ${__(
				"Faltante reportado"
			)}</span>`;
		} else if (complete) {
			status_html = `<span class="fg-status-pill fg-status-pill--ok">${icon("circle-check-big", "fg-icon-sm")} ${__(
				"Completo"
			)}</span>`;
		} else if (is_open) {
			status_html = `
				<span class="fg-status-pill fg-status-pill--warn">${icon("triangle-alert", "fg-icon-sm")} ${__("Faltan")} ${format_qty(
				shortfall
			)} ${uom}</span>
				<button type="button" class="fg-btn fg-btn--danger-sm fg-report-shortage-btn">${__("REPORTAR FALTANTE")}</button>
			`;
		} else {
			status_html = `<span class="fg-status-pill fg-status-pill--warn">${icon("triangle-alert", "fg-icon-sm")} ${__(
				"Faltan"
			)} ${format_qty(shortfall)} ${uom}</span>`;
		}

		const qty_cols = `
			<div class="fg-qty-cols-mobile">
				<div class="fg-qty-col">
					<div class="fg-qty-col-label">${__("Solicitado")}</div>
					<div class="fg-qty-col-value">${format_qty(solicitada)}</div>
					<div class="fg-qty-col-unit">${uom}</div>
				</div>
				<div class="fg-qty-col">
					<div class="fg-qty-col-label">${__("Disponible")}</div>
					<div class="fg-qty-col-value ${disponible_short ? "fg-qty-col-value--short" : "fg-qty-col-value--ok"}">${format_qty(
			disponible
		)}</div>
					<div class="fg-qty-col-unit">${uom}</div>
				</div>
				<div class="fg-qty-col fg-qty-col-alistado-desktop-only">
					<div class="fg-qty-col-label">${__("Alistado")}</div>
					<div class="fg-qty-col-value">${format_qty(alistada)}</div>
					<div class="fg-qty-col-unit">${uom}</div>
				</div>
			</div>
		`;

		const control_html = is_open
			? `
				<div class="fg-stepper-label-mobile">${__("Alistado")}</div>
				<div class="fg-stepper">
					<button type="button" class="fg-stepper-btn fg-stepper-minus" ${alistada <= 0 ? "disabled" : ""}>${icon(
					"minus"
			  )}</button>
					<input type="number" inputmode="decimal" class="fg-stepper-input" value="${alistada}" min="0">
					<button type="button" class="fg-stepper-btn fg-stepper-plus" ${
						solicitada > 0 && alistada >= solicitada ? "disabled" : ""
					}>${icon("plus")}</button>
				</div>
			`
			: `<div class="fg-item-readonly"><small>${__("Alistado")}</small>${format_qty(alistada)} ${uom}</div>`;

		return `
			<div class="fg-item-card ${flash}" data-row="${frappe.utils.escape_html(row.row_name)}">
				<div class="fg-item-identity">
					<div class="fg-item-thumb">${icon("package")}</div>
					<div>
						<div class="fg-item-name">${frappe.utils.escape_html(row.item_name || row.item_code)}</div>
						<div class="fg-item-code">${frappe.utils.escape_html(row.item_code)}</div>
						${uom ? `<span class="fg-item-uom">${frappe.utils.escape_html(uom)}</span>` : ""}
						${render_commercial_hint(row)}
					</div>
				</div>
				${qty_cols}
				${render_assignments_html(row)}
				${control_html}
				<div class="fg-item-status">${status_html}</div>
			</div>
		`;
	}

	bind_item_card_events() {
		this.$body.find(".fg-item-card").each((i, el) => {
			const $card = $(el);
			const row_name = $card.data("row");
			const $input = $card.find(".fg-stepper-input");

			$card.find(".fg-stepper-minus").on("click", () => {
				const current = this.desired_qty.has(row_name) ? this.desired_qty.get(row_name) : flt($input.val());
				this.request_picked_qty(row_name, Math.max(current - 1, 0), $card);
			});
			$card.find(".fg-stepper-plus").on("click", () => {
				const current = this.desired_qty.has(row_name) ? this.desired_qty.get(row_name) : flt($input.val());
				this.request_picked_qty(row_name, current + 1, $card);
			});
			$input.on("change", () => {
				this.request_picked_qty(row_name, Math.max(flt($input.val()), 0), $card);
			});
			$card.find(".fg-report-shortage-btn").on("click", () => {
				this.open_report_shortage_dialog(row_name, $card);
			});
		});
	}

	// -------------------------------------------------------------------
	// Qty-stepper coalescing -- unchanged (approved separately). A burst of
	// +/- clicks on one row must never be silently dropped and must never
	// queue up N serial requests either. At most one set_picked_qty request
	// is in flight per row_name at any time; extra clicks that land while
	// that request is in flight only update desired_qty (and the on-screen
	// input, optimistically) -- they do not start a second request. When
	// the in-flight request resolves, we compare what THIS request just
	// sent against the *current* desired_qty: if the user asked for
	// something else in the meantime, we immediately re-sync straight to
	// that latest value (skipping whatever intermediate values were
	// requested and abandoned along the way). Only once server and
	// desired_qty agree do we do the one full load_detail() refresh. Other
	// rows are completely unaffected -- the lock is per row_name, never
	// global.
	// -------------------------------------------------------------------
	request_picked_qty(row_name, qty, $card) {
		qty = Math.max(flt(qty), 0);
		this.desired_qty.set(row_name, qty);
		this.update_stepper_display(row_name, qty, $card);

		if (this.inflight_rows.has(row_name)) {
			// A request for this row is already in flight; it will pick up
			// this newer desired_qty itself once it resolves (see below).
			return;
		}
		this.sync_row(row_name, $card);
	}

	sync_row(row_name, $card) {
		const sent_qty = this.desired_qty.get(row_name);
		if (sent_qty === undefined) return;

		this.inflight_rows.add(row_name);
		$card.addClass("fg-row-syncing");

		// HOTFIX: a commercial line's total -- the backend distributes it over
		// the line's internal rows (set_group_picked_qty).
		this.call("set_group_picked_qty", { name: this.state.pick_list, group: row_name, qty: sent_qty })
			.then(() => {
				this.inflight_rows.delete(row_name);
				const latest_desired = this.desired_qty.get(row_name);
				// Compare against what THIS request just sent, not against the
				// server's (possibly rounded) echo -- otherwise a field
				// precision rounding on save could make this loop forever
				// resending the same value.
				if (latest_desired !== undefined && flt(latest_desired) !== flt(sent_qty)) {
					// The user asked for something new while this request was
					// in flight -- chase the newest value directly, no
					// intermediate step.
					this.sync_row(row_name, $card);
					return;
				}
				this.desired_qty.delete(row_name);
				$card.removeClass("fg-row-syncing");
				this.last_changed_row = row_name;
				this.load_detail(this.state.pick_list);
			})
			.catch(() => {
				// Server rejected this value (over the limit, doc no longer
				// open, concurrent edit, etc). Drop the optimistic guess for
				// this row entirely and reload the real state from the
				// server -- never leave a false optimistic number on screen.
				// This is the one case where controls are briefly blocked,
				// via fg-row-busy's pointer-events:none, until that reload
				// finishes and re-renders the row from scratch.
				this.inflight_rows.delete(row_name);
				this.desired_qty.delete(row_name);
				$card.removeClass("fg-row-syncing").addClass("fg-row-busy");
				this.last_changed_row = row_name;
				this.load_detail(this.state.pick_list);
			});
	}

	// Optimistic, local-only UI update: reflects the requested qty on the
	// input immediately, and soft-caps the buttons using the qty_solicitada
	// already present in state.detail (no new data fetched for this). The
	// server-side check in set_picked_qty (over_delivery_receipt_allowance)
	// remains the real authority -- this is only a visual courtesy so the
	// stepper doesn't invite obviously-invalid clicks.
	update_stepper_display(row_name, qty, $card) {
		$card.find(".fg-stepper-input").val(qty);
		$card.find(".fg-stepper-minus").prop("disabled", qty <= 0);

		const row = commercial_rows(this.state.detail).find((r) => r.row_name === row_name);
		const solicitada = row ? flt(row.qty_solicitada) : 0;
		$card.find(".fg-stepper-plus").prop("disabled", solicitada > 0 && qty >= solicitada);
	}

	open_report_shortage_dialog(row_name, $card) {
		const row = commercial_rows(this.state.detail).find((r) => r.row_name === row_name);
		if (!row) return;

		frappe.model.with_doctype("Reporte de Faltante", () => {
			const shortage_field = frappe
				.get_meta("Reporte de Faltante")
				.fields.find((f) => f.fieldname === "shortage_reason");
			const reason_options = (shortage_field.options || "")
				.split("\n")
				.map((o) => o.trim())
				.filter(Boolean);

			const dialog = new frappe.ui.Dialog({
				title: __("Reportar faltante"),
				fields: [
					{ fieldtype: "HTML", fieldname: "summary_html" },
					{
						fieldtype: "Select",
						fieldname: "shortage_reason",
						label: __("Motivo"),
						options: reason_options,
						reqd: 1,
					},
					{
						fieldtype: "Float",
						fieldname: "qty_disponible",
						label: __("Cantidad disponible / encontrada"),
						default: row.qty_alistada,
						reqd: 1,
					},
					{
						fieldtype: "Small Text",
						fieldname: "resolution_note",
						label: __("Nota (opcional)"),
					},
				],
				primary_action_label: __("REPORTAR FALTANTE"),
				primary_action: (values) => {
					// Commit 25.5: disabled synchronously, before the request even
					// starts, so a fast double-click/double-tap on this same button
					// can never fire report_shortage() twice from the UI side --
					// the real guarantee is still the backend's own idempotency
					// (report_shortage() itself, api/bodega.py), this is only the
					// first, cheapest line of defense.
					dialog.disable_primary_action();
					this.call("report_group_shortage", {
						name: this.state.pick_list,
						group: row_name,
						qty_disponible: values.qty_disponible,
						shortage_reason: values.shortage_reason,
						resolution_note: values.resolution_note,
					})
						.then((result) => {
							dialog.hide();
							const reports = (result && result.reports) || [];
							if (reports.length && reports.every((r) => r.already_exists)) {
								frappe.show_alert({
									message:
										"ℹ " +
										__("Ya existía un reporte de faltante para esta línea (faltante: {0}).", [
											format_qty(result.qty_faltante),
										]),
									indicator: "orange",
								});
							} else {
								frappe.show_alert({ message: "✓ " + __("Faltante reportado"), indicator: "green" });
							}
							this.last_changed_row = row_name;
							this.load_detail(this.state.pick_list);
						})
						.catch(() => {
							dialog.enable_primary_action();
						});
				},
			});

			dialog.$wrapper.addClass("fg-shortage-dialog");

			const render_summary = () => {
				const found = flt(dialog.get_value("qty_disponible"));
				const faltante = Math.max(flt(row.qty_solicitada) - found, 0);
				dialog.fields_dict.summary_html.$wrapper.html(`
					<div class="fg-shortage-summary">
						<div class="fg-shortage-summary-item">${frappe.utils.escape_html(row.item_name || row.item_code)}</div>
						<div>
							<div class="fg-shortage-summary-field-label">${__("Solicitado")}</div>
							<div class="fg-shortage-summary-field-value">${format_qty(row.qty_solicitada)} ${row.uom || ""}</div>
						</div>
						<div>
							<div class="fg-shortage-summary-field-label">${__("Encontrado")}</div>
							<div class="fg-shortage-summary-field-value">${format_qty(found)} ${row.uom || ""}</div>
						</div>
						<div>
							<div class="fg-shortage-summary-field-label">${__("Faltante")}</div>
							<div class="fg-shortage-summary-field-value fg-shortage-summary-field-value--danger">${format_qty(
								faltante
							)} ${row.uom || ""}</div>
						</div>
					</div>
				`);
			};

			render_summary();
			dialog.fields_dict.qty_disponible.df.onchange = render_summary;
			dialog.show();
		});
	}

	after_finished() {
		frappe.show_alert({ message: "✓ " + __("Pedido alistado correctamente"), indicator: "green" });
		this.state.view = "list";
		this.state.pick_list = null;
		this.state.detail = null;
		this.state.section = this.state.return_section || "home";
		return this.load_queue();
	}

	// "Productos sin tasa de valoración" -- public/js/valoracion_bodega.js.
	// Jefe de Bodega / System Manager register the real unit cost and the
	// order is retried (GUARDAR COSTOS Y REINTENTAR PEDIDO); anyone else sees
	// the list and can retry once the cost is registered. The picked
	// quantities are never touched: a refused completion wrote nothing.
	open_valuation(pick_list) {
		load_valuation_assets(() => {
			const load = () => fabergray_erp.ValoracionBodega.call("get_pick_list_valuation", { pick_list });
			load().then((data) => {
				if (!data.groups.length) return;
				dismiss_error_dialog();
				const retry = (win) => this.retry_after_valuation(pick_list, win, load);
				fabergray_erp.ValoracionBodega.open({
					groups: data.groups,
					can_register: data.can_register,
					currency: data.currency,
					intro: __(
						"El pedido {0} no se completó: no se descontó nada y el alistamiento se conserva. Registra el costo unitario real de cada producto y reintenta.",
						[pick_list]
					),
					register_args: { pick_list },
					save_label: __("GUARDAR COSTOS Y REINTENTAR PEDIDO"),
					on_saved: (_result, win) => retry(win),
					alt_label: data.can_register ? null : __("REINTENTAR PEDIDO"),
					on_alt: (win) => retry(win),
				});
			});
		});
	}

	retry_after_valuation(pick_list, win, load) {
		return this.call("finish_picking", { name: pick_list })
			.then(() => {
				win.busy = false;
				win.close();
				return this.after_finished();
			})
			.catch((r) => {
				if (r && r.exc_type === "MissingValuationRateForForcedIssueError") {
					dismiss_error_dialog();
					return load().then((data) => win.set_groups(data.groups));
				}
				win.busy = false;
				win.close();
				return this.load_detail(pick_list);
			});
	}

	finish_picking() {
		if (this.busy) return;
		frappe.confirm(__("¿Confirmas que terminaste de alistar este pedido?"), () => {
			this.busy = true;
			const $btn = this.$body.find(".fg-finish-btn").prop("disabled", true).addClass("fg-btn--loading");
			const pick_list = this.state.pick_list;
			this.call("finish_picking", { name: pick_list })
				.then(() => {
					frappe.show_alert({ message: "✓ " + __("Pedido alistado correctamente"), indicator: "green" });
					this.state.view = "list";
					this.state.pick_list = null;
					this.state.detail = null;
					this.state.section = this.state.return_section || "home";
					return this.load_queue();
				})
				.catch((r) => {
					// Products without a valid valuation rate: the window lists
					// ALL of them (nothing was issued, the picking is kept).
					if (r && r.exc_type === "MissingValuationRateForForcedIssueError") {
						// The window replaces the generic error dialog.
						dismiss_error_dialog();
						this.open_valuation(pick_list);
					}
					// Server already showed the exact validation/concurrency message;
					// reload so the screen reflects the current true state.
					return this.load_detail(pick_list);
				})
				.finally(() => {
					this.busy = false;
					$btn.prop("disabled", false).removeClass("fg-btn--loading");
				});
		});
	}
};

// -------------------------------------------------------------------------
// Small render helpers -- pure presentation, no server calls, no state.
// -------------------------------------------------------------------------
// Facturación con faltantes -- the server's own message
// (get_pick_list().invoiced_with_shortage_message): the order is already
// invoiced in full, so COMPLETAR PEDIDO only works with every line picked.
function render_invoiced_with_shortage_html(detail) {
	if (!detail.invoiced_with_shortage) return "";
	return `<div class="fg-invoiced-with-shortage">${icon("triangle-alert")} ${frappe.utils.escape_html(
		detail.invoiced_with_shortage_message || ""
	)}</div>`;
}

// Hotfix 25.26.2 -- "OBSERVACIONES DEL PEDIDO" (Sales Order.fg_observations,
// read-only, from get_pick_list()'s order_observations). One section;
// each observation labelled with its PEDIDO # only when the Pick List
// (exceptionally) spans more than one Sales Order. Returns "" -- no block
// at all -- when there is nothing to show. Every server value is escaped.
function render_order_observations_html(observations) {
	const list = (observations || []).filter((o) => o && (o.text || "").trim());
	if (!list.length) return "";
	const multiple = list.length > 1;
	const entries = list
		.map(
			(o) => `
				<div class="fg-order-observations-entry">
					${
						multiple
							? `<div class="fg-order-observations-order">${__("PEDIDO")} #${frappe.utils.escape_html(
									o.commercial_name || o.sales_order || ""
							  )}</div>`
							: ""
					}
					<div class="fg-order-observations-text">${frappe.utils.escape_html(o.text.trim())}</div>
				</div>
			`
		)
		.join("");
	return `
		<div class="fg-order-observations">
			<div class="fg-order-observations-label">${icon("file-text", "fg-icon-sm")} ${__("OBSERVACIONES DEL PEDIDO")}</div>
			${entries}
		</div>
	`;
}

function icon(name, extra_class) {
	return `<svg class="fg-icon ${extra_class || ""}"><use href="#icon-${name}"></use></svg>`;
}

// The valuation window replaces Frappe's generic error dialog. Bootstrap
// ignores hide() while a modal is still fading in, so close it now and
// again once it is fully shown.
function dismiss_error_dialog() {
	const dialog = frappe.msg_dialog;
	if (!dialog || !dialog.$wrapper) return;
	const on_shown = () => dialog.hide();
	dialog.$wrapper.one("shown.bs.modal", on_shown);
	dialog.hide();
	setTimeout(() => {
		dialog.$wrapper.off("shown.bs.modal", on_shown); // never a later, unrelated message
		if (dialog.display) dialog.hide();
	}, 1000);
}

function load_valuation_assets(callback) {
	frappe.require(
		["/assets/fabergray_erp/js/valoracion_bodega.js", "/assets/fabergray_erp/css/valoracion_bodega.css"],
		callback
	);
}

function get_initials(name) {
	const parts = (name || "").trim().split(/\s+/).filter(Boolean);
	if (!parts.length) return "?";
	const first = parts[0][0] || "";
	const second = parts.length > 1 ? parts[1][0] : "";
	return (first + second).toUpperCase();
}

function format_today_es() {
	const d = new Date();
	try {
		const label = d.toLocaleDateString("es-CO", { weekday: "long", day: "numeric", month: "long", year: "numeric" });
		return label.charAt(0).toUpperCase() + label.slice(1);
	} catch (e) {
		return frappe.datetime.str_to_user(frappe.datetime.nowdate());
	}
}

// Client-side pagination shared by Pedidos/Faltantes/Historial -- pure
// arithmetic over an already-filtered array, no backend involved. `page` is
// clamped into [1, page_count] so a filter/search change that shrinks the
// result set (leaving state.*_page pointing past the new last page) never
// renders an empty page silently; render_*_html() writes the clamped value
// back into state.
const PAGE_SIZE = 10;

function paginate(items, page, page_size) {
	const total = items.length;
	const page_count = Math.max(Math.ceil(total / page_size), 1);
	const safe_page = Math.min(Math.max(page || 1, 1), page_count);
	const start = (safe_page - 1) * page_size;
	return { page_items: items.slice(start, start + page_size), total, page_count, page: safe_page };
}

// Pedidos' own progress markup -- content identical to queue_progress_markup()
// below (used by Inicio) but under fg-orders-progress-* classes, so Pedidos'
// progress bar styling can never affect Inicio's and vice versa.
function orders_progress_markup(bucket) {
	if (bucket === "pendientes") {
		return `
			<div class="fg-orders-progress-row"><span>${__("Progreso")}</span><span class="fg-orders-progress-pct">0%</span></div>
			<div class="fg-orders-progress-track"><div class="fg-orders-progress-fill" style="--fg-progress-width:0%"></div></div>
		`;
	}
	if (bucket === "listos") {
		return `
			<div class="fg-orders-progress-row"><span>${__("Progreso")}</span><span class="fg-orders-progress-pct">100%</span></div>
			<div class="fg-orders-progress-track"><div class="fg-orders-progress-fill" style="--fg-progress-width:100%"></div></div>
		`;
	}
	const label = bucket === "con_faltantes" ? __("Con faltantes") : __("En progreso");
	return `
		<div class="fg-orders-progress-row"><span>${__("Progreso")}</span><span class="fg-orders-progress-pct">${label}</span></div>
		<div class="fg-orders-progress-track"><div class="fg-orders-progress-fill fg-orders-progress-fill--indeterminate"></div></div>
	`;
}

function flt(v) {
	return frappe.utils.flt ? frappe.utils.flt(v) : parseFloat(v) || 0;
}

function format_qty(v) {
	const n = flt(v);
	return Number.isInteger(n) ? String(n) : n.toFixed(2);
}

// ---------------------------------------------------------------------------
// HOTFIX cantidades divididas -- commercial grouping helpers
// ---------------------------------------------------------------------------

// The commercial lines of a Pick List detail (backend `groups`); a server
// without groups (older build) falls back to its rows.
function commercial_rows(detail) {
	if (!detail) return [];
	return detail.groups && detail.groups.length ? detail.groups : detail.rows || [];
}

// "Pedido: 2 Box (× 6)" when the line is sold in a unit other than the
// physical one counted here.
function render_commercial_hint(row) {
	if (!row || !row.commercial_uom || flt(row.commercial_factor) === 1 || row.commercial_uom === row.uom) return "";
	return `<div class="fg-item-commercial">${__("Pedido")}: ${format_qty(row.commercial_qty)} ${frappe.utils.escape_html(
		row.commercial_uom
	)} (× ${format_qty(row.commercial_factor)} ${frappe.utils.escape_html(row.uom || "")})</div>`;
}

// Internal assignments of a commercial line (warehouse rows of the Pick
// List), read-only: picking and shortages are always done on the line and
// distributed by the backend.
function render_assignments_html(row) {
	const parts = (row && row.assignments) || [];
	if (parts.length < 2) return "";
	const items = parts
		.map(
			(a, i) => `<li>
				<span>${__("Asignación {0}", [i + 1])} · ${frappe.utils.escape_html(a.warehouse || "—")}</span>
				<span>${__("Solicitado")} ${format_qty(a.qty_solicitada)} · ${__("Alistado")} ${format_qty(a.qty_alistada)}${
				a.has_shortage_report ? ` · <b>${__("faltante reportado")}</b>` : ""
			}</span>
			</li>`
		)
		.join("");
	return `<details class="fg-item-assignments">
		<summary>${__("Ver asignaciones internas ({0})", [parts.length])}</summary>
		<ul>${items}</ul>
	</details>`;
}

// ---------------------------------------------------------------------------
// BODEGA-OPT -- "COMPLETAR PEDIDOS EN ALISTAMIENTO" (Jefe de Bodega / System
// Manager). Only renders what fabergray_erp.api.completado_masivo returns:
// eligibility, exclusion reasons, the quantities that will be recorded and
// every rule live on the server, which revalidates each order again under
// lock. Steps: select -> review (exact lines and quantities) -> progress /
// results; plus the execution history.
// ---------------------------------------------------------------------------
fabergray_erp.BodegaCompletadoMasivo = class BodegaCompletadoMasivo {
	constructor(bodega) {
		this.bodega = bodega;
		this.prefix = "fabergray_erp.api.completado_masivo.";
		this.state = {
			view: "select", // select | review | progress | history
			filters: { date_from: "", date_to: "", search: "" },
			tab: "eligible",
			page: 1,
			page_length: 50,
			preview: null,
			loading: false,
			select_all: false,
			selected: new Set(),
			excluded: new Set(),
			expanded: new Set(),
			confirmed: false,
			submitting: false,
			review_rows: null,
			request_id: null,
			batch: null,
			status: null,
			result_filter: "",
			status_page: 1,
			history: null,
			history_page: 1,
		};
		this.rows_by_name = new Map();
		this.seq = 0;
		this.render_shell();
		this.load_preview(true);
	}

	is_open() {
		return !!(this.$overlay && this.$overlay.closest("body").length);
	}

	call(method, args, type) {
		return new Promise((resolve, reject) => {
			frappe.call({
				method: this.prefix + method,
				args: args || {},
				type: type || "GET",
				callback: (r) => resolve(r.message),
				error: (r) => reject(r),
			});
		});
	}

	// -- shell -------------------------------------------------------------------
	render_shell() {
		this.$overlay = $(`
			<div class="fg-cm-overlay" role="dialog" aria-modal="true" aria-labelledby="fg-cm-title">
				<div class="fg-cm-modal">
					<div class="fg-cm-header">
						<div>
							<h2 id="fg-cm-title" class="fg-cm-title">${__("Completar pedidos en alistamiento")}</h2>
							<div class="fg-cm-subtitle">${__("Selecciona los pedidos cuyo alistamiento físico ya está completo.")}</div>
						</div>
						<button type="button" class="fg-cm-close" aria-label="${__("Cerrar")}">${icon("x")}</button>
					</div>
					<div class="fg-cm-body"></div>
				</div>
			</div>
		`).appendTo(this.bodega.$app);
		this.$body = this.$overlay.find(".fg-cm-body");
		this.$overlay.on("click", ".fg-cm-close", () => this.close());
		this.$overlay.on("mousedown", (e) => {
			if (e.target === this.$overlay[0]) this.close();
		});
		this._on_key = (e) => {
			if (e.key === "Escape") this.close();
		};
		$(document).on("keydown", this._on_key);
		$("body").addClass("fg-cm-open");
	}

	close() {
		if (this.state.submitting) return;
		clearTimeout(this.poll_timer);
		clearTimeout(this.search_timer);
		$(document).off("keydown", this._on_key);
		$("body").removeClass("fg-cm-open");
		this.$overlay.remove();
		this.bodega.load_queue();
	}

	render() {
		const views = {
			select: () => this.render_select_html(),
			review: () => this.render_review_html(),
			progress: () => this.render_progress_html(),
			history: () => this.render_history_html(),
		};
		this.$body.html(views[this.state.view]());
		this.bind();
	}

	// -- data --------------------------------------------------------------------
	preview_args(extra) {
		const f = this.state.filters;
		return Object.assign(
			{
				date_from: f.date_from || null,
				date_to: f.date_to || null,
				search: (f.search || "").trim(),
				view: this.state.tab,
				page: this.state.page,
				page_length: this.state.page_length,
			},
			extra || {}
		);
	}

	load_preview(refresh, opts) {
		const seq = ++this.seq;
		this.state.loading = true;
		if (!this.state.preview) this.render_loading();
		else this.$body.find(".fg-cm-table-wrap").addClass("is-loading");
		return this.call("get_preview", this.preview_args({ refresh: refresh ? 1 : 0 }))
			.then((data) => {
				if (seq !== this.seq) return;
				this.state.loading = false;
				this.state.preview = data;
				data.rows.forEach((r) => this.rows_by_name.set(r.pick_list, r));
				// Never keep a selection the server no longer calls eligible.
				const eligible = new Set(data.eligible_names);
				this.state.selected.forEach((n) => eligible.has(n) || this.state.selected.delete(n));
				this.state.excluded.forEach((n) => eligible.has(n) || this.state.excluded.delete(n));
				if (opts && opts.resume_active && data.active_batch) {
					this.show_batch(data.active_batch.name);
					return;
				}
				if (this.state.view === "select") this.render();
			})
			.catch(() => {
				if (seq === this.seq && !this.state.preview) this.render_error();
			})
			.finally(() => {
				if (seq === this.seq) this.state.loading = false;
			});
	}

	render_loading() {
		this.$body.html(`<div class="fg-cm-loading"><span class="fg-cm-spin"></span>${__("Revisando pedidos en alistamiento…")}</div>`);
	}

	render_error() {
		this.$body.html(`<div class="fg-cm-empty">${__("No fue posible cargar los pedidos. Intenta de nuevo.")}
			<button type="button" class="fg-cm-btn fg-cm-retry">${__("Reintentar")}</button></div>`);
		this.$body.find(".fg-cm-retry").on("click", () => this.load_preview(true));
	}

	selected_count() {
		const p = this.state.preview;
		if (!p) return 0;
		if (this.state.select_all) return p.eligible_names.length - this.state.excluded.size;
		return this.state.selected.size;
	}

	is_selected(name) {
		return this.state.select_all ? !this.state.excluded.has(name) : this.state.selected.has(name);
	}

	// -- select ------------------------------------------------------------------
	render_select_html() {
		const p = this.state.preview;
		const s = p.summary;
		const f = this.state.filters;
		const esc = frappe.utils.escape_html;
		const n = this.selected_count();
		const active = p.active_batch
			? `<div class="fg-cm-banner fg-cm-banner--info">${icon("loader")} ${__("Hay un completado masivo en curso ({0}).", [
					esc(p.active_batch.name),
			  ])} <button type="button" class="fg-cm-link fg-cm-open-active" data-name="${esc(p.active_batch.name)}">${__(
					"Ver progreso"
			  )}</button></div>`
			: "";
		const policy = s.force_complete_enabled
			? `<div class="fg-cm-banner fg-cm-banner--warning">${icon("triangle-alert")} ${__(
					"«Completar sin inventario» está ACTIVADA: {0} pedido(s) elegible(s) se completarán sin inventario suficiente y quedarán marcados. Los faltantes pendientes y las inconsistencias siguen bloqueados.",
					[s.without_stock]
			  )}</div>`
			: `<div class="fg-cm-banner fg-cm-banner--neutral">${icon("shield-check")} ${__(
					"«Completar sin inventario» está DESACTIVADA: solo se completan pedidos con inventario suficiente."
			  )}</div>`;
		const valuation = (p.valuation_required || []).length
			? `<div class="fg-cm-banner fg-cm-banner--danger fg-cm-valuation-banner">${icon("triangle-alert")} ${__(
					"{0} producto(s) sin tasa de valoración bloquean {1} pedido(s) que se completarían sin inventario.",
					[p.valuation_required.length, s.without_valuation]
			  )} <button type="button" class="fg-cm-btn fg-cm-valuation">${
					p.can_register_costs ? __("REGISTRAR COSTOS") : __("VER PRODUCTOS")
			  }</button></div>`
			: "";
		const tiles = `
			<div class="fg-cm-tiles">
				<div class="fg-cm-tile fg-cm-tile--ok">${icon("circle-check-big")}<div><b>${s.eligible}</b><span>${__(
			"Pedidos elegibles"
		)}</span></div></div>
				<div class="fg-cm-tile fg-cm-tile--danger">${icon("triangle-alert")}<div><b>${s.with_pending_shortages}</b><span>${__(
			"Con faltantes pendientes"
		)}</span></div></div>
				<div class="fg-cm-tile fg-cm-tile--info">${icon("package")}<div><b>${s.total}</b><span>${__(
			"En alistamiento (total)"
		)}</span></div></div>
				<div class="fg-cm-tile fg-cm-tile--muted">${icon("shield-check")}<div><b>${s.excluded - s.with_pending_shortages}</b><span>${__(
			"Otros excluidos (inconsistencias, etc.)"
		)}</span></div></div>
			</div>`;
		const rows = p.rows.length
			? p.rows.map((r) => this.render_row_html(r)).join("")
			: `<div class="fg-cm-empty">${
					this.state.tab === "eligible" ? __("No hay pedidos elegibles con estos filtros.") : __("No hay pedidos excluidos.")
			  }</div>`;
		const pages = Math.max(Math.ceil(p.total_in_view / p.page_length), 1);
		const all_checked = this.state.select_all && !this.state.excluded.size;
		return `
			${active}
			<div class="fg-cm-filters">
				<label class="fg-cm-field">${icon("calendar", "fg-icon-sm")} <span>${__("Desde")}</span>
					<input type="date" class="fg-cm-date-from" value="${esc(f.date_from)}" aria-label="${__("Fecha desde")}"></label>
				<label class="fg-cm-field">${icon("calendar", "fg-icon-sm")} <span>${__("Hasta")}</span>
					<input type="date" class="fg-cm-date-to" value="${esc(f.date_to)}" aria-label="${__("Fecha hasta")}"></label>
				<label class="fg-cm-field fg-cm-field--search">${icon("search", "fg-icon-sm")}
					<input type="search" class="fg-cm-search" value="${esc(f.search)}" maxlength="100" placeholder="${__(
			"Buscar por cliente o pedido..."
		)}" aria-label="${__("Buscar por cliente o pedido")}"></label>
				<button type="button" class="fg-cm-btn fg-cm-clear">${__("Limpiar filtros")}</button>
			</div>
			${tiles}
			${policy}
			${valuation}
			<div class="fg-cm-tabs" role="tablist">
				<button type="button" role="tab" class="fg-cm-tab ${this.state.tab === "eligible" ? "is-active" : ""}" data-tab="eligible">${__(
			"Elegibles"
		)} (${s.eligible})</button>
				<button type="button" role="tab" class="fg-cm-tab ${this.state.tab === "excluded" ? "is-active" : ""}" data-tab="excluded">${__(
			"Excluidos"
		)} (${s.excluded})</button>
			</div>
			<div class="fg-cm-table-wrap ${this.state.loading ? "is-loading" : ""}">
				<div class="fg-cm-table">
					<div class="fg-cm-tr fg-cm-th">
						<span></span><span>${__("Pedido")}</span><span>${__("Cliente")}</span><span>${__("Productos")}</span><span>${__(
			"Estado"
		)}</span><span>${this.state.tab === "eligible" ? __("Cantidades que se registrarán") : __("Motivo (no elegible)")}</span>
					</div>
					${rows}
				</div>
			</div>
			${
				pages > 1
					? `<div class="fg-cm-pager"><button type="button" class="fg-cm-btn fg-cm-prev" ${p.page <= 1 ? "disabled" : ""}>${icon(
							"chevron-left"
					  )}</button><span>${__("Página {0} de {1}", [p.page, pages])}</span><button type="button" class="fg-cm-btn fg-cm-next" ${
							p.page >= pages ? "disabled" : ""
					  }>${icon("chevron-right")}</button></div>`
					: ""
			}
			<label class="fg-cm-check fg-cm-select-all-wrap">
				<input type="checkbox" class="fg-cm-select-all" ${all_checked ? "checked" : ""} ${s.eligible ? "" : "disabled"}>
				<span>${__("Seleccionar todos los pedidos elegibles ({0})", [s.eligible])}</span>
			</label>
			<div class="fg-cm-footer">
				<label class="fg-cm-check fg-cm-confirm-wrap">
					<input type="checkbox" class="fg-cm-confirm" ${this.state.confirmed ? "checked" : ""}>
					<span>${esc(p.confirmation_text)}</span>
				</label>
				<div class="fg-cm-actions">
					<button type="button" class="fg-cm-btn fg-cm-show-history">${icon("clock")} ${__("Historial")}</button>
					<button type="button" class="fg-cm-btn fg-cm-cancel">${__("Cancelar")}</button>
					<button type="button" class="fg-cm-btn fg-cm-btn--success fg-cm-go-review" ${
						n && this.state.confirmed && !p.active_batch ? "" : "disabled"
					}>${icon("circle-check-big")} ${__("Completar {0} pedidos seleccionados", [n])}</button>
				</div>
			</div>
		`;
	}

	fill_summary(r) {
		if (!r.fill.length) return __("Bodega ya registró todas las cantidades");
		const units = format_qty(r.fill_units);
		return r.fill.length === 1
			? __("1 línea · {0} unidades", [units])
			: __("{0} líneas · {1} unidades", [r.fill.length, units]);
	}

	render_fill_list_html(fill) {
		const esc = frappe.utils.escape_html;
		return `<ul class="fg-cm-fill">${fill
			.map(
				(l) => `<li><b>${esc(l.item_name)}</b> <span class="fg-cm-muted">${esc(l.item_code)} · ${esc(l.warehouse)}</span><br>
				${__("Alistado registrado")}: ${format_qty(l.picked_qty)} ${__("de")} ${format_qty(l.requested_qty)} ${esc(l.uom || "")}
				→ <b>${__("se registrarán {0} {1}", [format_qty(l.requested_qty), esc(l.uom || "")])}</b> (+${format_qty(l.fill_qty)})</li>`
			)
			.join("")}</ul>`;
	}

	render_row_html(r) {
		const esc = frappe.utils.escape_html;
		const checked = r.eligible && this.is_selected(r.pick_list);
		let badge;
		if (!r.eligible) badge = `<span class="fg-cm-badge fg-cm-badge--no">${__("No elegible")}</span>`;
		else if (r.without_stock) badge = `<span class="fg-cm-badge fg-cm-badge--warn">${__("Elegible · sin inventario")}</span>`;
		else badge = `<span class="fg-cm-badge fg-cm-badge--ok">${__("Elegible")}</span>`;
		let detail;
		if (!r.eligible) {
			detail = `<span class="fg-cm-reason">${esc(r.reason || "")}</span>`;
		} else {
			const open = this.state.expanded.has(r.pick_list);
			detail = r.fill.length
				? `<button type="button" class="fg-cm-link fg-cm-toggle-fill" data-name="${esc(r.pick_list)}" aria-expanded="${open}">${this.fill_summary(
						r
				  )} ${icon(open ? "chevron-up" : "chevron-down", "fg-icon-sm")}</button>${open ? this.render_fill_list_html(r.fill) : ""}`
				: `<span class="fg-cm-muted">${this.fill_summary(r)}</span>`;
		}
		return `
			<div class="fg-cm-tr ${r.eligible ? "" : "is-excluded"}">
				<span data-label=""><input type="checkbox" class="fg-cm-row-check" data-name="${esc(r.pick_list)}" ${checked ? "checked" : ""} ${
			r.eligible ? "" : "disabled"
		} aria-label="${__("Seleccionar {0}", [esc(r.commercial_name || r.pick_list)])}"></span>
				<span data-label="${__("Pedido")}"><b>${esc(r.commercial_name || r.sales_order || r.pick_list)}</b><br><span class="fg-cm-muted">${esc(
			r.pick_list
		)}</span></span>
				<span data-label="${__("Cliente")}">${esc(r.customer_name || r.customer || "")}</span>
				<span data-label="${__("Productos")}">${r.item_count}</span>
				<span data-label="${__("Estado")}">${badge}</span>
				<span data-label="${r.eligible ? __("Cantidades") : __("Motivo")}">${detail}</span>
			</div>`;
	}

	// -- review ------------------------------------------------------------------
	open_review() {
		const p = this.state.preview;
		if (!this.selected_count() || !this.state.confirmed || p.active_batch) return;
		this.state.request_id = this.state.request_id || new_request_id();
		const done = (rows) => {
			this.state.review_rows = rows;
			this.state.view = "review";
			this.render();
		};
		if (!this.state.select_all) {
			done([...this.state.selected].map((n) => this.rows_by_name.get(n)).filter(Boolean));
			return;
		}
		// Every eligible order of every page (served from the server cache).
		this.render_loading();
		const all = [];
		const fetch = (page) =>
			this.call("get_preview", this.preview_args({ view: "eligible", page, page_length: 200, refresh: 0 })).then((data) => {
				all.push(...data.rows);
				return data.has_more ? fetch(page + 1) : all;
			});
		fetch(1)
			.then((rows) => done(rows.filter((r) => !this.state.excluded.has(r.pick_list))))
			.catch(() => {
				this.state.view = "select";
				this.render();
			});
	}

	render_review_html() {
		const esc = frappe.utils.escape_html;
		const rows = this.state.review_rows || [];
		const with_fill = rows.filter((r) => r.fill.length);
		const lines = with_fill.reduce((a, r) => a + r.fill.length, 0);
		const units = rows.reduce((a, r) => a + flt(r.fill_units), 0);
		const without_stock = rows.filter((r) => r.without_stock).length;
		const list = rows
			.map(
				(r) => `
				<div class="fg-cm-review-order ${r.without_stock ? "is-warn" : ""}">
					<div class="fg-cm-review-head"><b>${esc(r.commercial_name || r.pick_list)}</b> · ${esc(r.customer_name || r.customer || "")}
						${r.without_stock ? `<span class="fg-cm-badge fg-cm-badge--warn">${__("Sin inventario suficiente")}</span>` : ""}</div>
					${r.fill.length ? this.render_fill_list_html(r.fill) : `<div class="fg-cm-muted">${__("Bodega ya registró todas las cantidades; solo se completa el pedido.")}</div>`}
				</div>`
			)
			.join("");
		return `
			<div class="fg-cm-review-summary">
				<div><b>${rows.length}</b><span>${__("pedidos se completarán")}</span></div>
				<div><b>${lines}</b><span>${__("líneas con cantidades por registrar administrativamente")}</span></div>
				<div><b>${format_qty(units)}</b><span>${__("unidades registradas como alistadas")}</span></div>
				<div class="${without_stock ? "is-warn" : ""}"><b>${without_stock}</b><span>${__("sin inventario suficiente")}</span></div>
			</div>
			<div class="fg-cm-banner fg-cm-banner--neutral">${icon("info")} ${__(
			"Revisa las cantidades. Al confirmar, cada pedido se completa por separado: se registra lo alistado, se genera su salida de inventario y queda una nota con tu usuario y la fecha. No se generan facturas ni cobros."
		)}</div>
			<div class="fg-cm-review-list">${list}</div>
			<div class="fg-cm-footer">
				<div class="fg-cm-confirm-echo">${icon("circle-check-big", "fg-icon-sm")} ${esc(this.state.preview.confirmation_text)}</div>
				<div class="fg-cm-actions">
					<button type="button" class="fg-cm-btn fg-cm-back">${icon("chevron-left")} ${__("Volver")}</button>
					<button type="button" class="fg-cm-btn fg-cm-btn--success fg-cm-submit" ${this.state.submitting ? "disabled" : ""}>
						${this.state.submitting ? `<span class="fg-cm-spin"></span>` : icon("circle-check-big")} ${__("Confirmar y completar {0} pedidos", [
			rows.length,
		])}</button>
				</div>
			</div>
		`;
	}

	submit() {
		if (this.state.submitting) return; // double click
		this.state.submitting = true;
		this.$body.find(".fg-cm-submit").prop("disabled", true).html(`<span class="fg-cm-spin"></span> ${__("Enviando…")}`);
		const f = this.state.filters;
		const args = {
			date_from: f.date_from || null,
			date_to: f.date_to || null,
			search: (f.search || "").trim(),
			physical_confirmed: 1,
			select_all: this.state.select_all ? 1 : 0,
			pick_lists: JSON.stringify(this.state.select_all ? [] : [...this.state.selected]),
			excluded_pick_lists: JSON.stringify([...this.state.excluded]),
			client_request_id: this.state.request_id,
		};
		this.call("confirm", args, "POST")
			.then((status) => {
				this.state.submitting = false;
				this.state.request_id = null;
				this.state.selected.clear();
				this.state.excluded.clear();
				this.state.select_all = false;
				this.state.confirmed = false;
				if (status.not_eligible && status.not_eligible.length) {
					frappe.show_alert(
						{ message: __("{0} pedido(s) dejaron de ser elegibles y no se incluyeron.", [status.not_eligible.length]), indicator: "orange" },
						7
					);
				}
				this.show_status(status);
			})
			.catch(() => {
				// Same request id on a retry: the server never creates two batches.
				this.state.submitting = false;
				this.render();
			});
	}

	// -- progress / results ------------------------------------------------------
	show_batch(name) {
		this.state.result_filter = "";
		this.state.status_page = 1;
		this.render_loading();
		this.call("get_status", { batch_name: name }).then((status) => this.show_status(status));
	}

	show_status(status) {
		this.state.batch = status.name;
		this.state.status = status;
		this.state.view = "progress";
		this.render();
		clearTimeout(this.poll_timer);
		if (!status.finished && !status.can_resume) this.poll_timer = setTimeout(() => this.poll(), 1500);
	}

	poll() {
		if (!this.is_open() || this.state.view !== "progress") return;
		this.call("get_status", {
			batch_name: this.state.batch,
			result: this.state.result_filter || null,
			page: this.state.status_page,
		}).then((status) => {
			if (this.state.view === "progress" && status.name === this.state.batch) this.show_status(status);
		});
	}

	render_progress_html() {
		const st = this.state.status;
		const esc = frappe.utils.escape_html;
		const pct = Math.min(100, st.progress_percent || 0);
		const state_label = st.finished
			? st.failed
				? __("Terminado con errores")
				: __("Terminado")
			: st.can_resume
			? __("Interrumpido")
			: __("Procesando…");
		const filters = [
			["", __("Todos"), st.total_selected],
			["Completado", __("Completados"), st.completed],
			["Omitido", __("Omitidos"), st.skipped],
			["Error", __("Errores"), st.failed],
		];
		const items = (st.items || [])
			.map((i) => {
				const cls = { Completado: "ok", Omitido: "warn", Error: "no", Pendiente: "muted" }[i.result] || "muted";
				const filled = (i.filled_lines || []).length
					? `<div class="fg-cm-muted">${__("Registrado administrativamente")}: ${i.filled_lines
							.map((l) => `${esc(l.item_code)} +${format_qty(l.fill_qty)} ${esc(l.uom || "")}`)
							.join(", ")}</div>`
					: "";
				return `<div class="fg-cm-tr fg-cm-tr--result">
					<span data-label="${__("Pedido")}"><b>${esc(i.commercial_name || i.pick_list)}</b><br><span class="fg-cm-muted">${esc(i.pick_list)}</span></span>
					<span data-label="${__("Cliente")}">${esc(i.customer_name || "")}</span>
					<span data-label="${__("Resultado")}"><span class="fg-cm-badge fg-cm-badge--${cls}">${esc(i.result)}</span>
						${i.completed_without_stock ? `<span class="fg-cm-badge fg-cm-badge--warn">${__("Sin inventario")}</span>` : ""}</span>
					<span data-label="${__("Detalle")}">${esc(i.message || "")}${filled}${
					i.stock_entry ? `<div class="fg-cm-muted">${__("Salida de inventario")}: ${esc(i.stock_entry)}</div>` : ""
				}</span>
				</div>`;
			})
			.join("");
		const pages = Math.max(Math.ceil((st.items_total || 0) / 50), 1);
		return `
			<div class="fg-cm-progress-head">
				<div><b>${esc(st.name)}</b> · ${state_label}</div>
				<div class="fg-cm-muted">${__("Ejecutado por {0}", [esc(st.requested_by_name || st.requested_by)])} · ${
			st.queued_on ? frappe.datetime.str_to_user(st.queued_on) : ""
		}${st.force_policy_enabled ? " · " + __("«Completar sin inventario» activa") : ""}</div>
			</div>
			<div class="fg-cm-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}">
				<div class="fg-cm-bar-fill ${st.finished ? "is-done" : ""}" style="width:${pct}%"></div>
			</div>
			<div class="fg-cm-muted fg-cm-bar-label">${__("{0} de {1} pedidos procesados ({2}%)", [st.processed, st.total_selected, pct])}</div>
			<div class="fg-cm-tiles fg-cm-tiles--5">
				<div class="fg-cm-tile fg-cm-tile--ok"><div><b>${st.completed}</b><span>${__("Completados")}</span></div></div>
				<div class="fg-cm-tile fg-cm-tile--warning"><div><b>${st.completed_without_stock}</b><span>${__("Completados sin inventario")}</span></div></div>
				<div class="fg-cm-tile fg-cm-tile--muted"><div><b>${st.skipped}</b><span>${__("Omitidos")}</span></div></div>
				<div class="fg-cm-tile fg-cm-tile--danger"><div><b>${st.failed}</b><span>${__("Errores")}</span></div></div>
				<div class="fg-cm-tile fg-cm-tile--info"><div><b>${st.pending}</b><span>${__("Pendientes")}</span></div></div>
			</div>
			${
				st.can_resume
					? `<div class="fg-cm-banner fg-cm-banner--warning">${icon("triangle-alert")} ${__(
							"El proceso se interrumpió. Los pedidos ya completados se conservan; puedes reanudar solo los pendientes o cerrar el lote."
					  )} <button type="button" class="fg-cm-btn fg-cm-resume">${__("Reanudar")}</button> <button type="button" class="fg-cm-btn fg-cm-close-batch">${__(
							"Cerrar lote"
					  )}</button></div>`
					: ""
			}
			${
				(st.valuation_required || []).length || st.can_retry_valuation
					? `<div class="fg-cm-banner fg-cm-banner--danger fg-cm-valuation-banner">${icon("triangle-alert")} ${
							(st.valuation_required || []).length
								? __("{0} pedido(s) no se completaron porque {1} producto(s) no tienen tasa de valoración.", [
										st.valuation_failed_orders,
										st.valuation_required.length,
								  ])
								: __("Los costos de los {0} pedido(s) bloqueados por valoración ya están registrados.", [st.valuation_failed_orders])
					  } ${
							(st.valuation_required || []).length
								? `<button type="button" class="fg-cm-btn fg-cm-valuation-status">${
										st.can_register_costs ? __("REGISTRAR COSTOS Y REINTENTAR PEDIDOS") : __("VER PRODUCTOS")
								  }</button>`
								: st.can_retry_valuation
								? `<button type="button" class="fg-cm-btn fg-cm-btn--success fg-cm-retry-valuation">${__("REINTENTAR PEDIDOS")}</button>`
								: ""
					  }</div>`
					: ""
			}
			<div class="fg-cm-tabs" role="tablist">${filters
				.map(
					([value, label, count]) =>
						`<button type="button" class="fg-cm-tab fg-cm-result-filter ${this.state.result_filter === value ? "is-active" : ""}" data-result="${value}">${label} (${count})</button>`
				)
				.join("")}</div>
			<div class="fg-cm-table fg-cm-table--results">${items || `<div class="fg-cm-empty">${__("Sin pedidos en este filtro.")}</div>`}</div>
			${
				pages > 1
					? `<div class="fg-cm-pager"><button type="button" class="fg-cm-btn fg-cm-status-prev" ${
							this.state.status_page <= 1 ? "disabled" : ""
					  }>${icon("chevron-left")}</button><span>${__("Página {0} de {1}", [this.state.status_page, pages])}</span><button type="button" class="fg-cm-btn fg-cm-status-next" ${
							this.state.status_page >= pages ? "disabled" : ""
					  }>${icon("chevron-right")}</button></div>`
					: ""
			}
			<div class="fg-cm-footer">
				<div></div>
				<div class="fg-cm-actions">
					<button type="button" class="fg-cm-btn fg-cm-show-history">${icon("clock")} ${__("Historial")}</button>
					${st.finished ? `<button type="button" class="fg-cm-btn fg-cm-new">${__("Nuevo completado")}</button>` : ""}
					<button type="button" class="fg-cm-btn fg-cm-btn--success fg-cm-cancel">${__("Cerrar")}</button>
				</div>
			</div>
		`;
	}

	// -- history -----------------------------------------------------------------
	load_history() {
		this.state.view = "history";
		this.render_loading();
		this.call("get_history", { page: this.state.history_page }).then((data) => {
			this.state.history = data;
			if (this.state.view === "history") this.render();
		});
	}

	render_history_html() {
		const h = this.state.history || { rows: [], total: 0 };
		const esc = frappe.utils.escape_html;
		const rows = h.rows
			.map(
				(b) => `<div class="fg-cm-tr fg-cm-tr--history" data-name="${esc(b.name)}" role="button" tabindex="0">
					<span data-label="${__("Lote")}"><b>${esc(b.name)}</b><br><span class="fg-cm-muted">${esc(b.status)}</span></span>
					<span data-label="${__("Usuario")}">${esc(b.requested_by_name || b.requested_by)}</span>
					<span data-label="${__("Fecha")}">${b.queued_on ? frappe.datetime.str_to_user(b.queued_on) : ""}</span>
					<span data-label="${__("Seleccionados")}">${b.total_selected}</span>
					<span data-label="${__("Completados")}">${b.completed_count}${
					b.completed_without_stock_count ? ` <span class="fg-cm-badge fg-cm-badge--warn">${b.completed_without_stock_count} ${__("sin inventario")}</span>` : ""
				}</span>
					<span data-label="${__("Omitidos / errores")}">${b.skipped_count} / ${b.failed_count}</span>
				</div>`
			)
			.join("");
		const pages = Math.max(Math.ceil(h.total / (h.page_length || 20)), 1);
		return `
			<h3 class="fg-cm-section-title">${__("Historial de completados masivos")}</h3>
			<div class="fg-cm-table fg-cm-table--history">
				<div class="fg-cm-tr fg-cm-th"><span>${__("Lote")}</span><span>${__("Usuario")}</span><span>${__("Fecha")}</span><span>${__(
			"Seleccionados"
		)}</span><span>${__("Completados")}</span><span>${__("Omitidos / errores")}</span></div>
				${rows || `<div class="fg-cm-empty">${__("Aún no hay completados masivos.")}</div>`}
			</div>
			${
				pages > 1
					? `<div class="fg-cm-pager"><button type="button" class="fg-cm-btn fg-cm-history-prev" ${
							this.state.history_page <= 1 ? "disabled" : ""
					  }>${icon("chevron-left")}</button><span>${__("Página {0} de {1}", [this.state.history_page, pages])}</span><button type="button" class="fg-cm-btn fg-cm-history-next" ${
							this.state.history_page >= pages ? "disabled" : ""
					  }>${icon("chevron-right")}</button></div>`
					: ""
			}
			<div class="fg-cm-footer"><div></div><div class="fg-cm-actions">
				<button type="button" class="fg-cm-btn fg-cm-back-select">${icon("chevron-left")} ${__("Volver a la selección")}</button>
			</div></div>
		`;
	}

	// -- events ------------------------------------------------------------------
	// -- valuation (public/js/valoracion_bodega.js) ------------------------------
	open_valuation_preview() {
		const p = this.state.preview;
		load_valuation_assets(() => {
			fabergray_erp.ValoracionBodega.open({
				groups: p.valuation_required,
				can_register: p.can_register_costs,
				currency: (p.valuation_required[0] || {}).currency,
				intro: __("Agrupado por producto: registra cada costo una sola vez para todos los pedidos que lo necesitan."),
				register_args: {},
				save_label: __("GUARDAR COSTOS Y ACTUALIZAR PEDIDOS"),
				on_saved: (_result, win) => {
					win.busy = false;
					win.close();
					return this.load_preview(true);
				},
			});
		});
	}

	open_valuation_status() {
		const st = this.state.status;
		load_valuation_assets(() => {
			fabergray_erp.ValoracionBodega.open({
				groups: st.valuation_required,
				can_register: st.can_register_costs,
				currency: (st.valuation_required[0] || {}).currency,
				intro: __("Agrupado por producto. Los pedidos fallidos no descontaron nada y conservan su alistamiento; al guardar se reintentan en este mismo lote."),
				register_args: { batch: st.name },
				save_label: st.can_retry_valuation ? __("GUARDAR COSTOS Y REINTENTAR PEDIDOS") : __("GUARDAR COSTOS"),
				on_saved: (_result, win) => {
					win.busy = false;
					win.close();
					return st.can_retry_valuation ? this.retry_valuation() : this.show_batch(st.name);
				},
			});
		});
	}

	retry_valuation() {
		const name = this.state.status && this.state.status.name;
		if (!name) return;
		return this.call("retry_valuation_failed", { batch_name: name }, "POST")
			.then((status) => this.show_status(status))
			.catch(() => this.show_batch(name));
	}

	bind() {
		const $b = this.$body;
		const reload = () => {
			this.state.page = 1;
			this.load_preview(true);
		};
		$b.find(".fg-cm-cancel").on("click", () => this.close());
		$b.find(".fg-cm-show-history").on("click", () => {
			clearTimeout(this.poll_timer);
			this.state.history_page = 1;
			this.load_history();
		});
		$b.find(".fg-cm-open-active").on("click", (e) => this.show_batch($(e.currentTarget).data("name")));
		$b.find(".fg-cm-valuation").on("click", () => this.open_valuation_preview());
		$b.find(".fg-cm-valuation-status").on("click", () => this.open_valuation_status());
		$b.find(".fg-cm-retry-valuation").on("click", () => this.retry_valuation());

		// select
		const on_date = (field) => (e) => {
			const f = this.state.filters;
			const value = $(e.currentTarget).val() || "";
			const from = field === "date_from" ? value : f.date_from;
			const to = field === "date_to" ? value : f.date_to;
			if (from && to && from > to) {
				frappe.show_alert({ message: __("La fecha «Desde» no puede ser posterior a «Hasta»."), indicator: "orange" }, 4);
				$(e.currentTarget).val(f[field]);
				return;
			}
			f[field] = value;
			reload();
		};
		$b.find(".fg-cm-date-from").on("change", on_date("date_from"));
		$b.find(".fg-cm-date-to").on("change", on_date("date_to"));
		$b.find(".fg-cm-search").on("input", (e) => {
			this.state.filters.search = $(e.currentTarget).val();
			clearTimeout(this.search_timer);
			this.search_timer = setTimeout(reload, 400);
		});
		$b.find(".fg-cm-clear").on("click", () => {
			this.state.filters = { date_from: "", date_to: "", search: "" };
			reload();
		});
		$b.find(".fg-cm-tab[data-tab]").on("click", (e) => {
			this.state.tab = $(e.currentTarget).data("tab");
			this.state.page = 1;
			this.load_preview(false);
		});
		$b.find(".fg-cm-prev").on("click", () => {
			this.state.page = Math.max(this.state.page - 1, 1);
			this.load_preview(false);
		});
		$b.find(".fg-cm-next").on("click", () => {
			this.state.page += 1;
			this.load_preview(false);
		});
		$b.find(".fg-cm-row-check").on("change", (e) => {
			const name = $(e.currentTarget).data("name");
			const on = $(e.currentTarget).is(":checked");
			if (this.state.select_all) {
				if (on) this.state.excluded.delete(name);
				else this.state.excluded.add(name);
			} else if (on) this.state.selected.add(name);
			else this.state.selected.delete(name);
			this.render();
		});
		$b.find(".fg-cm-select-all").on("change", (e) => {
			this.state.select_all = $(e.currentTarget).is(":checked");
			this.state.excluded.clear();
			this.state.selected.clear();
			this.render();
		});
		$b.find(".fg-cm-confirm").on("change", (e) => {
			this.state.confirmed = $(e.currentTarget).is(":checked");
			this.render();
		});
		$b.find(".fg-cm-toggle-fill").on("click", (e) => {
			const name = $(e.currentTarget).data("name");
			if (this.state.expanded.has(name)) this.state.expanded.delete(name);
			else this.state.expanded.add(name);
			this.render();
		});
		$b.find(".fg-cm-go-review").on("click", () => this.open_review());

		// review
		$b.find(".fg-cm-back").on("click", () => {
			this.state.view = "select";
			this.render();
		});
		$b.find(".fg-cm-submit").on("click", () => this.submit());

		// progress
		$b.find(".fg-cm-result-filter").on("click", (e) => {
			this.state.result_filter = $(e.currentTarget).data("result") || "";
			this.state.status_page = 1;
			this.poll();
		});
		$b.find(".fg-cm-status-prev").on("click", () => {
			this.state.status_page = Math.max(this.state.status_page - 1, 1);
			this.poll();
		});
		$b.find(".fg-cm-status-next").on("click", () => {
			this.state.status_page += 1;
			this.poll();
		});
		$b.find(".fg-cm-resume").on("click", () =>
			this.call("resume", { batch_name: this.state.batch }, "POST").then((s) => this.show_status(s))
		);
		$b.find(".fg-cm-close-batch").on("click", () =>
			frappe.confirm(__("¿Cerrar el lote sin procesar los pedidos pendientes? Los ya completados se conservan."), () =>
				this.call("close", { batch_name: this.state.batch }, "POST").then((s) => this.show_status(s))
			)
		);
		$b.find(".fg-cm-new").on("click", () => {
			clearTimeout(this.poll_timer);
			this.state.view = "select";
			this.state.preview = null;
			this.load_preview(true);
		});

		// history
		$b.find(".fg-cm-tr--history").on("click keydown", (e) => {
			if (e.type === "keydown" && e.key !== "Enter") return;
			this.show_batch($(e.currentTarget).data("name"));
		});
		$b.find(".fg-cm-history-prev").on("click", () => {
			this.state.history_page = Math.max(this.state.history_page - 1, 1);
			this.load_history();
		});
		$b.find(".fg-cm-history-next").on("click", () => {
			this.state.history_page += 1;
			this.load_history();
		});
		$b.find(".fg-cm-back-select").on("click", () => {
			this.state.view = "select";
			if (this.state.preview) this.render();
			else this.load_preview(true);
		});
	}
};

function new_request_id() {
	if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
	return "cm-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 12);
}

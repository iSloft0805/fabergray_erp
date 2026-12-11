// Copyright (c) 2026, Fabrigray SAS and contributors
// For license information, please see license.txt
//
// CENTRO DE CONTROL OPERATIVO -- Gerencia / Coordinador de Operaciones.
// One row per commercial order. Every number and state comes from
// fabergray_erp.api.control_operativo (server-side classification,
// pagination and validation); this file only renders and sends actions.

frappe.provide("fabergray_erp");

frappe.pages["centro-control-operativo"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Centro de Control Operativo"),
		single_column: true,
	});
	new fabergray_erp.CentroControlOperativo(page);
};

(function () {
	const API = "fabergray_erp.api.control_operativo.";
	const esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));
	const icon = (name, cls) => `<svg class="fg-icon ${cls || ""}"><use href="#icon-${name}"></use></svg>`;
	const money = (v) => {
		const n = Math.round(Number(v) || 0);
		return "$ " + n.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ".");
	};
	const money_short = (v) => {
		const n = Number(v) || 0;
		if (n >= 1e6) return "$ " + (n / 1e6).toFixed(1).replace(".", ",") + " M";
		if (n >= 1e3) return "$ " + Math.round(n / 1e3) + " mil";
		return money(n);
	};
	const date_co = (iso) => {
		if (!iso) return "—";
		const [y, m, d] = String(iso).slice(0, 10).split("-");
		return `${d}/${m}/${y}`;
	};
	const datetime_co = (iso) => (iso ? `${date_co(iso)} ${String(iso).slice(11, 16)}` : "—");
	const duration = (hours) => {
		if (hours == null) return "—";
		if (hours < 1) return __("{0} min", [Math.max(1, Math.round(hours * 60))]);
		if (hours < 48) return __("{0} h", [Math.round(hours)]);
		return __("{0} d", [Math.round(hours / 24)]);
	};
	const uuid = () =>
		"xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
			const r = (Math.random() * 16) | 0;
			return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
		});

	const SEM_ORDER = ["rojo", "naranja", "azul", "verde", "gris", "sin_programar", "entregado"];
	const ORDER_KPIS = [
		["activos", __("Pedidos pendientes"), "clipboard-list", "primary"],
		["nuevos", __("Nuevos hoy"), "sparkles", "primary"],
		["atrasados", __("Atrasados"), "alarm-clock", "danger"],
		["hoy", __("Comprometidos hoy"), "calendar-check", "warning"],
		["manana", __("Comprometidos mañana"), "calendar", "info"],
		["posteriores", __("Programados después"), "calendar-range", "muted"],
		["sin_programar", __("Sin programar"), "calendar-x", "muted"],
		["bloqueados", __("Bloqueados"), "octagon-alert", "danger"],
		["pendiente_compras", __("Pendientes de compras"), "shopping-cart", "warning"],
		["pendiente_produccion", __("Pendientes de producción"), "factory", "purple"],
		["parcialmente_entregados", __("Parcialmente entregados"), "package-open", "info"],
		["urgentes", __("Urgentes"), "zap", "danger"],
		["entregados", __("Entregados"), "circle-check-big", "success"],
	];

	fabergray_erp.CentroControlOperativo = class CentroControlOperativo {
		constructor(page) {
			this.page = page;
			this.state = { view: "kanban", filters: {}, page: 1, page_length: 50, data: null, loading: false, seq: 0 };
			this.$app = $('<div class="fg-shell fg-cco">').appendTo(this.page.body);
			this.render_shell();
			this.load();
		}

		call(method, args, type) {
			return new Promise((resolve, reject) => {
				frappe.call({
					method: API + method,
					args: args || {},
					type: type || "GET",
					callback: (r) => resolve(r.message),
					error: (r) => reject(r || {}),
				});
			});
		}

		// -- shell ------------------------------------------------------------
		render_shell() {
			const fullname = frappe.session.user_fullname || frappe.session.user;
			this.$app.html(`
				<div class="fg-header">
					<div class="fg-header-brand">
						<span class="fg-header-logo">FABRIGRAY</span>
						<span class="fg-header-sep">|</span>
						<span class="fg-header-title">${__("Centro de Control Operativo")}</span>
					</div>
					<div class="fg-header-user">
						<div class="fg-header-user-info">
							<div class="fg-header-user-name">${esc(fullname)}</div>
							<div class="fg-header-user-role fg-cco-clock">—</div>
						</div>
						<button type="button" class="fg-refresh-btn fg-cco-refresh" title="${__("Actualizar")}">${icon("refresh-cw")}</button>
					</div>
				</div>
				<div class="fg-cco-filters"></div>
				<div class="fg-cco-body"><div class="fg-cco-loading">${__("Cargando pedidos…")}</div></div>
				<div class="fg-cco-drawer" aria-hidden="true"></div>
			`);
			this.$filters = this.$app.find(".fg-cco-filters");
			this.$body = this.$app.find(".fg-cco-body");
			this.$drawer = this.$app.find(".fg-cco-drawer");
			this.$app.find(".fg-cco-refresh").on("click", () => this.load());
			this.render_filters();
		}

		render_filters(options) {
			const f = this.state.filters;
			const opts = options || this.state.filter_options || { vendedoras: [], responsables: [] };
			const labels = (this.state.data && this.state.data.labels) || { stages: {}, semaphores: {} };
			const select = (key, items, placeholder) =>
				`<select class="fg-cco-input" data-filter="${key}"><option value="">${placeholder}</option>${items
					.map(([v, l]) => `<option value="${esc(v)}" ${f[key] === v ? "selected" : ""}>${esc(l)}</option>`)
					.join("")}</select>`;
			this.$filters.html(`
				<div class="fg-cco-filter-row">
					<label class="fg-cco-search">${icon("search")}<input type="search" class="fg-cco-input" data-filter="search" value="${esc(
						f.search || ""
					)}" placeholder="${__("Pedido, cliente o Pick List…")}"></label>
					<label class="fg-cco-field"><span>${__("Creado desde")}</span><input type="date" class="fg-cco-input" data-filter="date_from" value="${esc(f.date_from || "")}"></label>
					<label class="fg-cco-field"><span>${__("Hasta")}</span><input type="date" class="fg-cco-input" data-filter="date_to" value="${esc(f.date_to || "")}"></label>
					<label class="fg-cco-field"><span>${__("Comprometido desde")}</span><input type="date" class="fg-cco-input" data-filter="committed_from" value="${esc(
						f.committed_from || ""
					)}"></label>
					<label class="fg-cco-field"><span>${__("Hasta")}</span><input type="date" class="fg-cco-input" data-filter="committed_to" value="${esc(f.committed_to || "")}"></label>
				</div>
				<div class="fg-cco-filter-row">
					${select("vendedora", opts.vendedoras, __("Todas las vendedoras"))}
					${select("responsable", opts.responsables, __("Todos los responsables"))}
					${select("stage", Object.entries(labels.stages), __("Todas las etapas"))}
					${select("semaphore", SEM_ORDER.map((s) => [s, labels.semaphores[s] || s]), __("Todo el semáforo"))}
					${select("priority", [["Urgente", __("Urgente")], ["Normal", __("Normal")]], __("Toda prioridad"))}
					<div class="fg-cco-view-toggle" role="tablist">
						<button type="button" class="fg-cco-view ${this.state.view === "kanban" ? "is-active" : ""}" data-view="kanban">${icon("columns-3")} ${__("Kanban")}</button>
						<button type="button" class="fg-cco-view ${this.state.view === "tabla" ? "is-active" : ""}" data-view="tabla">${icon("table")} ${__("Tabla")}</button>
					</div>
					<button type="button" class="fg-cco-clear">${icon("x")} ${__("Limpiar")}</button>
				</div>
				${
					f.condition
						? `<div class="fg-cco-chip-row"><span class="fg-cco-chip">${__("Indicador")}: <b>${esc(
								(ORDER_KPIS.find((k) => k[0] === f.condition) || [0, f.condition])[1]
						  )}</b> <button type="button" class="fg-cco-chip-x" data-clear="condition">${icon("x")}</button></span></div>`
						: ""
				}
			`);
			let timer;
			this.$filters.find("[data-filter]").on("change", (e) => {
				const $i = $(e.currentTarget);
				this.set_filter($i.data("filter"), $i.val());
			});
			this.$filters.find('[data-filter="search"]').off("change").on("input", (e) => {
				clearTimeout(timer);
				timer = setTimeout(() => this.set_filter("search", $(e.currentTarget).val()), 350);
			});
			this.$filters.find(".fg-cco-view").on("click", (e) => {
				this.state.view = $(e.currentTarget).data("view");
				this.state.page = 1;
				this.load();
			});
			this.$filters.find(".fg-cco-clear").on("click", () => {
				this.state.filters = {};
				this.state.page = 1;
				this.load();
			});
			this.$filters.find("[data-clear]").on("click", (e) => this.set_filter($(e.currentTarget).data("clear"), ""));
		}

		set_filter(key, value) {
			if (value) this.state.filters[key] = value;
			else delete this.state.filters[key];
			this.state.page = 1;
			this.load();
		}

		// -- data -------------------------------------------------------------
		load() {
			const seq = ++this.state.seq;
			this.$body.addClass("is-loading");
			return this.call("get_dashboard", {
				filters: JSON.stringify(this.state.filters),
				view: this.state.view,
				page: this.state.page,
				page_length: this.state.page_length,
			})
				.then((data) => {
					if (seq !== this.state.seq) return;
					this.state.data = data;
					this.state.filter_options = data.filter_options;
					this.$app.find(".fg-cco-clock").text(
						__("Planificación: {0} · {1}", [datetime_co(data.planning_now), data.timezone])
					);
					this.render_filters(data.filter_options);
					this.render();
				})
				.catch(() => {
					if (seq !== this.state.seq) return;
					this.$body.html(`<div class="fg-cco-error">${icon("triangle-alert")} ${__("No se pudo cargar el Centro de Control. Revisa el mensaje y vuelve a intentar.")}</div>`);
				})
				.finally(() => this.$body.removeClass("is-loading"));
		}

		render() {
			const d = this.state.data;
			this.$body.html(`
				${this.render_kpis(d)}
				${this.state.view === "kanban" ? this.render_kanban(d) : this.render_table(d)}
			`);
			this.bind_body();
		}

		render_kpis(d) {
			const ind = d.indicators;
			const active = this.state.filters.condition;
			const tiles = ORDER_KPIS.map(
				([key, label, ic, tone]) => `
				<button type="button" class="fg-cco-kpi fg-cco-kpi--${tone} ${active === key ? "is-active" : ""}" data-condition="${key}">
					<span class="fg-cco-kpi-icon">${icon(ic)}</span>
					<span class="fg-cco-kpi-num">${ind.conditions[key] || 0}</span>
					<span class="fg-cco-kpi-label">${label}</span>
				</button>`
			).join("");
			const t = ind.tasks;
			const capacity = ind.capacity
				.map(
					(c) => `<div class="fg-cco-cap">
						<span>${esc(c.area)}</span>
						<b>${c.load}${c.capacity ? " / " + c.capacity : ""}</b>
						${
							c.capacity
								? `<div class="fg-cco-cap-bar"><div style="width:${Math.min(c.percent, 100)}%" class="${c.percent > 100 ? "is-over" : ""}"></div></div>`
								: `<small>${__("Capacidad sin configurar")}</small>`
						}
					</div>`
				)
				.join("");
			return `
				<section class="fg-cco-section">
					<div class="fg-cco-section-head">
						<h3>${__("Pedidos únicos")}</h3>
						<span class="fg-cco-value">${__("Valor comercial activo")}: <b>${money(ind.active_value)}</b></span>
					</div>
					<div class="fg-cco-kpis">${tiles}</div>
				</section>
				<section class="fg-cco-split">
					<div class="fg-cco-section fg-cco-tasks">
						<div class="fg-cco-section-head"><h3>${__("Tareas de abastecimiento")}</h3><small>${__("No son pedidos: un pedido puede tener varios faltantes")}</small></div>
						<div class="fg-cco-task-row">
							<div><b>${t.faltantes_abiertos}</b><span>${__("Faltantes abiertos")}</span></div>
							<div><b>${t.productos_faltantes}</b><span>${__("Productos distintos")}</span></div>
							<div><b>${t.faltantes_compras}</b><span>${__("Para Compras")}</span></div>
							<div><b>${t.faltantes_produccion}</b><span>${__("Para Producción")}</span></div>
							<div><b>${t.faltantes_bloqueados}</b><span>${__("Bloqueados")}</span></div>
						</div>
					</div>
					<div class="fg-cco-section fg-cco-capacity">
						<div class="fg-cco-section-head"><h3>${__("Capacidad operativa de hoy")}</h3><small>${__("Pedidos atrasados o comprometidos hoy por área")}</small></div>
						<div class="fg-cco-cap-row">${capacity}</div>
					</div>
				</section>`;
		}

		card(o) {
			return `
				<button type="button" class="fg-cco-card fg-cco-sem--${o.semaphore}" data-order="${esc(o.commercial_name)}">
					<div class="fg-cco-card-top">
						<span class="fg-cco-card-id">${esc(o.commercial_name)}</span>
						${o.priority === "Urgente" ? `<span class="fg-cco-badge fg-cco-badge--urgent">${icon("zap")} ${__("URGENTE")}</span>` : ""}
					</div>
					<div class="fg-cco-card-customer">${esc(o.customer_name)}</div>
					<div class="fg-cco-card-meta">
						<span class="fg-cco-sem-pill fg-cco-sem--${o.semaphore}">${esc(o.semaphore_label)}${
				o.committed_current ? " · " + date_co(o.committed_current) : ""
			}</span>
					</div>
					${o.blocked ? `<div class="fg-cco-card-block">${icon("octagon-alert")} ${esc(o.blocks[0])}${o.blocks.length > 1 ? ` (+${o.blocks.length - 1})` : ""}</div>` : ""}
					<div class="fg-cco-card-foot">
						<span title="${__("Tiempo en la etapa")}">${icon("clock")} ${duration(o.hours_in_stage)}</span>
						<span>${esc(o.current_person_label || o.area || "")}</span>
						<span class="fg-cco-card-value">${money_short(o.value)}</span>
					</div>
					<div class="fg-cco-card-flags">
						${o.pending_purchase.length ? `<span class="fg-cco-flag">${__("Compras")}</span>` : ""}
						${o.pending_production.length ? `<span class="fg-cco-flag fg-cco-flag--purple">${__("Producción")}</span>` : ""}
						${o.partial ? `<span class="fg-cco-flag">${__("Entrega parcial")}</span>` : ""}
						${o.invoiced_with_shortage ? `<span class="fg-cco-flag">${__("Facturado con faltantes")}</span>` : ""}
						${o.missed ? `<span class="fg-cco-flag fg-cco-flag--danger">${__("Incumplió")}</span>` : ""}
					</div>
				</button>`;
		}

		render_kanban(d) {
			const cols = d.columns
				.map(
					(c) => `
				<div class="fg-cco-col" data-stage="${c.stage}">
					<div class="fg-cco-col-head">
						<div><b>${esc(c.label)}</b><span class="fg-cco-col-count">${c.count}</span></div>
						<small>${money_short(c.value)}</small>
					</div>
					<div class="fg-cco-col-body">
						${c.cards.map((o) => this.card(o)).join("") || `<div class="fg-cco-empty">${__("Sin pedidos")}</div>`}
					</div>
					${
						c.count > c.cards.length
							? `<button type="button" class="fg-cco-col-more" data-stage="${c.stage}">${__("Ver los {0} pedidos", [c.count])}</button>`
							: ""
					}
				</div>`
				)
				.join("");
			return `<section class="fg-cco-kanban">${cols}</section>`;
		}

		render_table(d) {
			const rows = (d.rows || [])
				.map(
					(o) => `
				<tr data-order="${esc(o.commercial_name)}" tabindex="0">
					<td data-label="${__("Semáforo")}"><span class="fg-cco-sem-pill fg-cco-sem--${o.semaphore}">${esc(o.semaphore_label)}</span></td>
					<td data-label="${__("Pedido")}"><b>${esc(o.commercial_name)}</b>${
						o.priority === "Urgente" ? ` <span class="fg-cco-badge fg-cco-badge--urgent">${__("URGENTE")}</span>` : ""
					}<br><small>${esc(o.pick_lists.join(", "))}</small></td>
					<td data-label="${__("Cliente")}">${esc(o.customer_name)}</td>
					<td data-label="${__("Vendedora")}">${esc(o.vendedora_name || "")}</td>
					<td data-label="${__("Etapa")}">${esc(o.stage_label)}<br><small>${esc(o.current_person_label || o.area || "")}</small></td>
					<td data-label="${__("En la etapa")}">${duration(o.hours_in_stage)}<br><small>${__("Total")}: ${duration(o.hours_total)}</small></td>
					<td data-label="${__("Comprometido")}">${o.committed_current ? date_co(o.committed_current) : `<span class="fg-cco-muted">${__("SIN PROGRAMAR")}</span>`}${
						o.reschedules ? `<br><small>${__("{0} reprogramación(es)", [o.reschedules])}</small>` : ""
					}</td>
					<td data-label="${__("Responsable")}">${esc(o.responsible_name || "—")}</td>
					<td data-label="${__("Bloqueos")}">${o.blocks.length ? `<span class="fg-cco-block-text">${esc(o.blocks.join(" · "))}</span>` : "—"}</td>
					<td data-label="${__("Valor")}" class="fg-cco-num">${money(o.value)}</td>
				</tr>`
				)
				.join("");
			const pages = Math.max(Math.ceil(d.total / d.page_length), 1);
			return `
				<section class="fg-cco-section fg-cco-table-wrap">
					<div class="fg-cco-section-head"><h3>${__("{0} pedidos", [d.total])}</h3><small>${__("Ordenados por urgencia: atrasados, hoy, mañana, listos, después, sin programar")}</small></div>
					<table class="fg-cco-table">
						<thead><tr><th>${__("Semáforo")}</th><th>${__("Pedido")}</th><th>${__("Cliente")}</th><th>${__("Vendedora")}</th><th>${__("Etapa")}</th><th>${__(
				"En la etapa"
			)}</th><th>${__("Comprometido")}</th><th>${__("Responsable")}</th><th>${__("Bloqueos")}</th><th class="fg-cco-num">${__("Valor")}</th></tr></thead>
						<tbody>${rows || `<tr><td colspan="10" class="fg-cco-empty">${__("Sin pedidos con estos filtros.")}</td></tr>`}</tbody>
					</table>
					<div class="fg-cco-pager">
						<button type="button" class="fg-cco-page" data-page="${d.page - 1}" ${d.page <= 1 ? "disabled" : ""}>${icon("chevron-left")}</button>
						<span>${__("Página {0} de {1}", [d.page, pages])}</span>
						<button type="button" class="fg-cco-page" data-page="${d.page + 1}" ${d.has_more ? "" : "disabled"}>${icon("chevron-right")}</button>
					</div>
				</section>`;
		}

		bind_body() {
			this.$body.find("[data-condition]").on("click", (e) => {
				const key = $(e.currentTarget).data("condition");
				if (this.state.filters.condition === key) delete this.state.filters.condition;
				else this.state.filters.condition = key;
				this.state.view = "tabla";
				this.state.page = 1;
				this.load();
			});
			this.$body.find(".fg-cco-col-more").on("click", (e) => {
				this.state.filters.stage = $(e.currentTarget).data("stage");
				this.state.view = "tabla";
				this.state.page = 1;
				this.load();
			});
			this.$body.find("[data-order]").on("click", (e) => this.open_order($(e.currentTarget).data("order")));
			this.$body.find("tr[data-order]").on("keydown", (e) => e.key === "Enter" && this.open_order($(e.currentTarget).data("order")));
			this.$body.find(".fg-cco-page").on("click", (e) => {
				this.state.page = Number($(e.currentTarget).data("page"));
				this.load();
			});
		}

		// -- detail -------------------------------------------------------------
		open_order(name) {
			this.$drawer.addClass("is-open").attr("aria-hidden", "false").html(`<div class="fg-cco-drawer-panel"><div class="fg-cco-loading">${__("Cargando…")}</div></div>`);
			this.call("get_order", { commercial_name: name })
				.then((o) => {
					this.order = o;
					this.render_drawer();
				})
				.catch(() => this.close_drawer());
		}

		close_drawer() {
			this.$drawer.removeClass("is-open").attr("aria-hidden", "true").empty();
			this.order = null;
		}

		render_drawer() {
			const o = this.order;
			const line = (l) =>
				`<li><b>${esc(l.item_code)}</b> ${esc(l.item_name || "")} — ${esc(l.qty)} ${esc(l.uom || "")}${l.gestion ? ` · ${esc(l.gestion)}` : ""}${
					l.reason ? ` · ${esc(l.reason)}` : ""
				}</li>`;
			this.$drawer.html(`
				<div class="fg-cco-drawer-backdrop"></div>
				<aside class="fg-cco-drawer-panel" role="dialog" aria-modal="true" aria-label="${esc(o.commercial_name)}">
					<div class="fg-cco-drawer-head">
						<div>
							<h2>${esc(o.commercial_name)} ${o.priority === "Urgente" ? `<span class="fg-cco-badge fg-cco-badge--urgent">${__("URGENTE")}</span>` : ""}</h2>
							<div class="fg-cco-muted">${esc(o.customer_name)} · ${esc(o.vendedora_name || "")} · ${money(o.value)}</div>
						</div>
						<button type="button" class="fg-cco-drawer-close" aria-label="${__("Cerrar")}">${icon("x")}</button>
					</div>
					<div class="fg-cco-drawer-body">
						<div class="fg-cco-facts">
							<div><span>${__("Etapa")}</span><b>${esc(o.stage_label)}</b><small>${__("desde")} ${datetime_co(o.stage_since)} · ${duration(o.hours_in_stage)}</small></div>
							<div><span>${__("Responsable actual")}</span><b>${esc(o.current_person_label || o.area || "—")}</b><small>${esc(o.area || "")}</small></div>
							<div><span>${__("Semáforo")}</span><b><span class="fg-cco-sem-pill fg-cco-sem--${o.semaphore}">${esc(o.semaphore_label)}</span></b><small>${__("Total")}: ${duration(o.hours_total)}</small></div>
							<div><span>${__("Responsable de resolver")}</span><b>${esc(o.responsible_name || "—")}</b><small>${esc(o.pick_lists.join(", "))}</small></div>
						</div>
						${o.blocks.length ? `<div class="fg-cco-alert">${icon("octagon-alert")}<div><b>${__("Bloqueos")}</b><ul>${o.blocks.map((b) => `<li>${esc(b)}</li>`).join("")}</ul></div></div>` : ""}
						${o.notes.length ? `<div class="fg-cco-note">${o.notes.map(esc).join(" · ")}</div>` : ""}
						${o.pending_purchase.length ? `<div class="fg-cco-block"><h4>${__("Pendiente de compras")}</h4><ul>${o.pending_purchase.map(line).join("")}</ul></div>` : ""}
						${o.pending_production.length ? `<div class="fg-cco-block"><h4>${__("Pendiente de producción")}</h4><ul>${o.pending_production.map(line).join("")}</ul></div>` : ""}
						${o.blocked_lines.length ? `<div class="fg-cco-block"><h4>${__("Faltantes bloqueados")}</h4><ul>${o.blocked_lines.map(line).join("")}</ul></div>` : ""}
						<div class="fg-cco-block">
							<h4>${__("Fecha comprometida de entrega")}</h4>
							<div class="fg-cco-commit">
								<div><span>${__("Original")}</span><b>${o.committed_original ? date_co(o.committed_original) : __("SIN PROGRAMAR")}</b></div>
								<div><span>${__("Vigente")}</span><b>${o.committed_current ? date_co(o.committed_current) : "—"}</b></div>
								<div><span>${__("Reprogramaciones")}</span><b>${o.reschedules}</b></div>
								<div><span>${__("Incumplimiento")}</span><b>${o.missed ? __("Sí (permanente)") : __("No")}</b></div>
							</div>
							${o.stage === "entregado" ? "" : this.render_actions(o)}
						</div>
						<div class="fg-cco-block"><h4>${__("Línea de tiempo")}</h4><ol class="fg-cco-timeline">${o.timeline
							.map((e) => `<li><time>${datetime_co(e.at)}</time><span>${esc(e.label)}${e.by ? ` <small>· ${esc(e.by)}</small>` : ""}</span></li>`)
							.join("")}</ol></div>
						<div class="fg-cco-block"><h4>${__("Historial de compromisos")}</h4>${
							o.history.length
								? `<ol class="fg-cco-timeline">${o.history
										.map(
											(h) => `<li><time>${datetime_co(h.registrado_en)}</time><span><b>${esc(h.tipo)}</b>${
												h.fecha_anterior ? ` ${date_co(h.fecha_anterior)} →` : ""
											}${h.fecha_nueva ? ` ${date_co(h.fecha_nueva)}` : ""}${h.responsable_nuevo || h.responsable_anterior ? ` ${esc(h.responsable_anterior || "—")} → ${esc(h.responsable_nuevo || "—")}` : ""}${
												h.estaba_atrasado ? ` <span class="fg-cco-flag fg-cco-flag--danger">${__("estaba atrasado")}</span>` : ""
											}${h.motivo ? `<br><small>${esc(h.motivo)}</small>` : ""}<br><small>${esc(h.usuario)} · ${esc(h.etapa || "")}</small></span></li>`
										)
										.join("")}</ol>`
								: `<div class="fg-cco-muted">${__("Sin compromisos registrados.")}</div>`
						}</div>
					</div>
				</aside>
			`);
			this.$drawer.find(".fg-cco-drawer-close, .fg-cco-drawer-backdrop").on("click", () => this.close_drawer());
			this.$drawer.find("[data-action]").on("click", (e) => this.run_action($(e.currentTarget).data("action")));
			this.$drawer.find(".fg-cco-user-input").on("input", (e) => this.suggest_users($(e.currentTarget)));
		}

		render_actions(o) {
			const today = (this.state.data && this.state.data.today) || "";
			return `
				<div class="fg-cco-actions">
					<div class="fg-cco-action">
						<label>${o.committed_current ? __("Reprogramar a") : __("Comprometer para")}
							<input type="date" class="fg-cco-input" data-field="fecha" min="${esc(today)}"></label>
						<label>${o.committed_current ? __("Motivo (obligatorio)") : __("Nota (opcional)")}
							<input type="text" maxlength="280" class="fg-cco-input" data-field="motivo_fecha" placeholder="${__("Ej.: el cliente pidió entrega el lunes")}"></label>
						<button type="button" class="fg-cco-btn fg-cco-btn--primary" data-action="${o.committed_current ? "reschedule" : "commit"}">${
				o.committed_current ? __("Reprogramar") : __("Comprometer fecha")
			}</button>
					</div>
					<div class="fg-cco-action">
						<label>${__("Responsable de resolver")}
							<input type="text" class="fg-cco-input fg-cco-user-input" list="fg-cco-users" data-field="responsable" placeholder="${__("Buscar usuario…")}" value="${esc(o.responsible || "")}">
							<datalist id="fg-cco-users"></datalist></label>
						<button type="button" class="fg-cco-btn" data-action="responsible">${__("Asignar responsable")}</button>
					</div>
					<div class="fg-cco-action">
						<label>${o.priority === "Urgente" ? __("Volver a prioridad normal — motivo") : __("Marcar URGENTE — motivo (autorización)")}
							<input type="text" maxlength="280" class="fg-cco-input" data-field="motivo_prioridad" placeholder="${__("Mínimo 10 caracteres")}"></label>
						<button type="button" class="fg-cco-btn ${o.priority === "Urgente" ? "" : "fg-cco-btn--danger"}" data-action="${
				o.priority === "Urgente" ? "normal" : "urgent"
			}">${o.priority === "Urgente" ? __("Prioridad normal") : __("Autorizar urgente")}</button>
					</div>
				</div>`;
		}

		suggest_users($input) {
			clearTimeout(this.user_timer);
			this.user_timer = setTimeout(() => {
				this.call("search_users", { txt: $input.val() }).then((users) => {
					this.$drawer.find("#fg-cco-users").html(users.map((u) => `<option value="${esc(u.name)}">${esc(u.full_name || u.name)}</option>`).join(""));
				});
			}, 250);
		}

		run_action(action) {
			if (this.busy || !this.order) return;
			const o = this.order;
			const val = (f) => (this.$drawer.find(`[data-field="${f}"]`).val() || "").trim();
			const base = { commercial_name: o.commercial_name, expected_version: o.tracking_version || "", client_request_id: uuid() };
			let method, args;
			if (action === "commit" || action === "reschedule") {
				if (!val("fecha")) return frappe.show_alert({ message: __("Elige la fecha."), indicator: "orange" });
				method = action;
				args = { ...base, fecha: val("fecha"), motivo: val("motivo_fecha") };
			} else if (action === "responsible") {
				method = "set_responsible";
				args = { ...base, responsable: val("responsable") };
			} else {
				method = "set_priority";
				args = { ...base, prioridad: action === "urgent" ? "Urgente" : "Normal", motivo: val("motivo_prioridad") };
			}
			this.busy = true;
			this.$drawer.find("[data-action]").prop("disabled", true);
			this.call(method, args, "POST")
				.then(() => {
					frappe.show_alert({ message: __("Guardado"), indicator: "green" });
					this.open_order(o.commercial_name);
					this.load();
				})
				.catch((r) => {
					if (r && r.exc_type === "ConcurrentTrackingError") this.open_order(o.commercial_name);
				})
				.finally(() => {
					this.busy = false;
					this.$drawer.find("[data-action]").prop("disabled", false);
				});
		}
	};
})();

// Copyright (c) 2026, Fabrigray SAS and contributors
// For license information, please see license.txt
//
// FACTURACIÓN MASIVA (Facturación). Only renders what
// fabergray_erp.api.facturacion_masiva returns: eligibility, the exact
// exclusion reasons, values, issuers, terms and every rule live on the
// server, which validates each order again under lock when it invoices it.
// The browser never computes a total and never sends one: confirming sends
// the fingerprint of the summary the user reviewed, and the server refuses
// if anything changed. Steps: select -> confirm -> progress / results
// (+ history).

frappe.provide("fabergray_erp");

(function () {
	const PREFIX = "fabergray_erp.api.facturacion_masiva.";
	const PAGE_LENGTH = 25;
	const esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));
	const icon = (name, cls) => `<svg class="fg-icon ${cls || ""}"><use href="#icon-${name}"></use></svg>`;

	function money(v) {
		const n = Math.round((Number(v) || 0) * 100) / 100;
		const [int, dec] = Math.abs(n).toFixed(2).split(".");
		const grouped = int.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
		return `${n < 0 ? "-" : ""}$ ${grouped}${dec !== "00" ? "," + dec : ""}`;
	}

	function date_co(iso) {
		if (!iso) return "—";
		const [y, m, d] = String(iso).slice(0, 10).split("-");
		return `${d}/${m}/${y}`;
	}

	function datetime_co(value) {
		return value ? frappe.datetime.str_to_user(value) : "—";
	}

	function new_request_id() {
		return (crypto.randomUUID && crypto.randomUUID()) || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
	}

	fabergray_erp.FacturacionMasiva = class FacturacionMasiva {
		constructor(page) {
			this.page = page;
			this.config = page.bulk_config || null;
			this.state = {
				view: "select", // select | confirm | progress | history
				filters: { date_from: "", date_to: "", customer: "", order: "", pick_list: "", issuer: "", state: "" },
				options: { issuer: "", payment_method: "", due_mode: "sugerido", due_days: null, due_date: "", replace_issuer: false, replace_terms: false },
				overrides: {},
				page: 1,
				data: null,
				loading: false,
				select_all: false,
				selected: new Set(),
				excluded: new Set(),
				expanded: new Set(),
				summary: null,
				values_confirmed: false,
				issuer_confirmed: false,
				submitting: false,
				request_id: null,
				batch: null,
				status: null,
				result_filter: "",
				status_page: 1,
				history: null,
				history_page: 1,
			};
			this.seq = 0;
			this.render_shell();
			const ready = this.config ? Promise.resolve(this.config) : this.call("get_config");
			ready.then((config) => {
				this.config = config;
				const active = (config.active || [])[0];
				if (active) {
					this.open_batch(active.name);
				} else {
					this.load_orders();
				}
			});
		}

		call(method, args, type) {
			return new Promise((resolve, reject) => {
				frappe.call({
					method: PREFIX + method,
					args: args || {},
					type: type || "GET",
					callback: (r) => resolve(r.message),
					error: (r) => reject(r),
				});
			});
		}

		// -- shell --------------------------------------------------------------
		render_shell() {
			this.$overlay = $(`
				<div class="fg-fm-overlay" role="dialog" aria-modal="true" aria-labelledby="fg-fm-title">
					<div class="fg-fm-modal">
						<div class="fg-fm-header">
							<div>
								<h2 id="fg-fm-title" class="fg-fm-title">${__("Facturación masiva")}</h2>
								<div class="fg-fm-subtitle">${__(
									"Cada pedido genera su propia factura y su propio consecutivo. La validación es automática; la revisión física no se marca."
								)}</div>
							</div>
							<div class="fg-fm-header-actions">
								<button type="button" class="fg-fm-link fg-fm-history-btn">${icon("clock", "fg-icon-sm")} ${__("Historial")}</button>
								<button type="button" class="fg-fm-close" aria-label="${__("Cerrar")}">${icon("x")}</button>
							</div>
						</div>
						<div class="fg-fm-body"></div>
					</div>
				</div>
			`).appendTo(this.page.$app);
			this.$body = this.$overlay.find(".fg-fm-body");
			this.$overlay.on("click", ".fg-fm-close", () => this.close());
			this.$overlay.on("click", ".fg-fm-history-btn", () => this.open_history());
			this._on_key = (e) => {
				if (e.key === "Escape") this.close();
			};
			$(document).on("keydown", this._on_key);
			$("body").addClass("fg-fm-scroll-lock");
			this.$body.html(`<div class="fg-fm-loading">${__("Cargando...")}</div>`);
		}

		close() {
			if (this.state.submitting) return;
			clearTimeout(this.poll_timer);
			clearTimeout(this.search_timer);
			$(document).off("keydown", this._on_key);
			$("body").removeClass("fg-fm-scroll-lock");
			this.$overlay.remove();
			this.page.load_all();
		}

		// -- selection step ------------------------------------------------------
		options_payload() {
			const o = this.state.options;
			return JSON.stringify({
				issuer: o.issuer || null,
				payment_method: o.payment_method || null,
				due_mode: o.due_mode,
				due_days: o.due_mode === "dias" ? o.due_days : null,
				due_date: o.due_mode === "fecha" ? o.due_date || null : null,
				replace_issuer: o.replace_issuer ? 1 : 0,
				replace_terms: o.replace_terms ? 1 : 0,
				overrides: this.state.overrides,
			});
		}

		filters_payload() {
			return JSON.stringify(this.state.filters);
		}

		load_orders(reset_page) {
			if (reset_page) this.state.page = 1;
			const seq = ++this.seq;
			this.state.loading = true;
			this.render();
			return this.call("get_orders", {
				filters: this.filters_payload(),
				options: this.options_payload(),
				page: this.state.page,
				page_length: PAGE_LENGTH,
			})
				.then((data) => {
					if (seq !== this.seq) return;
					this.state.data = data;
					// a selected order that no longer matches is dropped
					const names = new Set(data.all_names || []);
					for (const n of [...this.state.selected]) if (!names.has(n)) this.state.selected.delete(n);
				})
				.catch(() => {})
				.finally(() => {
					if (seq !== this.seq) return;
					this.state.loading = false;
					this.render();
				});
		}

		selected_count() {
			const data = this.state.data;
			if (!data) return 0;
			if (this.state.select_all) return data.all_names.length - this.state.excluded.size;
			return this.state.selected.size;
		}

		is_selected(name) {
			return this.state.select_all ? !this.state.excluded.has(name) : this.state.selected.has(name);
		}

		toggle(name, on) {
			if (this.state.select_all) {
				on ? this.state.excluded.delete(name) : this.state.excluded.add(name);
			} else {
				on ? this.state.selected.add(name) : this.state.selected.delete(name);
			}
		}

		render() {
			const view = this.state.view;
			if (view === "select") this.render_select();
			else if (view === "confirm") this.render_confirm();
			else if (view === "progress") this.render_progress();
			else if (view === "history") this.render_history();
		}

		render_select() {
			const s = this.state;
			const f = s.filters;
			const o = s.options;
			const cfg = this.config || {};
			const data = s.data;
			const issuers = cfg.issuers || [];
			const methods = cfg.payment_methods || [];
			const quick = cfg.due_quick_days || [0, 15, 30, 45, 60, 90];
			const selected = this.selected_count();

			const issuer_pills = issuers
				.map(
					(i) => `<button type="button" class="fg-fm-pill ${o.issuer === i.value ? "is-active" : ""}" data-opt="issuer" data-value="${esc(i.value)}">${esc(i.label)}</button>`
				)
				.join("");
			const method_pills = methods
				.map(
					(m) => `<button type="button" class="fg-fm-pill ${o.payment_method === m ? "is-active" : ""}" data-opt="payment_method" data-value="${esc(m)}">${esc(m)}</button>`
				)
				.join("");
			const due_pills = [
				`<button type="button" class="fg-fm-pill ${o.due_mode === "sugerido" ? "is-active" : ""}" data-due="sugerido">${__("Según forma de pago")}</button>`,
			]
				.concat(
					quick.map(
						(d) =>
							`<button type="button" class="fg-fm-pill ${o.due_mode === "dias" && o.due_days === d ? "is-active" : ""}" data-due="dias" data-days="${d}">${
								d === 0 ? __("Hoy") : __("{0} días", [d])
							}</button>`
					)
				)
				.concat([
					`<button type="button" class="fg-fm-pill ${o.due_mode === "fecha" ? "is-active" : ""}" data-due="fecha">${__("Fecha personalizada")}</button>`,
				])
				.join("");

			const rows = data ? data.rows : [];
			const page_names = rows.map((r) => r.pick_list);
			const page_all = page_names.length && page_names.every((n) => this.is_selected(n));
			const total = data ? data.total : 0;
			const pages = Math.max(1, Math.ceil(total / PAGE_LENGTH));

			this.$body.html(`
				<section class="fg-fm-panel">
					<div class="fg-fm-filters">
						<label>${__("Desde")}<input type="date" class="fg-fm-input" data-filter="date_from" value="${esc(f.date_from)}"></label>
						<label>${__("Hasta")}<input type="date" class="fg-fm-input" data-filter="date_to" value="${esc(f.date_to)}"></label>
						<label>${__("Cliente")}<input type="text" class="fg-fm-input" data-filter="customer" value="${esc(f.customer)}" placeholder="${__("Nombre o código")}"></label>
						<label>${__("Número de pedido")}<input type="text" class="fg-fm-input" data-filter="order" value="${esc(f.order)}" placeholder="PEDIDO-..."></label>
						<label>${__("Pick List")}<input type="text" class="fg-fm-input" data-filter="pick_list" value="${esc(f.pick_list)}" placeholder="STO-PICK-..."></label>
						<label>${__("Empresa asignada")}<select class="fg-fm-input" data-filter="issuer">
							<option value="">${__("Todas")}</option>
							<option value="${esc(cfg.issuer_none)}" ${f.issuer === cfg.issuer_none ? "selected" : ""}>${__("Sin asignar")}</option>
							${issuers.map((i) => `<option value="${esc(i.value)}" ${f.issuer === i.value ? "selected" : ""}>${esc(i.label)}</option>`).join("")}
						</select></label>
						<label>${__("Estado de alistamiento")}<select class="fg-fm-input" data-filter="state">
							<option value="">${__("Todos")}</option>
							${(cfg.states || []).map((st) => `<option value="${esc(st.value)}" ${f.state === st.value ? "selected" : ""}>${esc(st.label)}</option>`).join("")}
						</select></label>
					</div>
				</section>
				<section class="fg-fm-panel fg-fm-general">
					<div class="fg-fm-general-row">
						<span class="fg-fm-general-label">${__("Empresa emisora")}</span>
						<div class="fg-fm-pills">${issuer_pills}</div>
					</div>
					<div class="fg-fm-general-row">
						<span class="fg-fm-general-label">${__("Forma de pago")}</span>
						<div class="fg-fm-pills">${method_pills}</div>
					</div>
					<div class="fg-fm-general-row">
						<span class="fg-fm-general-label">${__("Vencimiento")}</span>
						<div class="fg-fm-pills">${due_pills}
							${o.due_mode === "fecha" ? `<input type="date" class="fg-fm-input fg-fm-due-date" min="${esc(cfg.today)}" value="${esc(o.due_date)}">` : ""}
						</div>
					</div>
					<div class="fg-fm-general-row fg-fm-general-checks">
						<label class="fg-fm-check"><input type="checkbox" data-opt-check="replace_issuer" ${o.replace_issuer ? "checked" : ""}> ${__(
							"Reemplazar la empresa ya asignada en los pedidos"
						)}</label>
						<label class="fg-fm-check"><input type="checkbox" data-opt-check="replace_terms" ${o.replace_terms ? "checked" : ""}> ${__(
							"Reemplazar la forma de pago y el vencimiento ya registrados"
						)}</label>
						<span class="fg-fm-hint">${__("Sin marcar, se conservan y se muestra un aviso. Los cambios individuales se hacen en cada fila.")}</span>
					</div>
				</section>
				<div class="fg-fm-selbar">
					<span class="fg-fm-selcount"><strong>${selected}</strong> ${__("seleccionados")} · ${total} ${__("pedidos pendientes con estos filtros")}</span>
					<div class="fg-fm-selbar-actions">
						<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-select-all" ${!total ? "disabled" : ""}>${__("Seleccionar todos los resultados")}</button>
						<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-clear" ${!selected ? "disabled" : ""}>${__("Limpiar selección")}</button>
					</div>
				</div>
				<div class="fg-fm-table-wrap ${s.loading ? "is-loading" : ""}">
					<table class="fg-fm-table">
						<thead><tr>
							<th class="fg-fm-col-check"><input type="checkbox" class="fg-fm-page-check" ${page_all ? "checked" : ""} aria-label="${__("Seleccionar página")}"></th>
							<th>${__("Pedido")}</th>
							<th>${__("Cliente")}</th>
							<th>${__("Fecha")}</th>
							<th class="fg-fm-num">${__("Ref.")}</th>
							<th>${__("Cantidades facturables")}</th>
							<th class="fg-fm-num">${__("Valor total")}</th>
							<th>${__("Empresa emisora")}</th>
							<th>${__("Forma de pago")}</th>
							<th>${__("Vencimiento")}</th>
							<th>${__("Elegibilidad")}</th>
						</tr></thead>
						<tbody>${
							rows.length
								? rows.map((r) => this.render_row(r)).join("")
								: `<tr><td colspan="11" class="fg-fm-empty">${s.loading ? __("Cargando...") : __("No hay pedidos pendientes de facturación con estos filtros.")}</td></tr>`
						}</tbody>
					</table>
				</div>
				<div class="fg-fm-footer">
					<div class="fg-fm-pager">
						<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-prev" ${s.page <= 1 ? "disabled" : ""}>${icon("chevron-left", "fg-icon-sm")}</button>
						<span>${__("Página {0} de {1}", [s.page, pages])}</span>
						<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-next" ${s.page >= pages ? "disabled" : ""}>${icon("chevron-right", "fg-icon-sm")}</button>
					</div>
					<button type="button" class="fg-fm-btn fg-fm-btn--primary fg-fm-review" ${!selected ? "disabled" : ""}>${__("REVISAR Y CONFIRMAR ({0})", [selected])}</button>
				</div>
			`);
			this.bind_select();
		}

		render_row(r) {
			const cfg = this.config || {};
			const ov = this.state.overrides[r.pick_list] || {};
			const checked = this.is_selected(r.pick_list);
			const expanded = this.state.expanded.has(r.pick_list);
			const status = r.eligible
				? `<span class="fg-fm-badge fg-fm-badge--ok">${__("Elegible")}</span>`
				: `<span class="fg-fm-badge fg-fm-badge--no">${__("Excluido")}</span><div class="fg-fm-reason">${esc(r.reason)}</div>`;
			const warnings = (r.warnings || []).map((w) => `<div class="fg-fm-warning">${icon("triangle-alert", "fg-icon-sm")} ${esc(w)}</div>`).join("");
			const state_badge =
				r.state === "faltantes"
					? `<span class="fg-fm-badge fg-fm-badge--warn">${esc(r.state_label)}</span>`
					: r.state === "parcial"
					? `<span class="fg-fm-badge fg-fm-badge--info">${esc(r.state_label)}</span>`
					: "";
			const issuer_select = `<select class="fg-fm-input fg-fm-row-input" data-row-opt="issuer" data-name="${esc(r.pick_list)}">
				<option value="">${r.issuer && !ov.issuer ? esc(r.issuer_label) + " · " + (r.issuer_source === "pedido" ? __("asignada") : __("general")) : __("General")}</option>
				${(cfg.issuers || []).map((i) => `<option value="${esc(i.value)}" ${ov.issuer === i.value ? "selected" : ""}>${esc(i.label)}</option>`).join("")}
			</select>`;
			const method_select = `<select class="fg-fm-input fg-fm-row-input" data-row-opt="payment_method" data-name="${esc(r.pick_list)}">
				<option value="">${r.payment_method && !ov.payment_method ? esc(r.payment_method) + " · " + (r.terms_source === "pedido" ? __("registrada") : __("general")) : __("General")}</option>
				${(cfg.payment_methods || []).map((m) => `<option value="${esc(m)}" ${ov.payment_method === m ? "selected" : ""}>${esc(m)}</option>`).join("")}
			</select>`;
			const due_input = `<input type="date" class="fg-fm-input fg-fm-row-input" data-row-opt="due_date" data-name="${esc(r.pick_list)}" value="${esc(ov.due_date || r.due_date || "")}" min="${esc(cfg.today)}">`;
			const lines = expanded
				? `<tr class="fg-fm-lines"><td></td><td colspan="10"><table class="fg-fm-subtable"><thead><tr><th>${__("Producto")}</th><th class="fg-fm-num">${__("Cantidad")}</th><th>${__("Unidad")}</th><th class="fg-fm-num">${__("Precio")}</th><th class="fg-fm-num">${__("Total")}</th></tr></thead><tbody>${(r.lines || [])
						.map(
							(l) => `<tr><td>${esc(l.description)} <span class="fg-fm-muted">${esc(l.item_code)}</span></td><td class="fg-fm-num">${esc(l.qty)}</td><td>${esc(l.uom)}</td><td class="fg-fm-num">${money(l.rate)}</td><td class="fg-fm-num">${money(l.amount)}</td></tr>`
						)
						.join("")}</tbody></table></td></tr>`
				: "";
			return `
				<tr class="fg-fm-row ${r.eligible ? "" : "is-excluded"} ${checked ? "is-selected" : ""}" data-name="${esc(r.pick_list)}">
					<td class="fg-fm-col-check"><input type="checkbox" class="fg-fm-row-check" ${checked ? "checked" : ""} aria-label="${esc(r.pick_list)}"></td>
					<td><div class="fg-fm-strong">${esc(r.commercial_name || r.sales_order || "—")}</div><div class="fg-fm-muted">${esc(r.pick_list)}</div>${state_badge}</td>
					<td>${esc(r.customer_name || r.customer)}</td>
					<td>${date_co(r.order_date)}</td>
					<td class="fg-fm-num">${r.eligible ? `<button type="button" class="fg-fm-link fg-fm-expand">${r.references}</button>` : "—"}</td>
					<td>${esc(r.quantities || "—")}</td>
					<td class="fg-fm-num fg-fm-strong">${r.eligible ? money(r.total) : "—"}</td>
					<td>${issuer_select}</td>
					<td>${method_select}</td>
					<td>${due_input}</td>
					<td>${status}${warnings}</td>
				</tr>${lines}`;
		}

		bind_select() {
			const s = this.state;
			const $b = this.$body;
			$b.find("[data-filter]").on("change input", (e) => {
				const key = $(e.currentTarget).data("filter");
				s.filters[key] = $(e.currentTarget).val();
				clearTimeout(this.search_timer);
				this.search_timer = setTimeout(() => this.load_orders(true), e.type === "input" ? 400 : 0);
			});
			$b.find("[data-opt]").on("click", (e) => {
				const $t = $(e.currentTarget);
				const key = $t.data("opt");
				const value = String($t.data("value"));
				s.options[key] = s.options[key] === value ? "" : value;
				this.load_orders();
			});
			$b.find("[data-due]").on("click", (e) => {
				const $t = $(e.currentTarget);
				s.options.due_mode = $t.data("due");
				s.options.due_days = s.options.due_mode === "dias" ? Number($t.data("days")) : null;
				if (s.options.due_mode !== "fecha") s.options.due_date = "";
				this.load_orders();
			});
			$b.find(".fg-fm-due-date").on("change", (e) => {
				s.options.due_date = $(e.currentTarget).val();
				this.load_orders();
			});
			$b.find("[data-opt-check]").on("change", (e) => {
				s.options[$(e.currentTarget).data("opt-check")] = e.currentTarget.checked;
				this.load_orders();
			});
			$b.find(".fg-fm-row-input").on("change", (e) => {
				const $t = $(e.currentTarget);
				const name = $t.data("name");
				const key = $t.data("row-opt");
				const value = $t.val();
				const ov = { ...(s.overrides[name] || {}) };
				if (value) ov[key] = value;
				else delete ov[key];
				if (Object.keys(ov).length) s.overrides[name] = ov;
				else delete s.overrides[name];
				this.load_orders();
			});
			$b.find(".fg-fm-row-check").on("change", (e) => {
				const name = $(e.currentTarget).closest("tr").data("name");
				this.toggle(name, e.currentTarget.checked);
				this.render();
			});
			$b.find(".fg-fm-page-check").on("change", (e) => {
				for (const r of (s.data && s.data.rows) || []) this.toggle(r.pick_list, e.currentTarget.checked);
				this.render();
			});
			$b.find(".fg-fm-expand").on("click", (e) => {
				const name = $(e.currentTarget).closest("tr").data("name");
				s.expanded.has(name) ? s.expanded.delete(name) : s.expanded.add(name);
				this.render();
			});
			$b.find(".fg-fm-select-all").on("click", () => {
				s.select_all = true;
				s.excluded = new Set();
				s.selected = new Set();
				this.render();
			});
			$b.find(".fg-fm-clear").on("click", () => {
				s.select_all = false;
				s.excluded = new Set();
				s.selected = new Set();
				this.render();
			});
			$b.find(".fg-fm-prev").on("click", () => {
				s.page = Math.max(1, s.page - 1);
				this.load_orders();
			});
			$b.find(".fg-fm-next").on("click", () => {
				s.page += 1;
				this.load_orders();
			});
			$b.find(".fg-fm-review").on("click", () => this.load_summary());
		}

		selection_payload() {
			const s = this.state;
			return {
				filters: this.filters_payload(),
				options: this.options_payload(),
				select_all: s.select_all ? 1 : 0,
				pick_lists: JSON.stringify(s.select_all ? [] : [...s.selected]),
				excluded_pick_lists: JSON.stringify(s.select_all ? [...s.excluded] : []),
			};
		}

		// -- confirmation step ---------------------------------------------------
		load_summary() {
			this.state.view = "confirm";
			this.state.summary = null;
			this.state.values_confirmed = false;
			this.state.issuer_confirmed = false;
			this.state.request_id = new_request_id();
			this.$body.html(`<div class="fg-fm-loading">${__("Validando automáticamente los pedidos seleccionados...")}</div>`);
			this.call("get_summary", this.selection_payload(), "POST")
				.then((summary) => {
					this.state.summary = summary;
					this.render();
				})
				.catch(() => {
					this.state.view = "select";
					this.render();
				});
		}

		render_confirm() {
			const data = this.state.summary;
			if (!data) return;
			const s = data.summary;
			const issuers = s.by_issuer
				.map(
					(i) => `<div class="fg-fm-card"><div class="fg-fm-card-label">${esc(i.issuer_label)}</div><div class="fg-fm-card-value">${money(i.total)}</div><div class="fg-fm-muted">${__("{0} factura(s)", [i.count])}</div></div>`
				)
				.join("");
			const terms = s.by_payment_method.map((t) => `<li><strong>${esc(t.payment_method)}</strong>: ${__("{0} pedido(s)", [t.count])} · ${money(t.total)}</li>`).join("");
			const dues = s.by_due_date.map((d) => `<li><strong>${date_co(d.due_date)}</strong>: ${__("{0} pedido(s)", [d.count])}</li>`).join("");
			const notes = [
				s.issuer_changes ? __("{0} pedido(s) cambian la empresa ya asignada.", [s.issuer_changes]) : null,
				s.terms_replaced ? __("{0} pedido(s) reemplazan condiciones ya registradas.", [s.terms_replaced]) : null,
				s.production_pending ? __("{0} pedido(s) incluyen productos enviados a Producción: se factura solo lo alistado.", [s.production_pending]) : null,
				s.with_shortage ? __("{0} pedido(s) autorizados con faltantes: se factura lo pedido y no se despachan hasta completarse.", [s.with_shortage]) : null,
			].filter(Boolean);
			const excluded = data.excluded_rows
				.map((r) => `<tr><td>${esc(r.commercial_name || r.pick_list)}<div class="fg-fm-muted">${esc(r.pick_list)}</div></td><td>${esc(r.customer_name || "")}</td><td>${esc(r.reason)}</td></tr>`)
				.join("");
			const eligible = data.eligible_rows
				.map(
					(r) => `<tr><td>${esc(r.commercial_name || r.pick_list)}<div class="fg-fm-muted">${esc(r.pick_list)}</div></td><td>${esc(r.customer_name)}</td><td>${esc(r.issuer_label)}${
						r.issuer_changed ? ` <span class="fg-fm-badge fg-fm-badge--warn">${__("cambia")}</span>` : ""
					}</td><td>${esc(r.payment_method)}</td><td>${date_co(r.due_date)}</td><td class="fg-fm-num">${money(r.total)}</td></tr>`
				)
				.join("");
			const issuer_line = s.by_issuer.map((i) => `${esc(i.issuer_label)} (${i.count})`).join(", ");
			const can = s.eligible > 0 && this.state.values_confirmed && this.state.issuer_confirmed && !this.state.submitting;
			this.$body.html(`
				<div class="fg-fm-kpis">
					<div class="fg-fm-kpi"><span>${__("Seleccionados")}</span><strong>${s.selected}</strong></div>
					<div class="fg-fm-kpi is-ok"><span>${__("Elegibles")}</span><strong>${s.eligible}</strong></div>
					<div class="fg-fm-kpi is-no"><span>${__("Excluidos")}</span><strong>${s.excluded}</strong></div>
					<div class="fg-fm-kpi is-total"><span>${__("Total a facturar")}</span><strong>${money(s.total)}</strong></div>
				</div>
				<h3 class="fg-fm-h3">${__("Totales por empresa emisora")}</h3>
				<div class="fg-fm-cards">${issuers || `<div class="fg-fm-muted">—</div>`}</div>
				<div class="fg-fm-two">
					<div><h3 class="fg-fm-h3">${__("Condiciones de pago")}</h3><ul class="fg-fm-list">${terms || "<li>—</li>"}</ul></div>
					<div><h3 class="fg-fm-h3">${__("Vencimientos")}</h3><ul class="fg-fm-list">${dues || "<li>—</li>"}</ul></div>
				</div>
				${notes.length ? `<div class="fg-fm-notes">${notes.map((n) => `<div>${icon("info", "fg-icon-sm")} ${esc(n)}</div>`).join("")}</div>` : ""}
				<details class="fg-fm-details" ${s.eligible <= 15 ? "open" : ""}>
					<summary>${__("Pedidos que se facturarán ({0})", [s.eligible])}</summary>
					<div class="fg-fm-table-wrap fg-fm-table-wrap--short"><table class="fg-fm-table"><thead><tr><th>${__("Pedido")}</th><th>${__("Cliente")}</th><th>${__("Empresa")}</th><th>${__("Forma de pago")}</th><th>${__("Vencimiento")}</th><th class="fg-fm-num">${__("Valor")}</th></tr></thead><tbody>${eligible}</tbody></table></div>
				</details>
				${
					excluded
						? `<details class="fg-fm-details" open><summary>${__("Pedidos excluidos ({0}) y motivo", [s.excluded])}</summary><div class="fg-fm-table-wrap fg-fm-table-wrap--short"><table class="fg-fm-table"><thead><tr><th>${__("Pedido")}</th><th>${__("Cliente")}</th><th>${__("Motivo")}</th></tr></thead><tbody>${excluded}</tbody></table></div></details>`
						: ""
				}
				<div class="fg-fm-confirm-box">
					<label class="fg-fm-check"><input type="checkbox" class="fg-fm-values-ok" ${this.state.values_confirmed ? "checked" : ""}> ${__(
						"Confirmo los valores: {0} factura(s) por un total de {1}.",
						[s.eligible, money(s.total)]
					)}</label>
					<label class="fg-fm-check"><input type="checkbox" class="fg-fm-issuer-ok" ${this.state.issuer_confirmed ? "checked" : ""}> ${__(
						"Confirmo la empresa emisora de cada factura: {0}.",
						[issuer_line || "—"]
					)}</label>
					<div class="fg-fm-hint">${esc(data.confirmation_text)}</div>
				</div>
				<div class="fg-fm-footer">
					<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-back">${icon("chevron-left", "fg-icon-sm")} ${__("Volver a la selección")}</button>
					<button type="button" class="fg-fm-btn fg-fm-btn--success fg-fm-submit" ${can ? "" : "disabled"}>${
						this.state.submitting ? __("Enviando...") : __("FACTURAR PEDIDOS SELECCIONADOS")
					}</button>
				</div>
			`);
			const $b = this.$body;
			$b.find(".fg-fm-values-ok").on("change", (e) => {
				this.state.values_confirmed = e.currentTarget.checked;
				this.render();
			});
			$b.find(".fg-fm-issuer-ok").on("change", (e) => {
				this.state.issuer_confirmed = e.currentTarget.checked;
				this.render();
			});
			$b.find(".fg-fm-back").on("click", () => {
				this.state.view = "select";
				this.load_orders();
			});
			$b.find(".fg-fm-submit").on("click", () => this.submit());
		}

		submit() {
			if (this.state.submitting) return;
			this.state.submitting = true;
			this.render();
			this.call(
				"confirm",
				{
					...this.selection_payload(),
					values_confirmed: 1,
					issuer_confirmed: 1,
					fingerprint: this.state.summary.fingerprint,
					client_request_id: this.state.request_id,
				},
				"POST"
			)
				.then((status) => {
					this.state.submitting = false;
					this.state.select_all = false;
					this.state.selected = new Set();
					this.state.excluded = new Set();
					this.state.overrides = {};
					if ((status.not_inserted || []).length) {
						frappe.msgprint({
							title: __("Pedidos no incluidos"),
							indicator: "orange",
							message: status.not_inserted.map((n) => `${esc(n.pick_list)}: ${esc(n.reason)}`).join("<br>"),
						});
					}
					this.show_status(status);
				})
				.catch(() => {
					this.state.submitting = false;
					this.render();
				});
		}

		// -- progress / results --------------------------------------------------
		open_batch(name) {
			this.state.view = "progress";
			this.state.batch = name;
			this.state.result_filter = "";
			this.state.status_page = 1;
			this.refresh_status();
		}

		show_status(status) {
			this.state.view = "progress";
			this.state.batch = status.name;
			this.state.status = status;
			this.render();
			this.schedule_poll();
		}

		schedule_poll() {
			clearTimeout(this.poll_timer);
			const st = this.state.status;
			const pdf_busy = st && (st.pdf_status === "Generando" || (st.finished && st.invoiced && !st.pdf_status));
			if (st && (!st.finished || pdf_busy) && this.state.view === "progress") {
				this.poll_timer = setTimeout(() => this.refresh_status(), 2000);
			}
		}

		refresh_status() {
			return this.call("get_status", {
				batch_name: this.state.batch,
				result: this.state.result_filter || null,
				page: this.state.status_page,
				page_length: 50,
			})
				.then((status) => {
					if (this.state.view !== "progress") return;
					this.state.status = status;
					this.render();
					this.schedule_poll();
				})
				.catch(() => {});
		}

		render_progress() {
			const st = this.state.status;
			if (!st) {
				this.$body.html(`<div class="fg-fm-loading">${__("Cargando...")}</div>`);
				return;
			}
			const pct = Math.min(100, st.progress_percent || 0);
			const items = st.items
				.map((it) => {
					const cls = { Facturado: "ok", Error: "no", Omitido: "warn", Pendiente: "info" }[it.result] || "info";
					const view_btn =
						it.result === "Facturado"
							? `<button type="button" class="fg-fm-btn fg-fm-btn--small fg-fm-view" data-pick-list="${esc(it.pick_list)}">${icon("eye", "fg-icon-sm")} ${__("VER FACTURA")}</button>`
							: "";
					const pdf = it.result === "Facturado" && it.pdf_status === "Error" ? `<div class="fg-fm-reason">${__("PDF")}: ${esc(it.pdf_error)}</div>` : "";
					return `<tr>
						<td class="fg-fm-strong">${esc(it.invoice_number_display || "—")}</td>
						<td>${esc(it.issuer_label || "—")}</td>
						<td>${esc(it.customer_name || "")}</td>
						<td>${esc(it.commercial_name || it.sales_order || "")}<div class="fg-fm-muted">${esc(it.pick_list)}</div></td>
						<td class="fg-fm-num">${money(it.result === "Facturado" ? it.invoiced_total : it.expected_total)}</td>
						<td><span class="fg-fm-badge fg-fm-badge--${cls}">${esc(it.result)}</span>${
						it.result !== "Facturado" && it.message ? `<div class="fg-fm-reason">${esc(it.message)}</div>` : ""
					}${pdf}</td>
						<td>${view_btn}</td>
					</tr>`;
				})
				.join("");
			const filters = ["", "Facturado", "Error", "Omitido", "Pendiente"]
				.map((r) => `<button type="button" class="fg-fm-pill ${this.state.result_filter === r ? "is-active" : ""}" data-result="${r}">${r ? esc(r) : __("Todos")}</button>`)
				.join("");
			const pdf_ready = st.pdf_ready;
			const pdf_line = !st.finished
				? ""
				: st.pdf_status === "Generando" || (st.invoiced && !st.pdf_status)
				? `<div class="fg-fm-pdf-line">${icon("loader-circle", "fg-icon-sm fg-fm-spin")} ${__("Generando los PDF de las facturas...")}</div>`
				: st.pdf_status
				? `<div class="fg-fm-pdf-line">${__("PDF")}: <strong>${esc(st.pdf_status)}</strong>${st.pdf_error ? ` — ${esc(st.pdf_error)}` : ""}${
						st.pdf_generated_on ? ` · ${datetime_co(st.pdf_generated_on)}` : ""
				  }</div>`
				: "";
			const total_items = st.items_total || 0;
			const pages = Math.max(1, Math.ceil(total_items / 50));
			this.$body.html(`
				<div class="fg-fm-progress-head">
					<div>
						<div class="fg-fm-strong">${esc(st.name)} · ${esc(st.status)}</div>
						<div class="fg-fm-muted">${__("Ejecutado por {0}", [esc(st.requested_by_name)])} · ${__("Inicio")}: ${datetime_co(st.started_on || st.queued_on)}${
				st.finished_on ? ` · ${__("Fin")}: ${datetime_co(st.finished_on)}` : ""
			}</div>
					</div>
					<div class="fg-fm-strong">${pct}%</div>
				</div>
				<div class="fg-fm-bar"><div class="fg-fm-bar-fill" style="width:${pct}%"></div></div>
				<div class="fg-fm-kpis">
					<div class="fg-fm-kpi"><span>${__("Procesados")}</span><strong>${st.processed} / ${st.total_selected}</strong></div>
					<div class="fg-fm-kpi is-ok"><span>${__("Facturas generadas")}</span><strong>${st.invoiced}</strong></div>
					<div class="fg-fm-kpi is-no"><span>${__("Fallidos")}</span><strong>${st.failed}</strong></div>
					<div class="fg-fm-kpi"><span>${__("Omitidos")}</span><strong>${st.skipped}</strong></div>
					<div class="fg-fm-kpi"><span>${__("Restantes")}</span><strong>${st.pending}</strong></div>
					<div class="fg-fm-kpi is-total"><span>${__("Total facturado")}</span><strong>${money(st.invoiced_total)}</strong></div>
				</div>
				${st.last_error ? `<div class="fg-fm-notes is-error">${esc(st.last_error).slice(0, 300)}</div>` : ""}
				${pdf_line}
				<div class="fg-fm-actions">
					<button type="button" class="fg-fm-btn fg-fm-btn--primary fg-fm-dl-pdf" ${pdf_ready ? "" : "disabled"}>${icon("file-text", "fg-icon-sm")} ${__("DESCARGAR FACTURAS EN PDF")}</button>
					<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-print" ${pdf_ready ? "" : "disabled"}>${icon("printer", "fg-icon-sm")} ${__("IMPRIMIR TODAS")}</button>
					<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-dl-zip" ${st.zip_ready ? "" : "disabled"}>${icon("download", "fg-icon-sm")} ${__("DESCARGAR ZIP")}</button>
					${st.finished && st.invoiced ? `<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-regen">${icon("refresh-cw", "fg-icon-sm")} ${__("REGENERAR PDF")}</button>` : ""}
					${st.can_retry ? `<button type="button" class="fg-fm-btn fg-fm-btn--warn fg-fm-retry">${__("REINTENTAR FALLIDOS ({0})", [st.failed])}</button>` : ""}
					${st.can_resume ? `<button type="button" class="fg-fm-btn fg-fm-btn--warn fg-fm-resume">${__("REANUDAR")}</button><button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-close-batch">${__("CERRAR SIN PROCESAR")}</button>` : ""}
				</div>
				<div class="fg-fm-pills fg-fm-result-filter">${filters}</div>
				<div class="fg-fm-table-wrap">
					<table class="fg-fm-table">
						<thead><tr><th>${__("Factura")}</th><th>${__("Empresa emisora")}</th><th>${__("Cliente")}</th><th>${__("Pedido")}</th><th class="fg-fm-num">${__("Valor")}</th><th>${__("Resultado")}</th><th></th></tr></thead>
						<tbody>${items || `<tr><td colspan="7" class="fg-fm-empty">—</td></tr>`}</tbody>
					</table>
				</div>
				<div class="fg-fm-footer">
					<div class="fg-fm-pager">
						<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-sprev" ${this.state.status_page <= 1 ? "disabled" : ""}>${icon("chevron-left", "fg-icon-sm")}</button>
						<span>${__("Página {0} de {1}", [this.state.status_page, pages])}</span>
						<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-snext" ${this.state.status_page >= pages ? "disabled" : ""}>${icon("chevron-right", "fg-icon-sm")}</button>
					</div>
					<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-new" ${st.finished ? "" : "disabled"}>${__("Nueva facturación masiva")}</button>
				</div>
			`);
			const $b = this.$body;
			const url = (method) => `/api/method/${PREFIX}${method}?batch_name=${encodeURIComponent(st.name)}`;
			$b.find(".fg-fm-dl-pdf").on("click", () => window.open(url("download_pdf")));
			$b.find(".fg-fm-print").on("click", () => window.open(url("print_pdf"), "_blank"));
			$b.find(".fg-fm-dl-zip").on("click", () => window.open(url("download_zip")));
			$b.find(".fg-fm-view").on("click", (e) => {
				frappe
					.xcall("fabergray_erp.api.facturacion.get_invoice_pdf_view_url", { pick_list_name: $(e.currentTarget).data("pick-list") })
					.then((link) => window.open(link, "_blank"));
			});
			const action = (method) => () =>
				this.call(method, { batch_name: st.name }, "POST")
					.then((status) => this.show_status(status))
					.catch(() => {});
			$b.find(".fg-fm-regen").on("click", action("regenerate_pdf"));
			$b.find(".fg-fm-retry").on("click", action("retry_failed"));
			$b.find(".fg-fm-resume").on("click", action("resume"));
			$b.find(".fg-fm-close-batch").on("click", () =>
				frappe.confirm(__("Los pedidos pendientes de este lote no se facturarán. ¿Cerrar el lote?"), action("close"))
			);
			$b.find("[data-result]").on("click", (e) => {
				this.state.result_filter = $(e.currentTarget).data("result") || "";
				this.state.status_page = 1;
				this.refresh_status();
			});
			$b.find(".fg-fm-sprev").on("click", () => {
				this.state.status_page = Math.max(1, this.state.status_page - 1);
				this.refresh_status();
			});
			$b.find(".fg-fm-snext").on("click", () => {
				this.state.status_page += 1;
				this.refresh_status();
			});
			$b.find(".fg-fm-new").on("click", () => {
				clearTimeout(this.poll_timer);
				this.state.view = "select";
				this.state.status = null;
				this.load_orders(true);
			});
		}

		// -- history ---------------------------------------------------------------
		open_history() {
			if (this.state.submitting) return;
			clearTimeout(this.poll_timer);
			this.state.view = "history";
			this.$body.html(`<div class="fg-fm-loading">${__("Cargando...")}</div>`);
			this.call("get_history", { page: this.state.history_page, page_length: 20 })
				.then((h) => {
					this.state.history = h;
					this.render();
				})
				.catch(() => {});
		}

		render_history() {
			const h = this.state.history;
			if (!h) return;
			const rows = h.rows
				.map(
					(r) => `<tr>
						<td class="fg-fm-strong">${esc(r.name)}</td>
						<td>${esc(r.status)}</td>
						<td>${esc(r.requested_by_name)}</td>
						<td>${datetime_co(r.started_on || r.queued_on)}</td>
						<td class="fg-fm-num">${r.total_selected}</td>
						<td class="fg-fm-num">${r.invoiced_count}</td>
						<td class="fg-fm-num">${r.failed_count}</td>
						<td class="fg-fm-num">${r.skipped_count}</td>
						<td class="fg-fm-num">${money(r.invoiced_total)}</td>
						<td>${esc(r.pdf_status || "—")}</td>
						<td><button type="button" class="fg-fm-btn fg-fm-btn--small fg-fm-open" data-name="${esc(r.name)}">${__("Ver")}</button></td>
					</tr>`
				)
				.join("");
			this.$body.html(`
				<h3 class="fg-fm-h3">${__("Historial de facturaciones masivas")}</h3>
				<div class="fg-fm-table-wrap">
					<table class="fg-fm-table">
						<thead><tr><th>${__("Lote")}</th><th>${__("Estado")}</th><th>${__("Usuario")}</th><th>${__("Fecha y hora")}</th><th class="fg-fm-num">${__("Pedidos")}</th><th class="fg-fm-num">${__("Facturas")}</th><th class="fg-fm-num">${__("Fallidos")}</th><th class="fg-fm-num">${__("Omitidos")}</th><th class="fg-fm-num">${__("Total")}</th><th>${__("PDF")}</th><th></th></tr></thead>
						<tbody>${rows || `<tr><td colspan="11" class="fg-fm-empty">${__("Todavía no hay facturaciones masivas.")}</td></tr>`}</tbody>
					</table>
				</div>
				<div class="fg-fm-footer">
					<button type="button" class="fg-fm-btn fg-fm-btn--ghost fg-fm-back">${icon("chevron-left", "fg-icon-sm")} ${__("Volver")}</button>
				</div>
			`);
			this.$body.find(".fg-fm-open").on("click", (e) => this.open_batch($(e.currentTarget).data("name")));
			this.$body.find(".fg-fm-back").on("click", () => {
				this.state.view = "select";
				this.load_orders();
			});
		}
	};
})();

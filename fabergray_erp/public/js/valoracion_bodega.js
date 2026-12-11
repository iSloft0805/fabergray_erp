// Copyright (c) 2026, Fabrigray SAS and contributors
// For license information, please see license.txt
//
// Bodega -- "Productos sin tasa de valoración". Lists EVERY product a forced
// completion cannot value (grouped by product: one cost per product, never
// repeated per order), and lets Jefe de Bodega / System Manager register
// the real unit cost (motivo + referencia de compra). Suggestions (last real
// purchase cost, other warehouses, buying prices) are shown with their
// source, date, currency and unit and are NEVER applied automatically: the
// user copies one explicitly or types the cost. Every rule (who, > 0,
// concurrency, ERPNext's own conditions) lives on the server
// (fabergray_erp.api.valoracion / fulfillment.valuation_service).

frappe.provide("fabergray_erp");

(function () {
	const esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));
	const icon = (name, cls) => `<svg class="fg-icon ${cls || ""}"><use href="#icon-${name}"></use></svg>`;
	const qty = (v) => {
		const n = Math.round((Number(v) || 0) * 1000) / 1000;
		return String(n).replace(".", ",");
	};
	const money = (v, currency) => {
		const n = Math.round((Number(v) || 0) * 100) / 100;
		const [int, dec] = Math.abs(n).toFixed(2).split(".");
		return `${n < 0 ? "-" : ""}$ ${int.replace(/\B(?=(\d{3})+(?!\d))/g, ".")}${dec !== "00" ? "," + dec : ""}${currency ? " " + currency : ""}`;
	};
	const date_co = (iso) => {
		if (!iso) return "—";
		const [y, m, d] = String(iso).slice(0, 10).split("-");
		return `${d}/${m}/${y}`;
	};

	fabergray_erp.ValoracionBodega = class ValoracionBodega {
		// opts: {groups, can_register, currency, intro, register_args: {pick_list}|{batch},
		//        save_label, on_saved(result) -> Promise, alt_label, on_alt() -> Promise}
		constructor(opts) {
			this.opts = opts;
			this.values = {};
			this.overwrite = new Set();
			this.busy = false;
			this.render_shell();
			this.render();
		}

		static open(opts) {
			return new fabergray_erp.ValoracionBodega(opts);
		}

		// frappe.call wrapper: rejects with the error body (exc_type, ...).
		static call(method, args, type) {
			return new Promise((resolve, reject) => {
				frappe.call({
					method: "fabergray_erp.api.valoracion." + method,
					args: args || {},
					type: type || "GET",
					callback: (r) => resolve(r.message),
					error: (r) => reject(r || {}),
				});
			});
		}

		render_shell() {
			this.$overlay = $(`
				<div class="fg-val-overlay" role="dialog" aria-modal="true" aria-labelledby="fg-val-title">
					<div class="fg-val-modal">
						<div class="fg-val-header">
							<div>
								<h2 id="fg-val-title" class="fg-val-title">${icon("triangle-alert")} ${__("Productos sin tasa de valoración")}</h2>
								<div class="fg-val-subtitle">${esc(this.opts.intro || "")}</div>
							</div>
							<button type="button" class="fg-val-close" aria-label="${__("Cerrar")}">${icon("x")}</button>
						</div>
						<div class="fg-val-body"></div>
						<div class="fg-val-footer"></div>
					</div>
				</div>
			`).appendTo("body");
			this.$body = this.$overlay.find(".fg-val-body");
			this.$footer = this.$overlay.find(".fg-val-footer");
			this.$overlay.on("click", ".fg-val-close", () => this.close());
			this._on_key = (e) => e.key === "Escape" && this.close();
			$(document).on("keydown", this._on_key);
		}

		close() {
			if (this.busy) return;
			$(document).off("keydown", this._on_key);
			this.$overlay.remove();
			if (this.opts.on_close) this.opts.on_close();
		}

		set_groups(groups) {
			this.opts.groups = groups;
			this.render();
		}

		registerable() {
			return (this.opts.groups || []).filter((g) => g.can_register);
		}

		render() {
			const groups = this.opts.groups || [];
			const can = !!this.opts.can_register;
			const currency = this.opts.currency || "";
			const cards = groups.map((g) => this.render_group(g, can, currency)).join("");
			const adjust = groups.filter((g) => g.requires_adjustment && !g.can_register).length;
			const notice = can
				? `<div class="fg-val-note">${icon("info", "fg-icon-sm")} ${__(
						"Registra el costo unitario REAL de compra en {0} por unidad de inventario. Nunca uses el precio de venta. Las sugerencias no se aplican solas: revisa fuente, fecha, moneda y unidad antes de usarlas.",
						[esc(currency)]
				  )}</div>`
				: `<div class="fg-val-note fg-val-note--warn">${icon("lock", "fg-icon-sm")} ${__(
						"Solo Jefe de Bodega o System Manager pueden registrar el costo. Pídele que lo registre (también desde «Completar pedidos en alistamiento» o el reporte «Artículos sin valoración»); el alistamiento de este pedido se conserva."
				  )}</div>`;
			this.$body.html(`
				${notice}
				${adjust ? `<div class="fg-val-note fg-val-note--danger">${icon("triangle-alert", "fg-icon-sm")} ${__(
					"{0} producto(s) REQUIEREN AJUSTE DE INVENTARIO: su último movimiento tiene valoración cero. Siguen bloqueados; no se modifica ningún movimiento histórico.",
					[adjust]
				)}</div>` : ""}
				<div class="fg-val-list">${cards || `<div class="fg-val-empty">${__("No hay productos pendientes de valoración.")}</div>`}</div>
			`);
			this.render_footer();
			this.bind();
		}

		render_group(g, can, currency) {
			const v = this.values[g.item_code] || {};
			const warehouses = g.warehouses
				.map(
					(w) => `<li><b>${esc(w.warehouse)}</b>: ${qty(w.qty)} ${esc(g.stock_uom || "")} · ${
						w.status === "ajuste"
							? `<span class="fg-val-badge fg-val-badge--danger">${__("REQUIERE AJUSTE DE INVENTARIO")}</span>`
							: `<span class="fg-val-badge fg-val-badge--warn">${__("Sin costo válido")}</span>`
					}</li>`
				)
				.join("");
			const orders = (g.orders || []).length
				? `<div class="fg-val-orders">${__("Pedidos")}: ${(g.orders || []).map(esc).join(", ")}</div>`
				: "";
			const sugg = (g.suggestions || []).length
				? `<div class="fg-val-sugg"><div class="fg-val-sugg-title">${__("Sugerencias (no se aplican automáticamente)")}</div>
					<table class="fg-val-sugg-table"><thead><tr><th>${__("Fuente")}</th><th>${__("Costo")}</th><th>${__("Moneda")}</th><th>${__(
						"Unidad"
				  )}</th><th>${__("Fecha")}</th><th>${__("Referencia")}</th>${can && g.can_register ? "<th></th>" : ""}</tr></thead><tbody>${g.suggestions
						.map((s, i) => {
							const mismatch = (s.currency && s.currency !== currency) || (s.uom && g.stock_uom && s.uom !== g.stock_uom);
							return `<tr class="${mismatch ? "is-mismatch" : ""}"><td>${esc(s.source)}</td><td class="fg-val-num">${money(s.rate)}</td><td>${esc(
								s.currency || "—"
							)}</td><td>${esc(s.uom || "—")}</td><td>${date_co(s.date)}</td><td>${esc(s.reference || s.warehouse || "—")}</td>${
								can && g.can_register
									? `<td><button type="button" class="fg-val-use" data-item="${esc(g.item_code)}" data-idx="${i}">${__("Usar")}</button></td>`
									: ""
							}</tr>${
								mismatch
									? `<tr class="fg-val-mismatch-row"><td colspan="7">${icon("info", "fg-icon-sm")} ${__(
											"Otra moneda o unidad: verifica la conversión a {0} por {1} antes de usarlo.",
											[esc(currency), esc(g.stock_uom || "")]
									  )}</td></tr>`
									: ""
							}`;
						})
						.join("")}</tbody></table></div>`
				: `<div class="fg-val-sugg fg-val-sugg--none">${__("Sin sugerencias: no hay compras registradas, valoración en otros almacenes ni precios de compra para este producto.")}</div>`;
			const form =
				can && g.can_register
					? `<div class="fg-val-form" data-item="${esc(g.item_code)}">
						<label>${__("Costo unitario real ({0} por {1})", [esc(currency), esc(g.stock_uom || "")])}
							<input type="number" min="0" step="any" inputmode="decimal" class="fg-val-input" data-field="rate" value="${esc(v.rate || "")}" placeholder="0"></label>
						<label>${__("Motivo")}
							<input type="text" maxlength="140" class="fg-val-input" data-field="reason" value="${esc(v.reason || "")}" placeholder="${__("Ej.: factura del proveedor, cotización vigente")}"></label>
						<label>${__("Referencia de compra")}
							<input type="text" maxlength="140" class="fg-val-input" data-field="reference" value="${esc(v.reference || "")}" placeholder="${__("Factura / orden de compra")}"></label>
						${
							this.overwrite.has(g.item_code) || v.show_overwrite
								? `<label class="fg-val-overwrite"><input type="checkbox" class="fg-val-overwrite-check" ${this.overwrite.has(g.item_code) ? "checked" : ""}> ${__(
										"Autorizo expresamente reemplazar el costo registrado por otro usuario"
								  )}</label>`
								: ""
						}
						${g.current_item_rate > 0 ? `<div class="fg-val-current">${__("Tasa actual del artículo")}: ${money(g.current_item_rate, currency)}</div>` : ""}
					</div>`
					: "";
			return `
				<div class="fg-val-card ${g.requires_adjustment && !g.can_register ? "is-adjust" : ""}" data-item="${esc(g.item_code)}">
					<div class="fg-val-card-head">
						<div><span class="fg-val-code">${esc(g.item_code)}</span> <span class="fg-val-name">${esc(g.item_name)}</span></div>
						<div class="fg-val-qty">${qty(g.qty)} ${esc(g.stock_uom || "")}</div>
					</div>
					<ul class="fg-val-wh">${warehouses}</ul>
					${orders}
					${sugg}
					${form}
				</div>`;
		}

		render_footer() {
			const can = !!this.opts.can_register;
			const has_registerable = this.registerable().length > 0;
			const blocked = (this.opts.groups || []).some((g) => g.requires_adjustment && !g.can_register);
			const save_label = blocked ? __("GUARDAR COSTOS") : this.opts.save_label || __("GUARDAR COSTOS");
			this.$footer.html(`
				<button type="button" class="fg-val-btn fg-val-btn--ghost fg-val-cancel">${__("Cerrar")}</button>
				${this.opts.alt_label ? `<button type="button" class="fg-val-btn fg-val-btn--ghost fg-val-alt">${esc(this.opts.alt_label)}</button>` : ""}
				${
					can && has_registerable
						? `<button type="button" class="fg-val-btn fg-val-btn--primary fg-val-save" ${this.busy ? "disabled" : ""}>${
								this.busy ? __("Guardando...") : esc(save_label)
						  }</button>`
						: ""
				}
			`);
		}

		bind() {
			this.$overlay.find(".fg-val-cancel").off("click").on("click", () => this.close());
			this.$overlay.find(".fg-val-alt").off("click").on("click", () => this.run_alt());
			this.$overlay.find(".fg-val-save").off("click").on("click", () => this.save());
			this.$body.find(".fg-val-input").on("input", (e) => {
				const $i = $(e.currentTarget);
				const item = $i.closest(".fg-val-form").data("item");
				const v = (this.values[item] = this.values[item] || {});
				v[$i.data("field")] = $i.val();
				if ($i.data("field") === "rate") v.suggestion_source = null;
			});
			this.$body.find(".fg-val-overwrite-check").on("change", (e) => {
				const item = $(e.currentTarget).closest(".fg-val-form").data("item");
				e.currentTarget.checked ? this.overwrite.add(item) : this.overwrite.delete(item);
			});
			this.$body.find(".fg-val-use").on("click", (e) => {
				const $b = $(e.currentTarget);
				const item = String($b.data("item"));
				const g = this.opts.groups.find((x) => x.item_code === item);
				const s = g && g.suggestions[Number($b.data("idx"))];
				if (!s) return;
				const v = (this.values[item] = this.values[item] || {});
				v.rate = s.rate;
				v.suggestion_source = `${s.source} · ${s.currency || ""} · ${s.uom || ""} · ${s.date || ""}`.slice(0, 140);
				if (!v.reference && s.reference && s.kind === "ultima_compra") v.reference = s.reference;
				this.render();
			});
		}

		entries() {
			const out = [];
			const errors = [];
			for (const g of this.registerable()) {
				const v = this.values[g.item_code] || {};
				const rate = Number(v.rate);
				const reason = (v.reason || "").trim();
				if (!(rate > 0)) errors.push(__("{0}: ingresa un costo unitario mayor que cero.", [g.item_code]));
				if (reason.length < 5) errors.push(__("{0}: escribe el motivo (mínimo 5 caracteres).", [g.item_code]));
				out.push({
					item_code: g.item_code,
					rate: rate,
					reason: reason,
					reference: (v.reference || "").trim(),
					suggestion_source: v.suggestion_source || null,
					warehouses: g.warehouses.filter((w) => w.status !== "ajuste").map((w) => w.warehouse),
					seen_rate: g.current_item_rate || 0,
					overwrite_confirmed: this.overwrite.has(g.item_code) ? 1 : 0,
				});
			}
			return { out, errors };
		}

		save() {
			if (this.busy) return;
			const { out, errors } = this.entries();
			if (errors.length) {
				frappe.msgprint({ title: __("Revisa los costos"), indicator: "orange", message: errors.map(esc).join("<br>") });
				return;
			}
			this.busy = true;
			this.render_footer();
			fabergray_erp.ValoracionBodega.call(
				"register_costs",
				Object.assign({ entries: JSON.stringify(out) }, this.opts.register_args || {}),
				"POST"
			)
				.then((result) => {
					frappe.show_alert({ message: __("Costos registrados: {0}", [result.count]), indicator: "green" });
					this.values = {};
					this.overwrite.clear();
					return this.opts.on_saved ? this.opts.on_saved(result, this) : null;
				})
				.catch((r) => {
					// Another user registered a cost meanwhile: offer the express authorization.
					if (r && r.exc_type === "ConcurrentCostRegistrationError") {
						const text = JSON.stringify(r._server_messages || "");
						for (const g of this.registerable()) {
							if (text.indexOf(g.item_code) >= 0) {
								(this.values[g.item_code] = this.values[g.item_code] || {}).show_overwrite = true;
							}
						}
					}
				})
				.finally(() => {
					this.busy = false;
					if (this.$overlay.closest("body").length) this.render();
				});
		}

		run_alt() {
			if (this.busy || !this.opts.on_alt) return;
			this.busy = true;
			this.render_footer();
			Promise.resolve(this.opts.on_alt(this))
				.catch(() => {})
				.finally(() => {
					this.busy = false;
					if (this.$overlay.closest("body").length) this.render_footer(), this.bind();
				});
		}
	};
})();

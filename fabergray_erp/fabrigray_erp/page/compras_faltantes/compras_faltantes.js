// Copyright (c) 2026, Fabrigray SAS and contributors
// For license information, please see license.txt

// /app/compras-faltantes -- kept working for existing links and bookmarks.
// The screen itself is the shared component public/js/compras_faltantes_panel.js
// (also embedded in Jefe de Bodega): this file only mounts it standalone.

frappe.provide("fabergray_erp");

(function () {
"use strict";

const ASSETS = ["/assets/fabergray_erp/js/compras_faltantes_panel.js", "/assets/fabergray_erp/css/compras_faltantes_panel.css"];

frappe.pages["compras-faltantes"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Compras de Faltantes"), single_column: true });
	frappe.require(ASSETS).then(() => {
		wrapper.compras_faltantes = new fabergray_erp.ComprasFaltantes({ parent: page.body, standalone: true });
	});
};

frappe.pages["compras-faltantes"].on_page_show = function (wrapper) {
	if (wrapper.compras_faltantes) wrapper.compras_faltantes.refresh();
};
})();

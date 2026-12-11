// Copyright (c) 2026, Fabrigray SAS and contributors
// For license information, please see license.txt

frappe.query_reports["Articulos sin Valoracion"] = {
	filters: [
		{
			fieldname: "only_blocking",
			label: __("Solo los que bloquean pedidos abiertos"),
			fieldtype: "Check",
			default: 0,
		},
	],
	formatter(value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);
		if (column.fieldname === "category" && data && data.priority === 1) {
			value = `<span style="color: var(--red-600); font-weight: 700">${value}</span>`;
		}
		if (column.fieldname === "problem" && data && String(data.problem || "").indexOf("AJUSTE") >= 0) {
			value = `<b>${value}</b>`;
		}
		return value;
	},
};

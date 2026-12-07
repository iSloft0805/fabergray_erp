# -*- coding: utf-8 -*-
"""Facturación -- footer buttons of the review dialogs (contract).

Frappe v16 treats dialog button labels as TEXT: set_primary_action() goes
through frappe.ui.button.dress() (escape_html inside .es-button__label),
set_secondary_action_label() does $label.text() and add_custom_action()
builds frappe.ui.button({label}). An `<svg>` inside a label therefore showed
up literally as code on CERRAR / CONFIRMAR FACTURACIÓN (and Aprobar /
Devolver a vendedora). Labels are plain text now; the icon is a DOM node
added by dress_dialog_button(). Frappe's escaping is never disabled."""

import os
import re

from frappe.tests import IntegrationTestCase

_PAGE = os.path.join(os.path.dirname(__file__), "..", "fabrigray_erp", "page", "facturacion")


def _read(name):
	with open(os.path.join(_PAGE, name), encoding="utf-8") as fh:
		return fh.read()


class TestFacturacionDialogButtons(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.js = _read("facturacion.js")
		cls.css = _read("facturacion.css")

	def test_no_dialog_button_label_carries_html(self):
		for pattern in (
			r"(primary|secondary)_action_label:\s*`[^`]*<",
			r"(primary|secondary)_action_label:\s*`[^`]*\$\{icon\(",
			r"set_primary_action\(\s*`[^`]*\$\{icon\(",
			r"add_custom_action\(\s*`[^`]*\$\{icon\(",
		):
			self.assertIsNone(re.search(pattern, self.js), pattern)

	def test_review_dialog_buttons_are_dressed_with_fabrigray_icons(self):
		self.assertIn('primary_action_label: __("CONFIRMAR FACTURACIÓN")', self.js)
		self.assertIn('secondary_action_label: __("CERRAR")', self.js)
		self.assertIn('dress_dialog_button(dialog.get_secondary_btn(), "x", "fg-fact-review-btn-close")', self.js)
		self.assertIn('dress_dialog_button(dialog.get_primary_btn(), "check", "fg-fact-review-btn-confirm")', self.js)
		self.assertIn('dress_dialog_button(dialog.$wrapper.find(".fg-fact-billing-return-btn"), "corner-up-left")', self.js)

	def test_helper_inserts_a_dom_node_and_never_writes_html_into_the_label(self):
		start = self.js.index("function dress_dialog_button(")
		body = self.js[start : self.js.index("\n}\n", start)]
		self.assertIn("$(icon(icon_name", body)
		self.assertIn(".es-button__label", body)
		self.assertNotIn(".html(", body)
		self.assertNotIn("escape", body)  # Frappe's escaping is left untouched

	def test_confirm_stays_gated_by_the_existing_validations(self):
		start = self.js.index("refresh_review_primary_action() {")
		body = self.js[start : self.js.index("\n\t}\n", start)]
		for check in (
			"d.checked_items === d.total_items",
			"prices_ok",
			"!!this._review_issuer",
			"!!this._review_payment_method",
			"!!this._review_due_date",
			"dialog.disable_primary_action()",
		):
			self.assertIn(check, body)
		# Opens disabled, after the buttons are dressed.
		self.assertIn('"check", "fg-fact-review-btn-confirm");\n\t\tdialog.disable_primary_action();', self.js)
		# The disabled skin never re-enables clicks.
		rule = self.css[self.css.index(".fg-fact-review-btn-confirm.disabled") :]
		rule = rule[: rule.index("}")]
		self.assertIn("pointer-events: none", rule)
		self.assertIn("cursor: not-allowed", rule)

	def test_footer_is_sticky_right_aligned_and_styled(self):
		self.assertIn(".fg-fact-review-dialog .modal-body {\n\tflex: 1 1 auto;", self.css)
		self.assertIn("overflow-y: auto;", self.css)
		self.assertIn("max-height: calc(100dvh - 48px);", self.css)
		footer = self.css[self.css.index(".fg-fact-review-dialog .modal-footer {\n\tdisplay: flex;") :]
		self.assertIn("justify-content: flex-end;", footer[: footer.index("}")])
		close = self.css[self.css.index(".fg-fact-review-dialog .modal-footer .fg-fact-review-btn-close {") :]
		close = close[: close.index("}")]
		self.assertIn("background: #fff;", close)
		self.assertIn("border: 1.5px solid", close)
		confirm = self.css[self.css.index(".fg-fact-review-dialog .modal-footer .fg-fact-review-btn-confirm {") :]
		self.assertIn("background: var(--fg-primary, #2b7be4);", confirm[: confirm.index("}")])

	def test_table_header_cells_keep_header_typography(self):
		rule = self.css[self.css.index(".fg-fact-review-table-head > span {") :]
		rule = rule[: rule.index("}")]
		for prop in ("font-size: inherit;", "font-weight: inherit;", "color: inherit;", "font-family: inherit;"):
			self.assertIn(prop, rule)

# -*- coding: utf-8 -*-
"""Recorridos -- footer buttons of its dialogs (contract).

Same Frappe v16 incompatibility fixed in Facturación: dialog button labels
are TEXT in current v16 (frappe.ui.button.dress / $label.text() /
frappe.ui.button({label})), so an `<svg>` inside a label showed as code.
Labels are plain text; dress_dialog_button() adds the FabriGray icon as a
DOM node. Frappe's escaping is never disabled. Operational logic untouched:
the same confirm_*/submit_* handlers stay wired to the same buttons."""

import os
import re

from frappe.tests import IntegrationTestCase

_PAGE = os.path.join(os.path.dirname(__file__), "..", "fabrigray_erp", "page", "recorridos")


def _read(name):
	with open(os.path.join(_PAGE, name), encoding="utf-8") as fh:
		return fh.read()


class TestRecorridosDialogButtons(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.js = _read("recorridos.js")
		cls.css = _read("recorridos.css")

	def test_no_dialog_button_label_carries_html(self):
		for pattern in (
			r"(primary|secondary)_action_label:\s*`[^`]*(<|\$\{icon\()",
			r"set_primary_action\(\s*`[^`]*\$\{icon\(",
			r"add_custom_action\(\s*`[^`]*\$\{icon\(",
		):
			self.assertIsNone(re.search(pattern, self.js), pattern)

	def test_six_buttons_plain_label_icon_and_same_handler(self):
		expected = [
			('primary_action_label: __("Crear recorrido")', "submit_create_route", '"send"'),
			('__("Cancelar recorrido")', "confirm_cancel_route_from_detail", '"trash-2"'),
			('set_primary_action(__("Planificar recorrido")', "confirm_plan_route_from_detail", '"calendar-check"'),
			('set_primary_action(__("INICIAR RECORRIDO")', "confirm_start_route_from_detail", '"play"'),
			('set_primary_action(__("CONTINUAR RECORRIDO")', "enter_active_route", '"navigation"'),
			('primary_action_label: __("Guardar ubicación")', "submit_configure_location", '"check"'),
		]
		for label, handler, icon_name in expected:
			start = self.js.index(label)
			window = self.js[start : start + 400]
			self.assertIn(handler, window, label)
			self.assertIn("dress_dialog_button(", window, label)
			self.assertIn(icon_name, window, label)

	def test_helper_inserts_a_dom_node_and_never_writes_html_into_the_label(self):
		start = self.js.index("function dress_dialog_button(")
		body = self.js[start : self.js.index("\n}\n", start)]
		self.assertIn("$(icon(icon_name", body)
		self.assertIn(".es-button__label", body)
		self.assertIn('children("svg.fg-dialog-btn-icon").remove()', body)  # idempotent on re-render
		self.assertNotIn(".html(", body)
		self.assertNotIn("escape", body)

	def test_footer_layout_rule_is_layout_only(self):
		rule = self.css[self.css.index(".fg-route-dialog .modal-footer .fg-dialog-btn {") :]
		rule = rule[: rule.index("}")]
		self.assertIn("display: inline-flex;", rule)
		self.assertIn("gap: 8px;", rule)
		for prop in ("background", "color:", "border"):
			self.assertNotIn(prop, rule)

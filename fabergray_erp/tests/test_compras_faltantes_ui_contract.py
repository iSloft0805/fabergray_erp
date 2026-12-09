# -*- coding: utf-8 -*-
"""Centro de Faltantes y Compras -- Fase 1: UI contract (source checks).

Guards the fixes found in the visual review of page/compras_faltantes:
the script is isolated in an IIFE (never overwrites the global flt/cint),
frappe.call is wrapped in a native Promise (a jQuery Deferred has no
.finally), saves of the same row are queued, the originals become what was
SENT, the server-side money parser is the only one used, and every server
string goes through esc()."""

import os
import re
import shutil
import subprocess
import unittest

PAGE = os.path.join(
	os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
	"fabrigray_erp",
	"page",
	"compras_faltantes",
)


def _read(name):
	with open(os.path.join(PAGE, name), encoding="utf-8") as f:
		return f.read()


class TestComprasFaltantesUIContract(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.js = _read("compras_faltantes.js")
		cls.css = _read("compras_faltantes.css")

	def test_script_is_isolated_in_iife(self):
		code = re.sub(r"^\s*//.*$", "", self.js, flags=re.M).strip()
		head, sep, body = code.partition("(function () {")
		self.assertTrue(sep, "the page script must open an IIFE")
		self.assertEqual(head.strip(), 'frappe.provide("fabergray_erp");', "only the namespace may live outside the IIFE")
		self.assertTrue(code.endswith("})();"), "the page script must close its IIFE")

	def test_frappe_call_wrapped_in_native_promise(self):
		self.assertRegex(self.js, r"Promise\.resolve\(\s*frappe\.call\(")
		# A raw `frappe.call(...).then(...).finally` would crash (jQuery Deferred).
		self.assertNotRegex(self.js, r"frappe\.call\([^;]*\)\s*\.then\([^;]*\.finally")

	def test_row_saves_are_queued(self):
		self.assertIn("this._save_queue", self.js)
		self.assertIn("_save_now($tr)", self.js)

	def test_originals_are_what_was_sent(self):
		self.assertIn("dataset.original = prov)", self.js)
		self.assertIn("dataset.original = val_raw)", self.js)
		self.assertNotIn("dataset.original = $prov.val()", self.js)

	def test_only_two_editable_inputs_per_row(self):
		cols = set(re.findall(r'data-col="([a-z_]+)"', self.js))
		self.assertEqual(cols, {"prov", "valor"})

	def test_generate_button_and_double_click_guard(self):
		self.assertIn("GENERAR HOJA DE COMPRAS", self.js)
		self.assertIn("client_request_id", self.js)

	def test_no_innerhtml_from_server_without_escape(self):
		self.assertIn("function esc(", self.js)
		self.assertNotIn(".innerHTML =", self.js)

	def test_mobile_layout_rules_present(self):
		self.assertIn("@media (max-width: 760px)", self.css)
		self.assertIn(".cf2-preview-wrap", self.css)

	@unittest.skipUnless(shutil.which("node"), "node not available")
	def test_script_parses(self):
		out = subprocess.run(
			["node", "--check", os.path.join(PAGE, "compras_faltantes.js")],
			capture_output=True,
			text=True,
		)
		self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
	unittest.main()

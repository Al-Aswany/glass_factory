"""Versioned immutable cutting plan revision document."""

from __future__ import annotations

import frappe
from frappe.model.document import Document


class GlassCuttingPlan(Document):
	def validate(self):
		# Protect immutable payload and audit fields against generic client edits.
		if not self.is_new() and not self.flags.get("gf_opt2_server_write"):
			frappe.throw(
				"Glass Cutting Plan records are server-managed. Use the Optimization actions on Cutting Job.",
				frappe.PermissionError,
			)

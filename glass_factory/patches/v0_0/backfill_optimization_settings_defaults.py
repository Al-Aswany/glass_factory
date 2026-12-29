"""Backfill NULL/blank optimization fields on Glass Factory Settings with disabled-safe defaults.

Idempotent post-model-sync patch. Never overwrites existing configured values
(including explicit ``0``) and never enables built-in optimization or COP.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

OPTIMIZATION_SAFE_DEFAULTS: dict[str, Any] = {
	"enable_builtin_optimization": 0,
	"default_optimization_provider": "Manual",
	"allow_provider_override": 0,
	"guillotine_cutting_stages": "3",
	"default_edge_trim_mm": 0,
	"allow_piece_rotation": 1,
	"optimization_time_limit_sec": 5,
	"prefer_existing_remnants": 1,
}


def backfill_optimization_defaults(
	get_single_raw: Callable[[str], Any],
	set_single_val: Callable[[str, Any], None],
) -> dict[str, Any]:
	"""Backfill only ``None`` or blank optimization fields on Glass Factory Settings."""
	updated: dict[str, Any] = {}
	for fieldname, default_val in OPTIMIZATION_SAFE_DEFAULTS.items():
		current = get_single_raw(fieldname)
		if current is None or (isinstance(current, str) and not current.strip()):
			set_single_val(fieldname, default_val)
			updated[fieldname] = default_val
	return updated


def execute():
	import frappe

	if not frappe.db.exists("DocType", "Glass Factory Settings"):
		return

	def _get_raw(fieldname: str) -> Any:
		return frappe.db.get_value(
			"Singles",
			{"doctype": "Glass Factory Settings", "field": fieldname},
			"value",
		)

	def _set_val(fieldname: str, value: Any) -> None:
		frappe.db.set_single_value(
			"Glass Factory Settings",
			fieldname,
			value,
			update_modified=False,
		)

	backfill_optimization_defaults(_get_raw, _set_val)

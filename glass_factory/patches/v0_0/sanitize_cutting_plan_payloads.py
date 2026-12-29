"""Idempotently sanitize legacy Glass Cutting Plan ``plan_payload_json`` rows.

Fixes OPT-2 plans persisted before M01 hardening where ``plan_payload_json``
(``permlevel=0``) still contained ``raw_solver_metadata.packingsolver_output``
cost/bound keys, ``cost_basis``, or ``cost_basis_notes``.

Safety rules:
- Touches ONLY ``plan_payload_json`` and (when the pre-existing digest was valid)
  ``plan_digest`` on ``Glass Cutting Plan``.
- Never modifies ``docstatus``, ``modified``, ``modified_by``, or ``permlevel=1``
  evidence fields (``normalized_input_json``, ``cost_valuation_json``, ``cost_basis_notes``).
- Never overwrites an already-mismatched ``plan_digest`` on a tampered record.
- Fully idempotent: clean rows produce zero DB writes.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from glass_factory.glass_factory.optimization.lifecycle import compute_plan_digest
from glass_factory.glass_factory.optimization.models import sanitize_plan_payload


def sanitize_cutting_plan_records(
	*,
	get_plans: Callable[[], Iterable[Mapping[str, Any]]],
	update_plan: Callable[[str, dict[str, Any]], None],
) -> dict[str, str]:
	"""Sanitize ``plan_payload_json`` across records returned by ``get_plans``.

	Returns ``{plan_name: outcome}`` where outcome is one of:
	``"sanitized"``, ``"already_clean"``, ``"skipped_empty"``, ``"skipped_invalid_json"``.
	"""
	outcomes: dict[str, str] = {}
	for record in get_plans():
		name = str(record.get("name") or "")
		raw_json = record.get("plan_payload_json")
		if not raw_json or not str(raw_json).strip():
			outcomes[name] = "skipped_empty"
			continue
		try:
			original = json.loads(raw_json)
		except (TypeError, ValueError):
			outcomes[name] = "skipped_invalid_json"
			continue
		if not isinstance(original, dict):
			outcomes[name] = "skipped_invalid_json"
			continue

		sanitized = sanitize_plan_payload(original)
		sanitized_json = json.dumps(sanitized, allow_nan=False)

		try:
			json.dumps(original, allow_nan=False)
			original_is_strict_json = True
		except ValueError:
			original_is_strict_json = False

		if sanitized == original and original_is_strict_json:
			outcomes[name] = "already_clean"
			continue

		existing_digest = str(record.get("plan_digest") or "").strip()
		digest_was_valid = bool(existing_digest) and compute_plan_digest(original) == existing_digest
		updates: dict[str, Any] = {"plan_payload_json": sanitized_json}
		if digest_was_valid:
			updates["plan_digest"] = compute_plan_digest(sanitized)

		update_plan(name, updates)
		outcomes[name] = "sanitized"
	return outcomes


def execute() -> None:
	import frappe

	if not frappe.db.exists("DocType", "Glass Cutting Plan"):
		return

	sanitize_cutting_plan_records(
		get_plans=lambda: frappe.get_all(
			"Glass Cutting Plan",
			fields=["name", "plan_payload_json", "plan_digest"],
			limit_page_length=0,
		),
		update_plan=lambda name, updates: frappe.db.set_value(
			"Glass Cutting Plan",
			name,
			updates,
			update_modified=False,
		),
	)

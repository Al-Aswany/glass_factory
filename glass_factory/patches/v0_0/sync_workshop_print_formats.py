"""Idempotently synchronize app-owned Cutting Job workshop Print Formats.

Fixes sites migrated before OPT-2.1/OPT-2.3 where ``tabPrint Format`` still points
to the strict ``render_cut_map_pack`` / ``render_piece_labels`` endpoints instead
of the safe ``*_print_format`` wrappers (because the JSON ``modified`` timestamp
was previously unchanged).

Safety rules:
- Touches ONLY ``Cutting Job Cut Map Pack`` and ``Cutting Job Piece Labels``.
- Preserves unrelated Print Formats and intentional customer customizations.
- Safe to execute repeatedly (fully idempotent).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

APP_PRINT_FORMAT_DIR = Path(__file__).resolve().parents[2] / "glass_factory" / "print_format"

WORKSHOP_PRINT_FORMAT_SPECS: tuple[dict[str, Any], ...] = (
	{
		"name": "Cutting Job Cut Map Pack",
		"json_path": APP_PRINT_FORMAT_DIR / "cutting_job_cut_map_pack" / "cutting_job_cut_map_pack.json",
		"legacy_html_variants": (
			"{% set res = frappe.call('glass_factory.glass_factory.optimization.api.render_cut_map_pack', cutting_job_name=doc.name, plan_name=(doc.applied_cutting_plan or ''), preview_draft=0) %}{{ res.html }}",
		),
	},
	{
		"name": "Cutting Job Piece Labels",
		"json_path": APP_PRINT_FORMAT_DIR / "cutting_job_piece_labels" / "cutting_job_piece_labels.json",
		"legacy_html_variants": (
			"{% set res = frappe.call('glass_factory.glass_factory.optimization.api.render_piece_labels', cutting_job_name=doc.name, plan_name=(doc.applied_cutting_plan or ''), preview_draft=0) %}{{ res.html }}",
		),
	},
)


def _norm_html(value: Any) -> str:
	return " ".join(str(value or "").split())


def load_canonical_print_format_definition(json_path: Path) -> dict[str, Any]:
	return json.loads(json_path.read_text(encoding="utf-8"))


def sync_workshop_print_formats(
	*,
	get_record: Callable[[str], dict[str, Any] | None],
	upsert_record: Callable[[str, dict[str, Any], bool], None],
	log_warning: Callable[[str], None] | None = None,
	specs: tuple[dict[str, Any], ...] = WORKSHOP_PRINT_FORMAT_SPECS,
) -> dict[str, str]:
	"""Synchronize stale app-owned workshop Print Formats without overwriting customizations.

	Returns ``{print_format_name: outcome}`` where outcome is one of:
	``"created"``, ``"updated"``, ``"already_current"``, ``"skipped_customized"``.
	"""
	outcomes: dict[str, str] = {}
	for spec in specs:
		name = str(spec["name"])
		canonical = load_canonical_print_format_definition(Path(spec["json_path"]))
		target_html = str(canonical.get("html") or "")
		target_norm = _norm_html(target_html)
		legacy_norms = {_norm_html(v) for v in spec.get("legacy_html_variants") or ()}

		existing = get_record(name)
		if existing is None:
			upsert_record(name, dict(canonical), True)
			outcomes[name] = "created"
			continue

		existing_html_norm = _norm_html(existing.get("html"))
		is_standard = str(existing.get("standard") or "") == "Yes"
		is_disabled = bool(int(existing.get("disabled") or 0))
		is_custom_format = bool(int(existing.get("custom_format") or 0))

		if existing_html_norm == target_norm and is_standard and not is_disabled and is_custom_format:
			outcomes[name] = "already_current"
			continue

		if not existing_html_norm or existing_html_norm in legacy_norms or existing_html_norm == target_norm:
			updated = {
				"doc_type": canonical.get("doc_type", "Cutting Job"),
				"module": canonical.get("module", "Glass Factory"),
				"standard": "Yes",
				"custom_format": 1,
				"print_format_type": canonical.get("print_format_type", "Jinja"),
				"disabled": 0,
				"html": target_html,
			}
			upsert_record(name, updated, False)
			outcomes[name] = "updated"
			continue

		# Preserve intentional customer customization rather than blindly overwriting it.
		msg = (
			f"Skipped Print Format '{name}' synchronization because its HTML differs from "
			"both known app-owned legacy templates and the target OPT-2.3 wrapper. "
			"Review and update manually if needed."
		)
		if log_warning:
			log_warning(msg)
		outcomes[name] = "skipped_customized"
	return outcomes


def execute() -> dict[str, str]:
	import frappe

	if not frappe.db.exists("DocType", "Print Format"):
		return {}

	def _get_record(name: str) -> dict[str, Any] | None:
		if not frappe.db.exists("Print Format", name):
			return None
		row = frappe.db.get_value(
			"Print Format",
			name,
			["name", "doc_type", "module", "standard", "custom_format", "print_format_type", "disabled", "html"],
			as_dict=True,
		)
		return dict(row) if row else None

	def _upsert_record(name: str, payload: dict[str, Any], is_new: bool) -> None:
		if is_new:
			doc = frappe.get_doc(payload)
			doc.insert(ignore_permissions=True)
		else:
			frappe.db.set_value("Print Format", name, payload, update_modified=True)

	def _log_warning(msg: str) -> None:
		frappe.log_error(message=msg, title="Glass Factory Print Format Sync Conflict")

	return sync_workshop_print_formats(
		get_record=_get_record,
		upsert_record=_upsert_record,
		log_warning=_log_warning,
	)

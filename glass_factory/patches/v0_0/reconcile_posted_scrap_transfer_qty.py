"""Idempotently reconcile ``posted_scrap_area_m2`` using ``Stock Entry Detail.transfer_qty``.

Fixes submitted OPT-2 Cutting Jobs where unrounded ``sed.qty`` (e.g., ``0.144401``)
was summed instead of stock-precision ``sed.transfer_qty`` (e.g., ``0.144``), masking
the stock-rounding variance against the actual Stock Ledger Entry.

Safety rules:
- Updates ONLY ``posted_scrap_area_m2`` and ``area_reconciliation_diff_m2`` on
  submitted Cutting Jobs whose stored values drift from ``transfer_qty``.
- Preserves the existing sign convention: ``diff = calculated_waste - posted_scrap``.
- Uses ``update_modified=False`` so submitted audit timestamps remain intact.
- Fully idempotent: already-reconciled jobs produce zero DB writes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any


def _to_flt6(value: Any) -> float:
	if value in (None, "") or isinstance(value, bool):
		return 0.0
	return round(float(value), 6)


def reconcile_posted_scrap_records(
	*,
	get_jobs: Callable[[], Iterable[Mapping[str, Any]]],
	get_se_details: Callable[[str], list[dict[str, Any]] | None],
	update_job: Callable[[str, dict[str, Any]], None],
) -> dict[str, str]:
	"""Reconcile submitted Cutting Jobs against submitted Repack #1 ``transfer_qty``.

	Returns ``{cutting_job_name: outcome}`` where outcome is one of:
	``"updated"``, ``"already_reconciled"``, ``"skipped_no_se"``.
	"""
	outcomes: dict[str, str] = {}
	for job in get_jobs():
		name = str(job.get("name") or "")
		se_details = get_se_details(name)
		if se_details is None:
			outcomes[name] = "skipped_no_se"
			continue

		actual_posted = _to_flt6(
			sum(
				(_to_flt6(row.get("transfer_qty")) or _to_flt6(row.get("qty")))
				for row in se_details
				if row.get("gf_source_item_role") == "Scrap" and row.get("t_warehouse")
			)
		)
		calc_waste = _to_flt6(job.get("calculated_waste_area_m2"))
		expected_diff = _to_flt6(calc_waste - actual_posted)

		current_posted = _to_flt6(job.get("posted_scrap_area_m2"))
		current_diff = _to_flt6(job.get("area_reconciliation_diff_m2"))

		if abs(actual_posted - current_posted) <= 1e-6 and abs(expected_diff - current_diff) <= 1e-6:
			outcomes[name] = "already_reconciled"
			continue

		update_job(
			name,
			{
				"posted_scrap_area_m2": actual_posted,
				"area_reconciliation_diff_m2": expected_diff,
			},
		)
		outcomes[name] = "updated"
	return outcomes


def execute() -> None:
	import frappe

	from glass_factory.glass_factory.cutting_area import (
		fetch_submitted_cutting_se_details_for_job,
	)

	if not frappe.db.exists("DocType", "Cutting Job"):
		return
	meta = frappe.get_meta("Cutting Job")
	if not (meta.has_field("posted_scrap_area_m2") and meta.has_field("area_reconciliation_diff_m2")):
		return

	reconcile_posted_scrap_records(
		get_jobs=lambda: frappe.get_all(
			"Cutting Job",
			filters={"docstatus": 1},
			fields=[
				"name",
				"calculated_waste_area_m2",
				"posted_scrap_area_m2",
				"area_reconciliation_diff_m2",
			],
			limit_page_length=0,
		),
		get_se_details=fetch_submitted_cutting_se_details_for_job,
		update_job=lambda name, updates: frappe.db.set_value(
			"Cutting Job",
			name,
			updates,
			update_modified=False,
		),
	)

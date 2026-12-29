"""Backfill area reconciliation summary fields on historical submitted Cutting Jobs.

Idempotent post-model-sync patch. Targets only submitted Cutting Jobs where both
``total_raw_area_m2`` and ``total_produced_area_m2`` are still zero/NULL and writes
values with ``update_modified=False`` so submitted audit timestamps stay intact.
"""

from __future__ import annotations

from glass_factory.glass_factory.cutting_area import (
	AREA_RECONCILIATION_FIELDS,
	compute_historical_cutting_job_area_balance,
	fetch_submitted_cutting_se_details_for_job,
	needs_historical_area_reconciliation,
)


def execute():
	import frappe

	if not frappe.db.exists("DocType", "Cutting Job"):
		return
	meta = frappe.get_meta("Cutting Job")
	available_fields = [f for f in AREA_RECONCILIATION_FIELDS if meta.has_field(f)]
	if not available_fields:
		return

	names = frappe.db.sql(
		"""
		SELECT name
		FROM `tabCutting Job`
		WHERE docstatus = 1
			AND IFNULL(total_raw_area_m2, 0) = 0
			AND IFNULL(total_produced_area_m2, 0) = 0
		""",
		pluck=True,
	)
	area_cache: dict[str, float] = {}
	for name in names:
		doc = frappe.get_doc("Cutting Job", name)
		if not needs_historical_area_reconciliation(doc):
			continue
		se_details = fetch_submitted_cutting_se_details_for_job(doc.name)
		bal = compute_historical_cutting_job_area_balance(
			doc,
			se_details=se_details,
			area_cache=area_cache,
		)
		updates = {f: bal[f] for f in available_fields}
		frappe.db.set_value("Cutting Job", doc.name, updates, update_modified=False)

"""Idempotently classify historical Cutting Jobs as Legacy for OPT-2.5 compatibility.

Safety rules:
- Submitted (docstatus=1) and Cancelled (docstatus=2) jobs that predate OPT-2.5
  (no execution_confirmed_by, execution_confirmed_on, or execution_fingerprint)
  are classified as ``execution_status = "Legacy"`` using ``update_modified=False``.
- Draft (docstatus=0) jobs with blank/NULL execution_status are normalized to ``"Not Started"``.
- NEVER fabricates operator identity, confirmation timestamp, or zero breakage.
- NEVER modifies Stock Entries, SLEs, GL Entries, or Batch balances.
- Fully idempotent: already-classified records produce zero DB writes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any


def backfill_cutting_execution_records(
	*,
	get_jobs: Callable[[], Iterable[Mapping[str, Any]]],
	update_job: Callable[[str, dict[str, Any]], None],
	get_pieces: Callable[[str], Iterable[Mapping[str, Any]]] | None = None,
	update_piece: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, str]:
	"""Classify historical Cutting Job records cleanly and idempotently.

	Returns ``{cutting_job_name: outcome}`` where outcome is one of:
	``"marked_legacy"``, ``"normalized_draft"``, ``"already_classified"``.
	"""
	outcomes: dict[str, str] = {}
	for job in get_jobs():
		name = str(job.get("name") or "")
		docstatus = int(job.get("docstatus") or 0)
		exec_status = str(job.get("execution_status") or "").strip()
		has_confirm_evidence = bool(
			job.get("execution_confirmed_by")
			or job.get("execution_confirmed_on")
			or job.get("execution_fingerprint")
		)

		if docstatus in (1, 2):
			if exec_status == "Legacy" or (exec_status == "Confirmed" and has_confirm_evidence):
				outcomes[name] = "already_classified"
				continue
			if not has_confirm_evidence and exec_status in ("", "Not Started"):
				update_job(name, {"execution_status": "Legacy"})
				if get_pieces and update_piece:
					for p in get_pieces(name):
						p_name = str(p.get("name") or "")
						p_planned = p.get("qty_planned")
						if p_name and (p_planned is None or float(p_planned or 0) == 0.0):
							src_qty = p.get("qty_assigned")
							if src_qty is None or src_qty == "":
								src_qty = p.get("qty_required")
							if src_qty not in (None, "") and float(src_qty) > 0:
								update_piece(p_name, {"qty_planned": float(src_qty)})
				outcomes[name] = "marked_legacy"
				continue
			outcomes[name] = "already_classified"
			continue

		# Draft job (docstatus=0)
		if not exec_status:
			update_job(name, {"execution_status": "Not Started"})
			outcomes[name] = "normalized_draft"
		else:
			outcomes[name] = "already_classified"
	return outcomes


def execute() -> None:
	import frappe

	if not frappe.db.exists("DocType", "Cutting Job"):
		return
	meta = frappe.get_meta("Cutting Job")
	if not meta.has_field("execution_status"):
		return

	piece_meta = frappe.get_meta("Cutting Job Piece")
	has_qty_planned = piece_meta.has_field("qty_planned")

	backfill_cutting_execution_records(
		get_jobs=lambda: frappe.get_all(
			"Cutting Job",
			fields=[
				"name",
				"docstatus",
				"execution_status",
				"execution_confirmed_by",
				"execution_confirmed_on",
				"execution_fingerprint",
			],
			limit_page_length=0,
		),
		update_job=lambda name, updates: frappe.db.set_value(
			"Cutting Job",
			name,
			updates,
			update_modified=False,
		),
		get_pieces=(
			(lambda cj_name: frappe.get_all(
				"Cutting Job Piece",
				filters={"parent": cj_name, "parenttype": "Cutting Job"},
				fields=["name", "qty_required", "qty_assigned", "qty_planned"],
				limit_page_length=0,
			))
			if has_qty_planned
			else None
		),
		update_piece=(
			(lambda p_name, updates: frappe.db.set_value(
				"Cutting Job Piece",
				p_name,
				updates,
				update_modified=False,
			))
			if has_qty_planned
			else None
		),
	)

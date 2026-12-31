"""Permission-checked server API endpoints for Glass Factory OPT-2 Cutting Job optimization.

All mutating endpoints enforce:
- Authorized role (System Manager, Glass Manager, Glass Production Planner) + Cutting Job write perm
- Company consistency and saved unposted draft status
- Server-side input/stock/digest/fingerprint revalidation
- Deterministic lock ordering and atomic savepoint execution for Apply
- Strict cost redaction for non-COST_VIEW_ROLES users
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe.utils import cint, now_datetime

from glass_factory.glass_factory.authorization import (
	can_manage_optimization,
	can_view_costs,
	require_doc_permission,
	require_optimization_planner_access,
)
from glass_factory.glass_factory.optimization.lifecycle import (
	_aggregate_plan_allocations,
	_build_projected_rows,
	apply_plan_to_job_object,
	build_apply_audit_comment,
	check_expected_modified,
	check_print_eligibility,
	clear_plan_from_job_object,
	compare_plans,
	compute_applied_rows_digest,
	compute_job_demand_fingerprint,
	compute_plan_digest,
	deserialize_plan_groups,
	lock_cutting_job_and_competing_plans,
	preview_apply_plan,
	preview_clear_plan,
	raise_for_opt_error,
	validate_reconciliation_confirmation,
)
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	PlanStatus,
	RunStatus,
)
from glass_factory.glass_factory.optimization.runner import start_optimization_run
from glass_factory.glass_factory.optimization.stock_selector import (
	FrappeStockBackend,
	get_stock_snapshot_datetime,
	require_saved_draft_job,
	suggest_available_sources,
	validate_selected_sources,
)
from glass_factory.glass_factory.optimization.validator import validate_multi_group_results


def _parse_json_arg(val: Any, default: Any):
	if val is None or val == "":
		return default
	if isinstance(val, str):
		return json.loads(val)
	return val


def _safe_plan_summary(plan_doc_or_dict: Any, *, include_costs: bool = False) -> dict[str, Any]:
	fields = [
		"name",
		"cutting_job",
		"company",
		"revision_number",
		"plan_status",
		"optimization_run",
		"provider",
		"provider_version",
		"cut_type",
		"optimality_status",
		"is_valid",
		"is_complete",
		"shop_floor_ready",
		"sheets_consumed",
		"total_required_pieces",
		"total_placed_pieces",
		"total_source_area_m2",
		"total_piece_area_m2",
		"total_reusable_remnant_area_m2",
		"total_scrap_area_m2",
		"total_kerf_loss_area_m2",
		"total_trim_loss_area_m2",
		"yield_percent",
		"utilization_percent",
		"waste_percent",
		"duration_sec",
		"input_fingerprint",
		"plan_digest",
		"approved_by",
		"approved_at",
		"applied_by",
		"applied_at",
		"superseded_by",
		"superseded_at",
		"cleared_by",
		"cleared_at",
		"status_note",
	]
	data = {f: plan_doc_or_dict.get(f) for f in fields}
	if include_costs:
		data["cost_basis"] = plan_doc_or_dict.get("cost_basis")
		data["cost_basis_notes"] = plan_doc_or_dict.get("cost_basis_notes") or ""
	return data


@frappe.whitelist()
def suggest_sources(
	cutting_job_name: str,
	include_remnants: int = 1,
) -> dict[str, Any]:
	"""Return eligible physical sheets and remnants for planner confirmation (read-only)."""
	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_optimization_planner_access(job, ptype="write")
	backend = FrappeStockBackend()
	p_date, p_time, _p_dt = get_stock_snapshot_datetime()
	edge_trim_mm = 0.0
	allow_rotation = True
	try:
		from glass_factory.glass_factory.optimization.config import load_optimization_settings

		opt_cfg = load_optimization_settings(company=job.company)
		edge_trim_mm = float(opt_cfg.default_edge_trim_mm)
		allow_rotation = bool(opt_cfg.allow_piece_rotation)
	except Exception:
		pass
	allow_costs = bool(can_view_costs())
	try:
		res = suggest_available_sources(
			job,
			backend=backend,
			include_remnants=bool(cint(include_remnants)),
			posting_date=p_date,
			posting_time=p_time,
			include_costs=allow_costs,
			edge_trim_mm=edge_trim_mm,
			allow_rotation=allow_rotation,
		)
	except Exception as exc:
		raise_for_opt_error(exc)
		raise
	out = res.to_public_dict(include_costs=allow_costs)
	out["can_view_costs"] = allow_costs
	# Annotate read-only own-job active plan allocations so planners see held vs other-job commitments.
	own_allocs: dict[tuple[str, str, str], float] = {}
	try:
		own_plans = frappe.get_all(
			"Glass Cutting Plan",
			filters={"cutting_job": job.name, "plan_status": ["in", ["Approved", "Applied"]]},
			pluck="name",
		)
		if own_plans:
			from glass_factory.glass_factory.optimization.lifecycle import (
				compute_outstanding_allocation_qty,
				get_submitted_cutting_consumption_by_job_source,
			)

			consumed_map = get_submitted_cutting_consumption_by_job_source([job.name])
			for ar in frappe.get_all(
				"Glass Cutting Plan Allocation",
				filters={"parent": ["in", own_plans], "parenttype": "Glass Cutting Plan", "is_active": 1},
				fields=["item_code", "warehouse", "batch_no", "qty_allocated"],
			):
				k = (str(ar.get("item_code") or ""), str(ar.get("warehouse") or ""), str(ar.get("batch_no") or ""))
				consumed = consumed_map.get((job.name, k[0], k[1], k[2]), 0.0)
				own_qty = compute_outstanding_allocation_qty(float(ar.get("qty_allocated") or 0.0), consumed)
				if own_qty > 0:
					own_allocs[k] = round(own_allocs.get(k, 0.0) + own_qty, 6)
	except Exception:
		own_allocs = {}
	for cand in out.get("candidates") or []:
		if isinstance(cand, dict):
			k = (str(cand.get("item_code") or ""), str(cand.get("warehouse") or ""), str(cand.get("batch_no") or ""))
			cand["own_committed_qty"] = own_allocs.get(k, 0.0)
	if not allow_costs:
		out.pop("cost_basis_by_material", None)
		for cand in out.get("candidates") or []:
			if isinstance(cand, dict):
				cand.pop("valuation", None)
	if not res.candidates and not res.errors:
		out["status"] = "no_eligible_sources"
	elif res.errors:
		out["status"] = "error"
	else:
		out["status"] = "ok"
	return out


@frappe.whitelist()
def run_cutting_optimization(
	cutting_job_name: str,
	selected_sources: str | list[dict[str, Any]],
	provider_override: str | None = None,
	constraints_override: str | dict[str, Any] | None = None,
	expected_modified: str | None = None,
) -> dict[str, Any]:
	"""Validate selected sources and enqueue an async optimization run."""
	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_optimization_planner_access(job, ptype="write")
	try:
		require_saved_draft_job(job)
		check_expected_modified(job.modified, expected_modified)
		sources = _parse_json_arg(selected_sources, [])
		c_over = _parse_json_arg(constraints_override, {})
		backend = FrappeStockBackend()
		return start_optimization_run(
			job,
			sources,
			backend=backend,
			provider_override=provider_override or None,
			constraints_override=c_over,
			_sync_internal=False,
		)
	except Exception as exc:
		raise_for_opt_error(exc)
		raise


@frappe.whitelist()
def get_optimization_status(cutting_job_name: str) -> dict[str, Any]:
	"""Polling fallback returning current run state, plan revisions, and action permissions."""
	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_doc_permission(job, "read")
	include_costs = can_view_costs()

	run_info = None
	if job.get("current_optimization_run") and frappe.db.exists(
		"Glass Cutting Optimization Run", job.current_optimization_run
	):
		run_info = frappe.db.get_value(
			"Glass Cutting Optimization Run",
			job.current_optimization_run,
			[
				"name",
				"request_id",
				"provider",
				"cut_type",
				"run_status",
				"progress_percent",
				"progress_stage",
				"duration_sec",
				"time_budget_sec",
				"error_message",
				"resulting_plan",
				"is_superseded",
				"cancel_requested",
			],
			as_dict=True,
		)

	plan_rows = frappe.get_all(
		"Glass Cutting Plan",
		filters={"cutting_job": job.name},
		fields=[
			"name",
			"revision_number",
			"plan_status",
			"provider",
			"cut_type",
			"optimality_status",
			"is_valid",
			"is_complete",
			"shop_floor_ready",
			"sheets_consumed",
			"total_required_pieces",
			"total_placed_pieces",
			"total_source_area_m2",
			"total_piece_area_m2",
			"total_reusable_remnant_area_m2",
			"total_scrap_area_m2",
			"yield_percent",
			"utilization_percent",
			"waste_percent",
			"duration_sec",
			"cost_basis",
			"approved_by",
			"applied_by",
			"status_note",
		],
		order_by="revision_number desc",
	)
	for pr in plan_rows:
		if not isinstance(pr, dict):
			continue
		src_area = float(pr.get("total_source_area_m2") or 0.0)
		rem_area = float(pr.get("total_reusable_remnant_area_m2") or 0.0)
		pr["remnant_recovery_percent"] = round((rem_area / src_area) * 100.0, 2) if src_area > 0 else 0.0
		if not include_costs:
			pr.pop("cost_basis", None)
	settings_info = {
		"enable_builtin_optimization": 0,
		"default_optimization_provider": "Manual",
		"allow_provider_override": 0,
		"enable_cop": 0,
	}
	if frappe.db.exists("DocType", "Glass Factory Settings"):
		for field, default in (
			("enable_builtin_optimization", 0),
			("default_optimization_provider", "Manual"),
			("allow_provider_override", 0),
			("enable_cop", 0),
		):
			val = frappe.db.get_single_value("Glass Factory Settings", field, cache=False)
			settings_info[field] = default if val in (None, "") else val

	return {
		"cutting_job": job.name,
		"docstatus": cint(job.docstatus),
		"modified": str(job.modified),
		"can_manage": can_manage_optimization(),
		"can_view_costs": include_costs,
		"enable_builtin_optimization": cint(settings_info["enable_builtin_optimization"]),
		"default_optimization_provider": str(settings_info["default_optimization_provider"]),
		"allow_provider_override": cint(settings_info["allow_provider_override"]),
		"enable_cop": cint(settings_info["enable_cop"]),
		"current_run": run_info,
		"active_plan": job.get("active_cutting_plan"),
		"applied_plan": job.get("applied_cutting_plan"),
		"applied_revision": cint(job.get("applied_plan_revision")),
		"plan_status": job.get("cutting_plan_status") or "None",
		"plans": plan_rows,
	}


@frappe.whitelist()
def cancel_optimization_run(run_name: str) -> dict[str, Any]:
	"""Request cancellation of an active queued/running optimization run."""
	run_doc = frappe.get_doc("Glass Cutting Optimization Run", run_name)
	job = frappe.get_doc("Cutting Job", run_doc.cutting_job)
	require_optimization_planner_access(job, ptype="write")
	if run_doc.run_status not in (RunStatus.QUEUED.value, RunStatus.RUNNING.value):
		return {"ok": False, "message": f"Run {run_name} is already {run_doc.run_status}."}
	frappe.db.set_value(
		"Glass Cutting Optimization Run",
		run_name,
		{
			"cancel_requested": 1,
			"cancelled_by": frappe.session.user or "Administrator",
			"cancelled_at": now_datetime(),
			"run_status": RunStatus.CANCELLED.value if run_doc.run_status == RunStatus.QUEUED.value else run_doc.run_status,
			"progress_stage": "Cancellation requested",
		},
		update_modified=True,
	)
	return {"ok": True, "run": run_name, "message": "Cancellation requested."}


@frappe.whitelist()
def compare_cutting_plans(plan_a_name: str, plan_b_name: str) -> dict[str, Any]:
	"""Side-by-side comparison of two Glass Cutting Plan revisions."""
	plan_a = frappe.get_doc("Glass Cutting Plan", plan_a_name)
	plan_b = frappe.get_doc("Glass Cutting Plan", plan_b_name)
	if plan_a.cutting_job != plan_b.cutting_job:
		frappe.throw("Can only compare plans belonging to the same Cutting Job.")
	job = frappe.get_doc("Cutting Job", plan_a.cutting_job)
	require_doc_permission(job, "read")
	include_costs = can_view_costs()
	cmp = compare_plans(
		_safe_plan_summary(plan_a, include_costs=include_costs),
		_safe_plan_summary(plan_b, include_costs=include_costs),
	)
	return cmp.to_dict()


@frappe.whitelist()
def approve_cutting_plan(
	cutting_job_name: str,
	plan_name: str,
	expected_modified: str | None = None,
) -> dict[str, Any]:
	"""Approve a specific complete, valid, shop-floor-ready candidate revision."""
	initial_job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_optimization_planner_access(initial_job, ptype="write")
	try:
		require_saved_draft_job(initial_job)
		check_expected_modified(initial_job.modified, expected_modified)

		# Parse plan payload first to discover resource keys for deterministic lock ordering.
		plan_preview = frappe.get_doc("Glass Cutting Plan", plan_name)
		if plan_preview.cutting_job != cutting_job_name:
			frappe.throw(f"Plan {plan_name} does not belong to Cutting Job {cutting_job_name}.")
		payload = json.loads(plan_preview.plan_payload_json or "{}")
		alloc_rows = _aggregate_plan_allocations(payload)
		resource_keys = [(a["item_code"], a["warehouse"], a["batch_no"]) for a in alloc_rows]

		locked_job = lock_cutting_job_and_competing_plans(cutting_job_name, resource_keys)
		require_saved_draft_job(locked_job)
		check_expected_modified(locked_job.modified, expected_modified)

		plan = frappe.get_doc("Glass Cutting Plan", plan_name, for_update=True)
		if plan.plan_status not in (PlanStatus.CANDIDATE.value, PlanStatus.APPROVED.value):
			frappe.throw(f"Plan {plan_name} cannot be approved from status {plan.plan_status}.")
		if not cint(plan.is_valid) or not cint(plan.is_complete) or not cint(plan.shop_floor_ready):
			frappe.throw(f"Plan {plan_name} is not valid, complete, and shop-floor ready.")

		# Verify immutable digest.
		payload = json.loads(plan.plan_payload_json or "{}")
		if not plan.plan_digest or compute_plan_digest(payload) != plan.plan_digest:
			frappe.throw(f"Plan {plan_name} failed immutable digest verification.")

		# Independent geometry & stage revalidation.
		inputs, results = deserialize_plan_groups(payload)
		val = validate_multi_group_results(inputs, results)
		if not val["shop_floor_ready"]:
			frappe.throw(
				f"Plan {plan_name} failed independent validation: "
				+ "; ".join(val["blocking_groups"] or [val["status"]])
			)

		# Demand fingerprint freshness.
		first_constraints = inputs[0].constraints if inputs else CuttingConstraints()
		selected_sources = [
			{
				"item_code": s.item_code,
				"warehouse": s.warehouse,
				"batch_no": s.batch_no,
				"source_role": s.source_type,
				"qty_consumed": s.available_qty,
			}
			for inp in inputs
			for s in inp.sheets
		]
		current_fp = compute_job_demand_fingerprint(
			locked_job,
			selected_sources=selected_sources,
			provider=plan.provider,
			constraints=first_constraints,
		)
		if current_fp != plan.input_fingerprint:
			frappe.throw(
				f"Plan {plan_name} is stale because Cutting Job demand or configuration changed."
			)

		# Live stock & competing allocation recheck inside transaction.
		backend = FrappeStockBackend()
		p_date, p_time, _p_dt = get_stock_snapshot_datetime()
		_, stock_errs, stock_warns = validate_selected_sources(
			locked_job,
			[
				{
					"item_code": a["item_code"],
					"warehouse": a["warehouse"],
					"batch_no": a["batch_no"],
					"source_role": a["source_type"],
					"qty_consumed": a["qty_allocated"],
				}
				for a in alloc_rows
			],
			backend=backend,
			include_remnants=first_constraints.include_remnants,
			posting_date=p_date,
			posting_time=p_time,
		)
		if stock_errs:
			frappe.throw("Live stock check failed: " + " ".join(stock_errs))

		now = now_datetime()
		user = frappe.session.user or "Administrator"

		# Enforce single active Approved/Applied plan per job; preserve supersession audit history.
		other_active = frappe.get_all(
			"Glass Cutting Plan",
			filters={
				"cutting_job": locked_job.name,
				"name": ["!=", plan.name],
				"plan_status": ["in", [PlanStatus.APPROVED.value, PlanStatus.APPLIED.value]],
			},
			pluck="name",
		)
		for other_name in other_active:
			other_doc = frappe.get_doc("Glass Cutting Plan", other_name, for_update=True)
			other_doc.plan_status = PlanStatus.SUPERSEDED.value
			other_doc.superseded_by = plan.name
			other_doc.superseded_at = now
			for alloc in other_doc.allocations:
				alloc.is_active = 0
			other_doc.flags.gf_opt2_server_write = True
			other_doc.save(ignore_permissions=True)

		plan.plan_status = PlanStatus.APPROVED.value
		plan.approved_by = user
		plan.approved_at = now
		plan.set("allocations", [{**r, "is_active": 1} for r in alloc_rows])
		plan.flags.gf_opt2_server_write = True
		plan.save(ignore_permissions=True)

		locked_job.active_cutting_plan = plan.name
		locked_job.cutting_plan_status = PlanStatus.APPROVED.value
		locked_job.cutting_plan_fingerprint = plan.input_fingerprint
		locked_job.cutting_plan_yield_pct = plan.yield_percent
		locked_job.cutting_plan_utilization_pct = plan.utilization_percent
		locked_job.flags.gf_opt2_server_write = True
		locked_job.save(ignore_permissions=True)

		return {
			"ok": True,
			"plan": plan.name,
			"revision_number": cint(plan.revision_number),
			"plan_status": plan.plan_status,
			"warnings": stock_warns,
			"message": f"Plan {plan.name} (rev {plan.revision_number}) approved.",
		}
	except Exception as exc:
		raise_for_opt_error(exc)
		raise


@frappe.whitelist()
def preview_apply_cutting_plan(cutting_job_name: str, plan_name: str) -> dict[str, Any]:
	"""Return row-level Apply diff preview and Repack #1 contract compatibility check."""
	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_optimization_planner_access(job, ptype="write")
	plan = frappe.get_doc("Glass Cutting Plan", plan_name)
	p_date, p_time, _p_dt = get_stock_snapshot_datetime()
	try:
		preview = preview_apply_plan(
			job,
			plan,
			backend=FrappeStockBackend(),
			prior_applied_plan_name=job.get("applied_cutting_plan"),
			posting_date=p_date,
			posting_time=p_time,
		)
	except Exception as exc:
		raise_for_opt_error(exc)
		raise
	return preview.to_public_dict(include_costs=False)


@frappe.whitelist()
def apply_cutting_plan(
	cutting_job_name: str,
	plan_name: str,
	expected_modified: str | None = None,
	reconcile_manual_sources: int = 0,
	reconciliation: str | dict[str, Any] | None = None,
) -> dict[str, Any]:
	"""Atomically and idempotently apply an Approved plan revision onto a draft Cutting Job."""
	initial_job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_optimization_planner_access(initial_job, ptype="write")
	savepoint_name = f"gf_opt2_apply_{frappe.generate_hash(length=8)}"
	try:
		require_saved_draft_job(initial_job)
		plan_preview = frappe.get_doc("Glass Cutting Plan", plan_name)
		if plan_preview.cutting_job != cutting_job_name:
			frappe.throw(f"Plan {plan_name} does not belong to Cutting Job {cutting_job_name}.")

		payload = json.loads(plan_preview.plan_payload_json or "{}")
		alloc_rows = _aggregate_plan_allocations(payload)
		resource_keys = [(a["item_code"], a["warehouse"], a["batch_no"]) for a in alloc_rows]

		p_date, p_time, _p_dt = get_stock_snapshot_datetime()
		# Acquire deterministic locks BEFORE checking idempotency to prevent concurrent races.
		locked_job = lock_cutting_job_and_competing_plans(cutting_job_name, resource_keys)
		require_saved_draft_job(locked_job)
		plan = frappe.get_doc("Glass Cutting Plan", plan_name, for_update=True)

		# Idempotent short-circuit if exact revision already applied with matching digest.
		if (
			locked_job.get("applied_cutting_plan") == plan_name
			and plan.plan_status == PlanStatus.APPLIED.value
			and locked_job.get("applied_rows_digest")
			and compute_applied_rows_digest(locked_job) == locked_job.get("applied_rows_digest")
		):
			return {
				"ok": True,
				"idempotent": True,
				"plan": plan_name,
				"revision_number": cint(plan.revision_number),
				"message": f"Plan {plan_name} (rev {plan.revision_number}) is already applied.",
			}

		check_expected_modified(locked_job.modified, expected_modified)

		reconcile_flag = bool(cint(reconcile_manual_sources))
		preview = preview_apply_plan(
			locked_job,
			plan,
			backend=FrappeStockBackend(),
			prior_applied_plan_name=locked_job.get("applied_cutting_plan"),
			posting_date=p_date,
			posting_time=p_time,
			reconcile_manual_sources=reconcile_flag,
		)
		if preview.requires_confirmation:
			if not reconcile_flag:
				frappe.throw(
					"Cannot apply plan: manual source sheets require explicit reconciliation confirmation. "
					+ " | ".join(preview.blockers)
				)
			parsed_rec = _parse_json_arg(reconciliation, None)
			validate_reconciliation_confirmation(preview, locked_job, plan, parsed_rec)
		if not preview.can_apply:
			frappe.throw("Cannot apply plan: " + " | ".join(preview.blockers))

		user = frappe.session.user or "Administrator"
		now = now_datetime()
		frappe.db.savepoint(savepoint_name)
		try:
			projected = _build_projected_rows(plan.name, payload)
			rows_digest = apply_plan_to_job_object(locked_job, plan, projected=projected, preview=preview)
			locked_job.flags.gf_opt2_server_write = True
			locked_job.save(ignore_permissions=True)

			plan.plan_status = PlanStatus.APPLIED.value
			plan.applied_by = user
			plan.applied_at = now
			plan.applied_rows_digest = rows_digest
			for alloc in plan.allocations:
				alloc.is_active = 1
			plan.flags.gf_opt2_server_write = True
			plan.save(ignore_permissions=True)

			if hasattr(locked_job, "add_comment"):
				audit_text = build_apply_audit_comment(
					locked_job,
					plan,
					preview,
					user=user,
					timestamp=str(now),
				)
				locked_job.add_comment("Info", audit_text)
		except Exception:
			frappe.db.rollback(save_point=savepoint_name)
			raise

		return {
			"ok": True,
			"idempotent": False,
			"plan": plan.name,
			"revision_number": cint(plan.revision_number),
			"applied_rows_digest": rows_digest,
			"reconciliation_summary": preview.summary,
			"message": f"Plan {plan.name} (rev {plan.revision_number}) applied to draft Cutting Job {locked_job.name}.",
		}
	except Exception as exc:
		raise_for_opt_error(exc)
		raise


@frappe.whitelist()
def preview_clear_cutting_plan(cutting_job_name: str) -> dict[str, Any]:
	"""Return diff preview for Clear Plan (showing removed generated rows vs preserved manual rows)."""
	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_optimization_planner_access(job, ptype="write")
	pending = frappe.get_all(
		"Glass Cutting Optimization Run",
		filters={
			"cutting_job": job.name,
			"run_status": ["in", [RunStatus.QUEUED.value, RunStatus.RUNNING.value]],
		},
		pluck="name",
	)
	alloc_count = 0
	for pname in (job.get("applied_cutting_plan"), job.get("active_cutting_plan")):
		if pname and frappe.db.exists("Glass Cutting Plan", pname):
			alloc_count += frappe.db.count(
				"Glass Cutting Plan Allocation",
				{"parent": pname, "is_active": 1},
			)
	try:
		return preview_clear_plan(job, pending_runs=pending, allocations_count=alloc_count).to_public_dict()
	except Exception as exc:
		raise_for_opt_error(exc)
		raise


@frappe.whitelist()
def clear_cutting_plan(
	cutting_job_name: str,
	confirmed: int = 0,
	expected_modified: str | None = None,
	reset_execution: int = 0,
) -> dict[str, Any]:
	"""Explicitly clear an OPT-2 plan while preserving manual/edited rows and audit history."""
	if not cint(confirmed):
		frappe.throw("Explicit confirmation is required before clearing a cutting plan.")
	initial_job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_optimization_planner_access(initial_job, ptype="write")
	savepoint_name = f"gf_opt2_clear_{frappe.generate_hash(length=8)}"
	try:
		require_saved_draft_job(initial_job)
		check_expected_modified(initial_job.modified, expected_modified)

		locked_job = lock_cutting_job_and_competing_plans(cutting_job_name)
		exec_status = str(locked_job.get("execution_status") or "Not Started")
		if exec_status == "Confirmed":
			frappe.throw(
				"Cannot clear cutting plan while Actual Cutting Execution is Confirmed. "
				"Reopen Execution first."
			)
		has_recorded_actuals = (
			bool(locked_job.get("actual_remnants"))
			or bool(locked_job.get("piece_sheet_allocations"))
			or any(
				float(p.get("qty_cut") or 0) > 0 or float(p.get("qty_broken") or 0) > 0
				for p in (locked_job.get("pieces") or [])
			)
		)
		if exec_status == "In Progress" and has_recorded_actuals and not cint(reset_execution):
			frappe.throw(
				"Cannot clear cutting plan while in-progress actual execution results exist. "
				"Confirm explicit execution reset before clearing."
			)

		now = now_datetime()
		user = frappe.session.user or "Administrator"

		frappe.db.savepoint(savepoint_name)
		try:
			if exec_status == "In Progress":
				from glass_factory.glass_factory.cutting_execution import (
					build_execution_audit_comment,
					reset_execution_on_job,
				)

				reset_execution_on_job(locked_job)
				locked_job.flags.gf_exec_server_write = True
				if hasattr(locked_job, "add_comment"):
					locked_job.add_comment(
						"Info",
						build_execution_audit_comment(
							"Execution Reset on Clear Plan",
							locked_job,
							user=user,
							timestamp=str(now),
							detail="In-progress execution data explicitly reset during Clear Plan.",
						),
					)

			pending = frappe.get_all(
				"Glass Cutting Optimization Run",
				filters={
					"cutting_job": locked_job.name,
					"run_status": ["in", [RunStatus.QUEUED.value, RunStatus.RUNNING.value]],
				},
				pluck="name",
			)
			for run_name in pending:
				frappe.db.set_value(
					"Glass Cutting Optimization Run",
					run_name,
					{
						"cancel_requested": 1,
						"is_superseded": 1,
						"run_status": RunStatus.CANCELLED.value,
						"cancelled_by": user,
						"cancelled_at": now,
					},
					update_modified=True,
				)

			# Release ONLY this job's soft allocations and mark active/applied plans Cleared (keeping history).
			active_plans = frappe.get_all(
				"Glass Cutting Plan",
				filters={
					"cutting_job": locked_job.name,
					"plan_status": ["in", [PlanStatus.APPROVED.value, PlanStatus.APPLIED.value]],
				},
				pluck="name",
			)
			for pname in active_plans:
				pdoc = frappe.get_doc("Glass Cutting Plan", pname, for_update=True)
				pdoc.plan_status = PlanStatus.CLEARED.value
				pdoc.cleared_by = user
				pdoc.cleared_at = now
				for alloc in pdoc.allocations:
					alloc.is_active = 0
				pdoc.flags.gf_opt2_server_write = True
				pdoc.save(ignore_permissions=True)

			preview = clear_plan_from_job_object(locked_job)
			locked_job.flags.gf_opt2_server_write = True
			locked_job.save(ignore_permissions=True)
			if hasattr(locked_job, "reload"):
				locked_job.reload()
		except Exception:
			frappe.db.rollback(save_point=savepoint_name)
			raise

		return {
			"ok": True,
			"cleared_plans": active_plans,
			"cancelled_runs": pending,
			"preview": preview.to_public_dict(),
			"area_summary": {
				"total_raw_area_m2": float(locked_job.get("total_raw_area_m2") or 0.0),
				"total_required_area_m2": float(locked_job.get("total_required_area_m2") or 0.0),
				"total_produced_area_m2": float(locked_job.get("total_produced_area_m2") or 0.0),
				"total_remnant_area_m2": float(locked_job.get("total_remnant_area_m2") or 0.0),
				"calculated_waste_area_m2": float(locked_job.get("calculated_waste_area_m2") or 0.0),
				"source_sheets_count": len(locked_job.get("source_sheets") or []),
			},
			"message": "Cutting plan detached; human edits, restored manual rows, and historical audit records preserved.",
		}
	except Exception as exc:
		raise_for_opt_error(exc)
		raise


def _render_workshop_print_format_safe(
	*,
	cutting_job_name: str,
	document_title: str,
	renderer,
) -> dict[str, Any]:
	"""Render a Print Format safely, returning a clean blocked notice for eligibility failures.

	Genuine PermissionErrors and unexpected rendering/database errors ALWAYS propagate.
	"""
	from glass_factory.glass_factory.optimization.print_renderer import (
		render_workshop_print_blocked_html,
	)

	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_doc_permission(job, "print")
	applied_plan_name = str(job.get("applied_cutting_plan") or "").strip()
	active_plan_name = str(job.get("active_cutting_plan") or "").strip()
	standard_unavailable = "Workshop documents are unavailable. Approve and apply a valid cutting plan before printing."

	if not applied_plan_name:
		reason_code = "no_plan"
		heading = "Workshop Printing Unavailable — No Eligible Cutting Plan"
		reason = standard_unavailable
		guidance = (
			"Select eligible physical sheets, run Optimization, review and approve "
			"a valid candidate revision, and apply it to this draft Cutting Job before printing."
		)
		badge = "NO ELIGIBLE PLAN"
		if active_plan_name and frappe.db.exists("Glass Cutting Plan", active_plan_name):
			active_plan = frappe.get_doc("Glass Cutting Plan", active_plan_name)
			active_status = str(active_plan.get("plan_status") or "")
			if active_status == PlanStatus.APPROVED.value:
				reason_code = "approved_unapplied"
				heading = "Workshop Printing Unavailable — Approved Plan Not Applied"
				reason = f"{standard_unavailable} Approved plan {active_plan_name} has not been applied to Cutting Job {job.name} yet."
				guidance = f"Open Cutting Job {job.name}, click Optimization -> Apply Plan for {active_plan_name}, confirm reconciliation if prompted, and print again."
				badge = "NOT APPLIED"
			elif active_status == PlanStatus.CANDIDATE.value:
				reason_code = "candidate_plan"
				heading = "Workshop Printing Unavailable — Candidate Plan Only"
				reason = f"{standard_unavailable} Active plan {active_plan_name} is still a Candidate revision."
				guidance = f"Review, approve, and apply plan {active_plan_name} before printing operational workshop documents."
				badge = "NOT APPROVED"
			elif active_status == PlanStatus.CLEARED.value:
				reason_code = "cleared_plan"
				heading = "Workshop Printing Unavailable — Plan Cleared"
				reason = f"{standard_unavailable} Plan {active_plan_name} was cleared."
				badge = "PLAN CLEARED"
			elif active_status == PlanStatus.SUPERSEDED.value:
				reason_code = "superseded_plan"
				heading = "Workshop Printing Unavailable — Plan Superseded"
				reason = f"{standard_unavailable} Plan {active_plan_name} was superseded by a newer revision."
				badge = "SUPERSEDED"
			elif active_status == PlanStatus.STALE.value:
				reason_code = "stale_plan"
				heading = "Plan Stale — Re-optimize Required"
				reason = f"{standard_unavailable} Plan {active_plan_name} is stale."
				guidance = "Re-optimize, approve, and apply a fresh revision before issuing workshop documents."
				badge = "PLAN STALE"
		return {
			"ok": False,
			"blocked": True,
			"reason_code": reason_code,
			"html": render_workshop_print_blocked_html(
				job_name=job.name,
				document_title=document_title,
				heading=heading,
				reason=reason,
				guidance=guidance,
				status_badge=badge,
			),
		}

	if not frappe.db.exists("Glass Cutting Plan", applied_plan_name):
		return {
			"ok": False,
			"blocked": True,
			"reason_code": "missing_plan",
			"html": render_workshop_print_blocked_html(
				job_name=job.name,
				document_title=document_title,
				heading="Workshop Printing Unavailable — Linked Plan Missing",
				reason=f"{standard_unavailable} Linked plan reference {applied_plan_name} could not be found.",
				guidance="Clear the missing plan reference, re-optimize, approve, and re-apply a valid plan.",
				status_badge="MISSING PLAN",
			),
		}

	plan = frappe.get_doc("Glass Cutting Plan", applied_plan_name)
	if plan.cutting_job != job.name:
		return {
			"ok": False,
			"blocked": True,
			"reason_code": "ineligible_plan",
			"html": render_workshop_print_blocked_html(
				job_name=job.name,
				document_title=document_title,
				heading="Workshop Printing Unavailable — Plan Mismatch",
				reason=f"{standard_unavailable} Linked plan {plan.name} does not belong to Cutting Job {job.name}.",
				guidance="Clear the invalid plan link and re-run optimization on this Cutting Job.",
				status_badge="PRINTING BLOCKED",
			),
		}

	allowed, is_draft, reason = check_print_eligibility(
		job,
		plan,
		preview_draft=False,
		can_preview_draft=False,
		check_demand_freshness=True,
	)
	if not allowed:
		plan_status = str(plan.plan_status or "")
		lowered = reason.lower()
		if plan_status == PlanStatus.STALE.value or "stale" in lowered or "modified after apply" in lowered:
			reason_code = "stale_plan"
			heading = "Plan Stale — Re-optimize Required"
			badge = "PLAN STALE"
		elif plan_status == PlanStatus.CLEARED.value:
			reason_code = "cleared_plan"
			heading = "Workshop Printing Unavailable — Plan Cleared"
			badge = "PLAN CLEARED"
		elif plan_status == PlanStatus.SUPERSEDED.value:
			reason_code = "superseded_plan"
			heading = "Workshop Printing Unavailable — Plan Superseded"
			badge = "SUPERSEDED"
		elif plan_status == PlanStatus.APPROVED.value:
			reason_code = "approved_unapplied"
			heading = "Workshop Printing Unavailable — Approved Plan Not Applied"
			badge = "NOT APPLIED"
		elif plan_status == PlanStatus.CANDIDATE.value:
			reason_code = "candidate_plan"
			heading = "Workshop Printing Unavailable — Candidate Plan Only"
			badge = "NOT APPROVED"
		else:
			reason_code = "ineligible_plan"
			heading = "Workshop Printing Unavailable — Plan Not Eligible"
			badge = "PRINTING BLOCKED"
		return {
			"ok": False,
			"blocked": True,
			"reason_code": reason_code,
			"html": render_workshop_print_blocked_html(
				job_name=job.name,
				document_title=document_title,
				heading=heading,
				reason=f"{standard_unavailable} {reason}",
				guidance=(
					"Re-optimize, approve, and re-apply a fresh revision before issuing "
					"cut maps or piece labels to the workshop."
					if reason_code == "stale_plan"
					else "Approve and apply a valid, complete, shop-floor-ready cutting plan revision."
				),
				status_badge=badge,
			),
		}

	raw_payload = plan.plan_payload_json or "{}"
	try:
		payload = json.loads(raw_payload)
	except (TypeError, ValueError):
		return {
			"ok": False,
			"blocked": True,
			"reason_code": "invalidated_plan",
			"html": render_workshop_print_blocked_html(
				job_name=job.name,
				document_title=document_title,
				heading="Workshop Printing Unavailable — Plan Integrity Check Failed",
				reason=f"{standard_unavailable} Plan {plan.name} payload JSON is invalid.",
				guidance="Do not cut from this plan. Re-run optimization, approve, and re-apply a new revision.",
				status_badge="INTEGRITY BLOCKED",
			),
		}

	if not plan.plan_digest or compute_plan_digest(payload) != plan.plan_digest:
		return {
			"ok": False,
			"blocked": True,
			"reason_code": "invalidated_plan",
			"html": render_workshop_print_blocked_html(
				job_name=job.name,
				document_title=document_title,
				heading="Workshop Printing Unavailable — Plan Integrity Check Failed",
				reason=f"{standard_unavailable} Plan {plan.name} failed immutable digest verification.",
				guidance="Do not cut from this plan. Re-run optimization, approve, and re-apply a new revision.",
				status_badge="INTEGRITY BLOCKED",
			),
		}

	html = renderer(job, plan, payload, is_draft)
	return {
		"ok": True,
		"blocked": False,
		"html": html,
		"draft_watermark": is_draft,
		"plan": plan.name,
	}


@frappe.whitelist()
def render_cut_map_pack_print_format(cutting_job_name: str) -> dict[str, Any]:
	"""Print Format entrypoint for Cutting Job Cut Map Pack (never raises on missing/stale plan)."""
	from glass_factory.glass_factory.optimization.print_renderer import render_cut_map_pack_html

	return _render_workshop_print_format_safe(
		cutting_job_name=cutting_job_name,
		document_title="Cut Map Pack",
		renderer=lambda job, plan, payload, is_draft: render_cut_map_pack_html(
			job_name=job.name,
			revision_number=cint(plan.revision_number),
			plan_name=plan.name,
			plan_payload=payload,
			draft_watermark=is_draft,
			include_customer=True,
		),
	)


@frappe.whitelist()
def render_piece_labels_print_format(
	cutting_job_name: str,
	label_width_mm: float = 100.0,
	label_height_mm: float = 60.0,
) -> dict[str, Any]:
	"""Print Format entrypoint for Cutting Job Piece Labels (never raises on missing/stale plan)."""
	from glass_factory.glass_factory.optimization.print_renderer import render_piece_labels_html

	return _render_workshop_print_format_safe(
		cutting_job_name=cutting_job_name,
		document_title="Piece Labels",
		renderer=lambda job, plan, payload, is_draft: render_piece_labels_html(
			job_name=job.name,
			revision_number=cint(plan.revision_number),
			plan_name=plan.name,
			plan_payload=payload,
			draft_watermark=is_draft,
			include_customer=True,
			label_width_mm=float(label_width_mm),
			label_height_mm=float(label_height_mm),
		),
	)


@frappe.whitelist()
def render_cut_map_pack(
	cutting_job_name: str,
	plan_name: str,
	preview_draft: int = 0,
) -> dict[str, Any]:
	"""Permission-checked workshop Cut Map Pack HTML (zero costs)."""
	from glass_factory.glass_factory.optimization.print_renderer import render_cut_map_pack_html

	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_doc_permission(job, "print")
	if not plan_name or not frappe.db.exists("Glass Cutting Plan", plan_name):
		frappe.throw(
			"No eligible Glass Cutting Plan is linked to this Cutting Job.",
			frappe.PermissionError,
		)
	plan = frappe.get_doc("Glass Cutting Plan", plan_name)
	if plan.cutting_job != job.name:
		frappe.throw("Plan does not belong to this Cutting Job.", frappe.PermissionError)

	allowed, is_draft, reason = check_print_eligibility(
		job,
		plan,
		preview_draft=bool(cint(preview_draft)),
		can_preview_draft=can_manage_optimization(),
		check_demand_freshness=not bool(cint(preview_draft)),
	)
	if not allowed:
		frappe.throw(reason, frappe.PermissionError)

	payload = json.loads(plan.plan_payload_json or "{}")
	html = render_cut_map_pack_html(
		job_name=job.name,
		revision_number=cint(plan.revision_number),
		plan_name=plan.name,
		plan_payload=payload,
		draft_watermark=is_draft,
		include_customer=True,
	)
	return {"ok": True, "html": html, "draft_watermark": is_draft, "plan": plan.name}


@frappe.whitelist()
def render_piece_labels(
	cutting_job_name: str,
	plan_name: str,
	preview_draft: int = 0,
	label_width_mm: float = 100.0,
	label_height_mm: float = 60.0,
) -> dict[str, Any]:
	"""Permission-checked workshop Piece Labels HTML (one label per piece, local barcode/QR, zero costs)."""
	from glass_factory.glass_factory.optimization.print_renderer import render_piece_labels_html

	job = frappe.get_doc("Cutting Job", cutting_job_name)
	require_doc_permission(job, "print")
	if not plan_name or not frappe.db.exists("Glass Cutting Plan", plan_name):
		frappe.throw(
			"No eligible Glass Cutting Plan is linked to this Cutting Job.",
			frappe.PermissionError,
		)
	plan = frappe.get_doc("Glass Cutting Plan", plan_name)
	if plan.cutting_job != job.name:
		frappe.throw("Plan does not belong to this Cutting Job.", frappe.PermissionError)

	allowed, is_draft, reason = check_print_eligibility(
		job,
		plan,
		preview_draft=bool(cint(preview_draft)),
		can_preview_draft=can_manage_optimization(),
		check_demand_freshness=not bool(cint(preview_draft)),
	)
	if not allowed:
		frappe.throw(reason, frappe.PermissionError)

	payload = json.loads(plan.plan_payload_json or "{}")
	html = render_piece_labels_html(
		job_name=job.name,
		revision_number=cint(plan.revision_number),
		plan_name=plan.name,
		plan_payload=payload,
		draft_watermark=is_draft,
		include_customer=True,
		label_width_mm=float(label_width_mm),
		label_height_mm=float(label_height_mm),
	)
	return {"ok": True, "html": html, "draft_watermark": is_draft, "plan": plan.name}

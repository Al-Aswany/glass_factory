"""Async optimization run orchestration, deduplication, cancellation, and multi-group execution.

Enqueues background jobs via ``frappe.enqueue(..., enqueue_after_commit=True)`` with worker
timeout headroom. No database row locks are held during native solver execution.
Cancelled, superseded, stale, or late worker results are rejected before persistence.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from glass_factory.glass_factory.optimization.config import (
	OptimizationSettings,
	ServerOptimizationConfig,
	load_optimization_settings,
	resolve_provider_name,
)
from glass_factory.glass_factory.optimization.input_builder import (
	aggregate_group_summaries,
	allocate_group_time_budgets,
)
from glass_factory.glass_factory.optimization.lifecycle import (
	_aggregate_plan_allocations,
	compute_job_demand_fingerprint,
	compute_plan_digest,
)
from glass_factory.glass_factory.optimization.models import (
	CuttingConstraints,
	GroupExecutionResult,
	MultiGroupOptimizationResult,
	OptimalityStatus,
	OptimizationInput,
	OptimizationStatus,
	PlanStatus,
	RunStatus,
	sanitize_plan_payload,
)
from glass_factory.glass_factory.optimization.registry import ProviderRegistry, get_default_registry
from glass_factory.glass_factory.optimization.service import OptimizationService
from glass_factory.glass_factory.optimization.stock_selector import (
	StockBackend,
	build_authoritative_inputs,
	get_stock_snapshot_datetime,
)
from glass_factory.glass_factory.optimization.validator import validate_multi_group_results

# In-process semaphore bounds solver concurrency inside any single worker/test process.
_SOLVER_SEMAPHORE_LOCK = threading.Lock()
_SOLVER_SEMAPHORES: dict[int, threading.BoundedSemaphore] = {}

RUN_STATUS_LABELS: dict[str, str] = {
	OptimizationStatus.TIMEOUT_WITH_INCUMBENT.value: "Feasible — time limit reached",
}


def _get_semaphore(limit: int) -> threading.BoundedSemaphore:
	key = max(1, int(limit))
	with _SOLVER_SEMAPHORE_LOCK:
		sem = _SOLVER_SEMAPHORES.get(key)
		if sem is None:
			sem = threading.BoundedSemaphore(key)
			_SOLVER_SEMAPHORES[key] = sem
		return sem


def compute_idempotency_key(cutting_job_name: str, input_fingerprint: str, provider: str) -> str:
	raw = f"{cutting_job_name}|{provider}|{input_fingerprint}"
	return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def map_optimization_status_to_run_status(status: OptimizationStatus | str) -> RunStatus:
	val = status.value if isinstance(status, OptimizationStatus) else str(status)
	mapping = {
		OptimizationStatus.VALID_COMPLETE.value: RunStatus.COMPLETED,
		OptimizationStatus.TIMEOUT_WITH_INCUMBENT.value: RunStatus.TIMEOUT_WITH_INCUMBENT,
		OptimizationStatus.TIMEOUT_NO_SOLUTION.value: RunStatus.TIMEOUT_NO_SOLUTION,
		OptimizationStatus.INFEASIBLE.value: RunStatus.INFEASIBLE,
		OptimizationStatus.VALID_PARTIAL.value: RunStatus.PARTIAL,
		OptimizationStatus.PROVIDER_UNAVAILABLE.value: RunStatus.PROVIDER_UNAVAILABLE,
		OptimizationStatus.EXECUTION_ERROR.value: RunStatus.FAILED,
		OptimizationStatus.INVALID_OUTPUT.value: RunStatus.FAILED,
		OptimizationStatus.CANCELLED.value: RunStatus.CANCELLED,
	}
	return mapping.get(val, RunStatus.FAILED)


def map_multi_group_to_plan_status(multi: MultiGroupOptimizationResult) -> PlanStatus:
	if multi.shop_floor_ready and multi.is_valid and multi.is_complete:
		return PlanStatus.CANDIDATE
	if multi.status == OptimizationStatus.INFEASIBLE:
		return PlanStatus.INFEASIBLE
	return PlanStatus.INVALID


def clamp_request_time_budget(
	requested_sec: float | None,
	settings: OptimizationSettings,
	server_config: ServerOptimizationConfig,
) -> float:
	"""Enforce server-side upper cap so clients can never bypass time budgets."""
	base = float(settings.optimization_time_limit_sec if requested_sec is None else requested_sec)
	if base <= 0:
		base = float(settings.optimization_time_limit_sec or 5.0)
	return min(base, float(server_config.max_time_limit_sec))


def check_input_size_limits(
	opt_inputs: Sequence[OptimizationInput],
	server_config: ServerOptimizationConfig,
) -> list[str]:
	errors: list[str] = []
	total_pieces = sum(inp.total_required_pieces for inp in opt_inputs)
	unique_sheets = len({s.sheet_instance_uid or s.sheet_id for inp in opt_inputs for s in inp.sheets})
	if total_pieces > server_config.max_pieces_per_job:
		errors.append(
			f"Total piece count ({total_pieces}) exceeds server limit ({server_config.max_pieces_per_job})."
		)
	if unique_sheets > server_config.max_sheets_per_job:
		errors.append(
			f"Candidate sheet count ({unique_sheets}) exceeds server limit ({server_config.max_sheets_per_job})."
		)
	return errors


def execute_multi_group_inputs(
	*,
	request_id: str,
	cutting_job: str,
	company: str,
	provider_name: str,
	opt_inputs: list[OptimizationInput],
	input_fingerprint: str,
	settings: OptimizationSettings,
	server_config: ServerOptimizationConfig | None = None,
	registry: ProviderRegistry | None = None,
	cancel_check: Callable[[], bool] | None = None,
	progress_callback: Callable[[float, str], None] | None = None,
) -> MultiGroupOptimizationResult:
	"""Execute all material groups under one bounded request time budget.

	No database locks are held here. Checks ``cancel_check`` before each group and
	after solving so cancelled/stale runs stop cleanly without accepting late results.
	"""
	srv = server_config or ServerOptimizationConfig()
	reg = registry or get_default_registry(enable_cop=settings.enable_cop)
	service = OptimizationService(registry=reg, settings=settings, server_config=srv)
	t0 = time.perf_counter()

	if cancel_check and cancel_check():
		return MultiGroupOptimizationResult(
			request_id=request_id,
			cutting_job=cutting_job,
			company=company,
			provider=provider_name,
			provider_version="",
			cut_type=opt_inputs[0].constraints.cut_type if opt_inputs else "Exact",
			input_fingerprint=input_fingerprint,
			status=OptimizationStatus.CANCELLED,
			warnings=["Optimization run cancelled before execution started."],
		)

	total_budget = clamp_request_time_budget(
		opt_inputs[0].metadata.get("total_request_time_budget_sec") if opt_inputs else None,
		settings,
		srv,
	)
	budgets = allocate_group_time_budgets(opt_inputs, total_budget)

	sem = _get_semaphore(srv.max_concurrent_runs)
	group_results: list[GroupExecutionResult] = []
	warnings: list[str] = []
	errors: list[str] = []
	provider_version = ""

	if not sem.acquire(timeout=min(5.0, max(1.0, total_budget))):
		return MultiGroupOptimizationResult(
			request_id=request_id,
			cutting_job=cutting_job,
			company=company,
			provider=provider_name,
			provider_version="",
			cut_type=opt_inputs[0].constraints.cut_type if opt_inputs else "Exact",
			input_fingerprint=input_fingerprint,
			status=OptimizationStatus.EXECUTION_ERROR,
			duration_sec=round(time.perf_counter() - t0, 6),
			errors=["Solver concurrency limit reached; please retry shortly."],
		)

	try:
		total_groups = max(1, len(opt_inputs))
		for idx, (inp, g_budget) in enumerate(zip(opt_inputs, budgets, strict=True)):
			if cancel_check and cancel_check():
				return MultiGroupOptimizationResult(
					request_id=request_id,
					cutting_job=cutting_job,
					company=company,
					provider=provider_name,
					provider_version=provider_version,
					cut_type=inp.constraints.cut_type,
					input_fingerprint=input_fingerprint,
					status=OptimizationStatus.CANCELLED,
					duration_sec=round(time.perf_counter() - t0, 6),
					warnings=["Optimization run cancelled during execution; late results discarded."],
				)
			if progress_callback:
				progress_callback(round((idx / total_groups) * 90.0, 1), f"Solving group {idx + 1}/{total_groups}: {inp.material.material_key}")

			elapsed = time.perf_counter() - t0
			remaining = max(0.2, total_budget - elapsed)
			effective_budget = min(g_budget, remaining)
			bounded_constraints = CuttingConstraints(
				kerf_mm=inp.constraints.kerf_mm,
				edge_trim_mm=inp.constraints.edge_trim_mm,
				guillotine_stages=inp.constraints.guillotine_stages,
				allow_rotation=inp.constraints.allow_rotation,
				min_remnant_width_mm=inp.constraints.min_remnant_width_mm,
				min_remnant_height_mm=inp.constraints.min_remnant_height_mm,
				min_remnant_area_m2=inp.constraints.min_remnant_area_m2,
				time_limit_sec=effective_budget,
				prefer_existing_remnants=inp.constraints.prefer_existing_remnants,
				first_cut_orientation=inp.constraints.first_cut_orientation,
				cut_type=inp.constraints.cut_type,
				include_remnants=inp.constraints.include_remnants,
			)
			bounded_inp = OptimizationInput(
				request_id=inp.request_id,
				job_reference=inp.job_reference,
				company=inp.company,
				provider=inp.provider,
				material=inp.material,
				sheets=inp.sheets,
				pieces=inp.pieces,
				constraints=bounded_constraints,
				input_fingerprint=inp.input_fingerprint,
				group_index=inp.group_index,
				metadata=inp.metadata,
				cost_basis=inp.cost_basis,
				cost_basis_notes=inp.cost_basis_notes,
				remnant_preference_mode=inp.remnant_preference_mode,
				remnant_preference_weight=inp.remnant_preference_weight,
			)
			res = service.optimize_input(bounded_inp, provider_override=provider_name)
			if res.solver_version and not provider_version:
				provider_version = res.solver_version
			warnings.extend(res.warnings)
			errors.extend(res.errors)
			group_results.append(
				GroupExecutionResult(
					group_index=idx,
					material_key=inp.material.material_key,
					opt_input=bounded_inp,
					result=res,
				)
			)
	finally:
		sem.release()

	# Late cancellation check after native execution completes.
	if cancel_check and cancel_check():
		return MultiGroupOptimizationResult(
			request_id=request_id,
			cutting_job=cutting_job,
			company=company,
			provider=provider_name,
			provider_version=provider_version,
			cut_type=opt_inputs[0].constraints.cut_type if opt_inputs else "Exact",
			input_fingerprint=input_fingerprint,
			status=OptimizationStatus.CANCELLED,
			duration_sec=round(time.perf_counter() - t0, 6),
			warnings=["Optimization run was cancelled before completion; native result discarded."],
		)

	if progress_callback:
		progress_callback(95.0, "Validating cut trees and area reconciliation")

	val = validate_multi_group_results(
		[g.opt_input for g in group_results],
		[g.result for g in group_results],
	)
	summary = aggregate_group_summaries([g.result for g in group_results])
	overall_status = OptimizationStatus(val["status"])
	if overall_status == OptimizationStatus.TIMEOUT_WITH_INCUMBENT:
		warnings.append(RUN_STATUS_LABELS[overall_status.value])
	if val["blocking_groups"]:
		warnings.extend([f"Blocking group: {msg}" for msg in val["blocking_groups"]])

	all_optimal = bool(group_results) and all(
		g.result.optimality_status == OptimalityStatus.PROVEN_OPTIMAL for g in group_results
	)
	if all_optimal and val["is_complete"]:
		opt_status = OptimalityStatus.PROVEN_OPTIMAL
	elif any(g.result.optimality_status == OptimalityStatus.PROVEN_INFEASIBLE for g in group_results):
		opt_status = OptimalityStatus.PROVEN_INFEASIBLE
	elif val["is_complete"]:
		opt_status = OptimalityStatus.FEASIBLE_INCUMBENT
	else:
		opt_status = OptimalityStatus.NOT_APPLICABLE

	return MultiGroupOptimizationResult(
		request_id=request_id,
		cutting_job=cutting_job,
		company=company,
		provider=provider_name,
		provider_version=provider_version,
		cut_type=opt_inputs[0].constraints.cut_type if opt_inputs else "Exact",
		input_fingerprint=input_fingerprint,
		groups=group_results,
		summary=summary,
		status=overall_status,
		optimality_status=opt_status,
		is_valid=bool(val["is_valid"]),
		is_complete=bool(val["is_complete"]),
		shop_floor_ready=bool(val["shop_floor_ready"]),
		duration_sec=round(time.perf_counter() - t0, 6),
		warnings=warnings,
		errors=errors,
	)


# ---------------------------------------------------------------------------
# Frappe Async Queue Orchestration
# ---------------------------------------------------------------------------


def _emit_progress(cutting_job: str, run_name: str, payload: dict[str, Any]) -> None:
	import frappe

	try:
		frappe.publish_realtime(
			event="glass_cutting_optimization_progress",
			message={"cutting_job": cutting_job, "run": run_name, **payload},
			doctype="Cutting Job",
			docname=cutting_job,
			after_commit=True,
		)
	except Exception:
		pass


def _recover_stale_runs_for_job(cutting_job_name: str, server_config: ServerOptimizationConfig) -> int:
	"""Mark abandoned Queued/Running rows whose heartbeat exceeded stale timeout as Failed."""
	import frappe
	from frappe.utils import add_to_date, now_datetime

	cutoff = add_to_date(now_datetime(), seconds=-int(server_config.stale_run_timeout_sec))
	stale = frappe.get_all(
		"Glass Cutting Optimization Run",
		filters={
			"cutting_job": cutting_job_name,
			"run_status": ["in", [RunStatus.QUEUED.value, RunStatus.RUNNING.value]],
			"modified": ["<", cutoff],
		},
		pluck="name",
	)
	for name in stale:
		frappe.db.set_value(
			"Glass Cutting Optimization Run",
			name,
			{
				"run_status": RunStatus.FAILED.value,
				"finished_at": now_datetime(),
				"error_message": "Marked failed by stale worker recovery.",
			},
			update_modified=True,
		)
	return len(stale)


def start_optimization_run(
	cutting_job: Any,
	selected_sources: Sequence[Mapping[str, Any]],
	*,
	backend: StockBackend,
	provider_override: str | None = None,
	constraints_override: Mapping[str, Any] | None = None,
	_sync_internal: bool = False,
) -> dict[str, Any]:
	"""Validate inputs, deduplicate identical in-flight runs, and enqueue worker execution."""
	import frappe
	from frappe.utils import now_datetime

	company = str(cutting_job.company or "")
	opt_settings = load_optimization_settings(company=company)
	srv = ServerOptimizationConfig.from_frappe_conf()
	provider_name = resolve_provider_name(opt_settings, provider_override)

	_recover_stale_runs_for_job(cutting_job.name, srv)

	c_over = dict(constraints_override or {})
	clamped_time = clamp_request_time_budget(c_over.get("time_limit_sec"), opt_settings, srv)
	constraints = opt_settings.to_constraints(
		kerf_mm=c_over.get("kerf_mm"),
		edge_trim_mm=c_over.get("edge_trim_mm"),
		guillotine_stages=c_over.get("guillotine_stages", "__default__"),
		allow_rotation=c_over.get("allow_rotation"),
		time_limit_sec=clamped_time,
		prefer_existing_remnants=c_over.get("prefer_existing_remnants"),
		first_cut_orientation=str(c_over.get("first_cut_orientation") or "any"),
	)
	constraints = CuttingConstraints(
		kerf_mm=constraints.kerf_mm,
		edge_trim_mm=constraints.edge_trim_mm,
		guillotine_stages=constraints.guillotine_stages,
		allow_rotation=constraints.allow_rotation,
		min_remnant_width_mm=constraints.min_remnant_width_mm,
		min_remnant_height_mm=constraints.min_remnant_height_mm,
		min_remnant_area_m2=constraints.min_remnant_area_m2,
		time_limit_sec=clamped_time,
		prefer_existing_remnants=constraints.prefer_existing_remnants,
		first_cut_orientation=constraints.first_cut_orientation,
		cut_type=str(c_over.get("cut_type") or "Exact"),
		include_remnants=bool(c_over.get("include_remnants", True)),
	)

	request_id = f"OPT-{uuid.uuid4().hex[:12].upper()}"
	p_date, p_time, _p_dt = get_stock_snapshot_datetime()
	opt_inputs, input_errors, input_warnings = build_authoritative_inputs(
		cutting_job,
		selected_sources,
		backend=backend,
		constraints=constraints,
		provider=provider_name,
		request_id=request_id,
		total_time_budget_sec=clamped_time,
		posting_date=p_date,
		posting_time=p_time,
	)
	if input_errors:
		return {"ok": False, "errors": input_errors, "warnings": input_warnings}

	size_errors = check_input_size_limits(opt_inputs, srv)
	if size_errors:
		return {"ok": False, "errors": size_errors, "warnings": input_warnings}

	fingerprint = compute_job_demand_fingerprint(
		cutting_job,
		selected_sources=selected_sources,
		provider=provider_name,
		constraints=constraints,
	)
	idempotency_key = compute_idempotency_key(cutting_job.name, fingerprint, provider_name)

	# Deduplicate identical in-flight run.
	existing_run = frappe.db.get_value(
		"Glass Cutting Optimization Run",
		{
			"cutting_job": cutting_job.name,
			"idempotency_key": idempotency_key,
			"run_status": ["in", [RunStatus.QUEUED.value, RunStatus.RUNNING.value]],
			"is_superseded": 0,
			"cancel_requested": 0,
		},
		["name", "run_status", "request_id"],
		as_dict=True,
	)
	if existing_run:
		return {
			"ok": True,
			"deduplicated": True,
			"run": existing_run.name,
			"request_id": existing_run.request_id,
			"run_status": existing_run.run_status,
			"warnings": input_warnings,
		}

	# Supersede any prior active queued/running jobs for this Cutting Job (without erasing plans).
	prior_runs = frappe.get_all(
		"Glass Cutting Optimization Run",
		filters={
			"cutting_job": cutting_job.name,
			"run_status": ["in", [RunStatus.QUEUED.value, RunStatus.RUNNING.value]],
			"is_superseded": 0,
		},
		pluck="name",
	)
	for pr in prior_runs:
		frappe.db.set_value(
			"Glass Cutting Optimization Run",
			pr,
			{"is_superseded": 1, "run_status": RunStatus.STALE.value},
			update_modified=True,
		)

	run_doc = frappe.get_doc(
		{
			"doctype": "Glass Cutting Optimization Run",
			"cutting_job": cutting_job.name,
			"company": company,
			"request_id": request_id,
			"idempotency_key": idempotency_key,
			"provider": provider_name,
			"cut_type": constraints.cut_type,
			"run_status": RunStatus.QUEUED.value,
			"progress_percent": 0,
			"progress_stage": "Queued",
			"time_budget_sec": clamped_time,
			"requested_by": frappe.session.user or "Administrator",
			"input_fingerprint": fingerprint,
		}
	)
	run_doc.insert(ignore_permissions=True)

	frappe.db.set_value(
		"Cutting Job",
		cutting_job.name,
		{
			"current_optimization_run": run_doc.name,
			"optimization_provider": provider_name,
			"cutting_plan_status": "Queued" if not cutting_job.get("applied_cutting_plan") else cutting_job.get("cutting_plan_status"),
		},
		update_modified=False,
	)

	serialized_inputs = [inp.to_dict(include_costs=True) for inp in opt_inputs]
	worker_timeout = int(clamped_time + srv.worker_timeout_headroom_sec)

	if _sync_internal:
		_execute_run_job(
			run_name=run_doc.name,
			request_id=request_id,
			cutting_job_name=cutting_job.name,
			provider_name=provider_name,
			serialized_inputs=serialized_inputs,
			input_fingerprint=fingerprint,
		)
	else:
		frappe.enqueue(
			"glass_factory.glass_factory.optimization.runner._execute_run_job",
			queue="long",
			timeout=worker_timeout,
			enqueue_after_commit=True,
			job_id=f"gf-opt-{run_doc.name}",
			run_name=run_doc.name,
			request_id=request_id,
			cutting_job_name=cutting_job.name,
			provider_name=provider_name,
			serialized_inputs=serialized_inputs,
			input_fingerprint=fingerprint,
		)
		frappe.db.set_value(
			"Glass Cutting Optimization Run",
			run_doc.name,
			{"worker_job_id": f"gf-opt-{run_doc.name}", "heartbeat_at": now_datetime()},
			update_modified=False,
		)

	_emit_progress(cutting_job.name, run_doc.name, {"run_status": RunStatus.QUEUED.value, "progress_percent": 0})
	return {
		"ok": True,
		"deduplicated": False,
		"run": run_doc.name,
		"request_id": request_id,
		"run_status": RunStatus.QUEUED.value,
		"warnings": input_warnings,
	}


def _execute_run_job(
	*,
	run_name: str,
	request_id: str,
	cutting_job_name: str,
	provider_name: str,
	serialized_inputs: list[dict[str, Any]],
	input_fingerprint: str,
) -> None:
	"""Background worker entry point. Holds NO DB locks while PackingSolver executes."""
	import frappe
	from frappe.utils import now_datetime

	from glass_factory.glass_factory.optimization.lifecycle import deserialize_plan_groups

	def _is_cancelled_or_stale() -> bool:
		state = frappe.db.get_value(
			"Glass Cutting Optimization Run",
			run_name,
			["cancel_requested", "is_superseded", "request_id"],
			as_dict=True,
		)
		if not state or state.request_id != request_id:
			return True
		return bool(state.cancel_requested or state.is_superseded)

	if _is_cancelled_or_stale():
		frappe.db.set_value(
			"Glass Cutting Optimization Run",
			run_name,
			{"run_status": RunStatus.CANCELLED.value, "finished_at": now_datetime()},
			update_modified=True,
		)
		return

	frappe.db.set_value(
		"Glass Cutting Optimization Run",
		run_name,
		{
			"run_status": RunStatus.RUNNING.value,
			"started_at": now_datetime(),
			"heartbeat_at": now_datetime(),
			"progress_percent": 5,
			"progress_stage": "Preparing solver inputs",
		},
		update_modified=True,
	)
	_emit_progress(cutting_job_name, run_name, {"run_status": RunStatus.RUNNING.value, "progress_percent": 5})

	company = frappe.db.get_value("Cutting Job", cutting_job_name, "company") or ""
	opt_settings = load_optimization_settings(company=company)
	srv = ServerOptimizationConfig.from_frappe_conf()

	# Reconstruct typed OptimizationInputs from snapshot.
	fake_payload = {"groups": [{"input": d, "result": {}} for d in serialized_inputs]}
	opt_inputs, _ = deserialize_plan_groups(fake_payload)

	def _progress(pct: float, stage: str) -> None:
		frappe.db.set_value(
			"Glass Cutting Optimization Run",
			run_name,
			{"progress_percent": pct, "progress_stage": stage, "heartbeat_at": now_datetime()},
			update_modified=False,
		)
		_emit_progress(cutting_job_name, run_name, {"run_status": RunStatus.RUNNING.value, "progress_percent": pct, "progress_stage": stage})

	multi = execute_multi_group_inputs(
		request_id=request_id,
		cutting_job=cutting_job_name,
		company=company,
		provider_name=provider_name,
		opt_inputs=opt_inputs,
		input_fingerprint=input_fingerprint,
		settings=opt_settings,
		server_config=srv,
		cancel_check=_is_cancelled_or_stale,
		progress_callback=_progress,
	)

	# Reject late result if cancelled/superseded while solver was running.
	if _is_cancelled_or_stale() or multi.status == OptimizationStatus.CANCELLED:
		frappe.db.set_value(
			"Glass Cutting Optimization Run",
			run_name,
			{
				"run_status": RunStatus.CANCELLED.value,
				"finished_at": now_datetime(),
				"duration_sec": multi.duration_sec,
				"progress_stage": "Cancelled (late result discarded)",
			},
			update_modified=True,
		)
		_emit_progress(cutting_job_name, run_name, {"run_status": RunStatus.CANCELLED.value, "progress_percent": 100})
		return

	# Persist immutable candidate revision (never replaces current approved/applied plan!).
	prev_revs = frappe.get_all(
		"Glass Cutting Plan",
		filters={"cutting_job": cutting_job_name},
		fields=["revision_number"],
		order_by="revision_number desc",
		limit=1,
	)
	next_rev = (int(prev_revs[0].revision_number) + 1) if prev_revs else 1
	cost_stripped_payload = sanitize_plan_payload(multi.to_dict(include_costs=False))
	cost_valuation_payload = {
		g.material_key: {
			"cost_basis": g.opt_input.cost_basis,
			"cost_basis_notes": g.opt_input.cost_basis_notes,
			"sheets": [
				{
					"sheet_id": s.sheet_id,
					"item_code": s.item_code,
					"batch_no": s.batch_no,
					"valuation_rate": s.valuation_rate,
					"valuation_currency": s.valuation_currency,
					"valuation_source": s.valuation_source,
					"valuation_is_estimate": s.valuation_is_estimate,
				}
				for s in g.opt_input.sheets
			],
		}
		for g in multi.groups
	}
	plan_status = map_multi_group_to_plan_status(multi)
	run_status = map_optimization_status_to_run_status(multi.status)

	plan_doc = frappe.get_doc(
		{
			"doctype": "Glass Cutting Plan",
			"cutting_job": cutting_job_name,
			"company": company,
			"revision_number": next_rev,
			"plan_status": plan_status.value,
			"optimization_run": run_name,
			"provider": multi.provider,
			"provider_version": multi.provider_version,
			"cut_type": multi.cut_type,
			"optimality_status": multi.optimality_status.value,
			"is_valid": 1 if multi.is_valid else 0,
			"is_complete": 1 if multi.is_complete else 0,
			"shop_floor_ready": 1 if multi.shop_floor_ready else 0,
			"sheets_consumed": multi.summary.sheets_consumed,
			"total_required_pieces": multi.summary.total_required_pieces,
			"total_placed_pieces": multi.summary.total_placed_pieces,
			"total_source_area_m2": multi.summary.total_source_area_m2,
			"total_piece_area_m2": multi.summary.total_useful_piece_area_m2,
			"total_reusable_remnant_area_m2": multi.summary.total_reusable_remnant_area_m2,
			"total_scrap_area_m2": multi.summary.total_scrap_area_m2,
			"total_kerf_loss_area_m2": multi.summary.total_kerf_loss_area_m2,
			"total_trim_loss_area_m2": multi.summary.total_trim_loss_area_m2,
			"yield_percent": multi.summary.production_yield_percent,
			"utilization_percent": multi.summary.material_utilization_percent,
			"waste_percent": multi.summary.waste_percent,
			"duration_sec": multi.duration_sec,
			"cost_basis": opt_inputs[0].cost_basis if opt_inputs else "area",
			"cost_basis_notes": "; ".join(sorted({g.opt_input.cost_basis_notes for g in multi.groups if g.opt_input.cost_basis_notes})),
			"input_fingerprint": input_fingerprint,
			"plan_digest": compute_plan_digest(cost_stripped_payload),
			"status_note": "; ".join(multi.errors or multi.warnings)[:500],
			"plan_payload_json": json.dumps(cost_stripped_payload, allow_nan=False),
			"normalized_input_json": json.dumps(serialized_inputs),
			"cost_valuation_json": json.dumps(cost_valuation_payload),
			"allocations": [
				{**row, "is_active": 0}
				for row in _aggregate_plan_allocations(cost_stripped_payload)
			],
		}
	)
	plan_doc.flags.gf_opt2_server_write = True
	plan_doc.insert(ignore_permissions=True)

	frappe.db.set_value(
		"Glass Cutting Optimization Run",
		run_name,
		{
			"run_status": run_status.value,
			"finished_at": now_datetime(),
			"duration_sec": multi.duration_sec,
			"progress_percent": 100,
			"progress_stage": RUN_STATUS_LABELS.get(multi.status.value, run_status.value),
			"resulting_plan": plan_doc.name,
			"error_message": "; ".join(multi.errors)[:500] if multi.errors else "",
		},
		update_modified=True,
	)

	# Keep any existing applied/approved plan intact on failed/infeasible rerun!
	current_cj = frappe.db.get_value(
		"Cutting Job",
		cutting_job_name,
		["applied_cutting_plan", "active_cutting_plan", "current_optimization_run"],
		as_dict=True,
	)
	if current_cj and current_cj.current_optimization_run == run_name and not current_cj.applied_cutting_plan:
		if plan_status == PlanStatus.CANDIDATE:
			frappe.db.set_value(
				"Cutting Job",
				cutting_job_name,
				{
					"active_cutting_plan": plan_doc.name,
					"cutting_plan_status": PlanStatus.CANDIDATE.value,
					"cutting_plan_yield_pct": multi.summary.production_yield_percent,
					"cutting_plan_utilization_pct": multi.summary.material_utilization_percent,
				},
				update_modified=False,
			)
		elif not current_cj.active_cutting_plan:
			frappe.db.set_value(
				"Cutting Job",
				cutting_job_name,
				{"cutting_plan_status": run_status.value if run_status.value in ("Failed", "Infeasible", "Cancelled") else "Failed"},
				update_modified=False,
			)

	_emit_progress(
		cutting_job_name,
		run_name,
		{
			"run_status": run_status.value,
			"progress_percent": 100,
			"plan": plan_doc.name,
			"revision_number": next_rev,
			"plan_status": plan_status.value,
		},
	)

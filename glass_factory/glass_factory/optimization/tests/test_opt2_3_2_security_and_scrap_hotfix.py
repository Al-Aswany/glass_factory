"""OPT-2.3.2 pre-merge hotfix tests:
- M01: Eliminate all cost/valuation leaks from ``plan_payload_json`` (permlevel=0)
- M01 patch: Idempotent sanitization of legacy ``Glass Cutting Plan`` payloads
- A1a: OPT-2 scrap rounding to stock precision & ``transfer_qty`` reconciliation
- A1a patch: Idempotent reconciliation of submitted Cutting Jobs against ``transfer_qty``
"""

from __future__ import annotations

import copy
import datetime
import importlib
import json
import sys
import types
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from glass_factory.glass_factory.optimization.config import OptimizationSettings
from glass_factory.glass_factory.optimization.input_builder import build_optimization_inputs
from glass_factory.glass_factory.optimization.lifecycle import (
	compute_plan_digest,
	deserialize_plan_groups,
)
from glass_factory.glass_factory.optimization.models import (
	FORBIDDEN_COST_KEY_SUBSTRINGS,
	CuttingConstraints,
	MaterialSpec,
	OptimizationStatus,
	PieceInput,
	ProviderType,
	SheetInput,
	sanitize_plan_payload,
)
from glass_factory.glass_factory.optimization.print_renderer import (
	render_cut_map_pack_html,
	render_piece_labels_html,
)
from glass_factory.glass_factory.optimization.providers.packingsolver_provider import (
	PackingSolverProvider,
)
from glass_factory.glass_factory.optimization.registry import ProviderRegistry
from glass_factory.glass_factory.optimization.runner import execute_multi_group_inputs
from glass_factory.glass_factory.optimization.svg_renderer import render_plan_sheets_html
from glass_factory.glass_factory.optimization.validator import validate_multi_group_results
from glass_factory.patches.v0_0.reconcile_posted_scrap_transfer_qty import (
	reconcile_posted_scrap_records,
)
from glass_factory.patches.v0_0.sanitize_cutting_plan_payloads import (
	sanitize_cutting_plan_records,
)

CLEAR_8 = MaterialSpec("CLEAR", 8.0)
SENTINEL_COST = 83258.01
SENTINEL_NOTE = "SECRET-SENTINEL-VALUATION-NOTE-99123"


def _find_forbidden_keys(obj: object, path: str = "") -> list[tuple[str, str]]:
	hits: list[tuple[str, str]] = []
	if isinstance(obj, dict):
		for k, v in obj.items():
			p = f"{path}.{k}" if path else str(k)
			kl = str(k).lower()
			for sub in FORBIDDEN_COST_KEY_SUBSTRINGS:
				if sub in kl:
					hits.append((p, sub))
					break
			hits.extend(_find_forbidden_keys(v, p))
	elif isinstance(obj, list):
		for idx, item in enumerate(obj):
			hits.extend(_find_forbidden_keys(item, f"{path}[{idx}]"))
	return hits


def _make_fake_frappe(monkeypatch, *, precision: int = 3):
	class _FakeDict(dict):
		def __getattr__(self, k):
			return self.get(k)

		def __setattr__(self, k, v):
			self[k] = v

	class _FakeSE:
		def __init__(self):
			self.items: list[_FakeDict] = []
			self.additional_costs: list[_FakeDict] = []

		def append(self, field, row):
			target = getattr(self, field, None)
			if target is None:
				target = []
				setattr(self, field, target)
			target.append(_FakeDict(row))

		def set(self, field, val):
			setattr(self, field, list(val) if isinstance(val, list) else val)

		def get(self, field, default=None):
			return getattr(self, field, default)

	fake_frappe = types.ModuleType("frappe")
	fake_frappe.ValidationError = type("ValidationError", (Exception,), {})
	fake_frappe.PermissionError = type("PermissionError", (Exception,), {})
	fake_frappe._ = lambda s: s
	fake_frappe._dict = _FakeDict
	fake_frappe.throw = lambda msg, exc=None: (_ for _ in ()).throw((exc or fake_frappe.ValidationError)(msg))
	fake_frappe.whitelist = lambda fn=None, **kw: fn if fn is not None else (lambda f: f)
	fake_frappe.validate_and_sanitize_search_inputs = lambda fn: fn
	fake_frappe.has_permission = lambda *a, **kw: True
	fake_frappe.session = types.SimpleNamespace(user="Administrator")
	fake_frappe.get_precision = lambda *a, **kw: precision
	fake_frappe.new_doc = lambda dt: _FakeSE()
	fake_frappe.get_cached_value = lambda *a, **kw: "TZS"
	fake_frappe.db = types.SimpleNamespace(
		exists=lambda *a, **kw: False,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		set_value=lambda *a, **kw: None,
	)

	fake_utils = types.ModuleType("frappe.utils")
	fake_utils.cint = lambda v: int(v or 0)
	fake_utils.flt = lambda v, prec=None: round(float(v or 0), prec) if prec is not None else float(v or 0)
	fake_utils.nowdate = lambda: "2026-12-29"
	fake_utils.nowtime = lambda: "12:00:00"
	fake_utils.today = lambda: "2026-12-29"
	fake_utils.now_datetime = lambda: datetime.datetime(2026, 12, 29, 12, 0, 0)
	fake_utils.getdate = lambda v: v if isinstance(v, datetime.date) else datetime.date.fromisoformat(str(v)[:10])
	fake_utils.get_time = lambda v: v if isinstance(v, datetime.time) else datetime.time.fromisoformat(str(v))
	fake_utils.add_to_date = lambda dt, **kw: dt

	class _FakeCol:
		def __init__(self, name):
			self.name = name

		def __eq__(self, other):
			return self

		def __ne__(self, other):
			return self

		def __lt__(self, other):
			return self

		def isin(self, values):
			return self

		def as_(self, alias):
			return self

	class _FakeTable:
		def __getattr__(self, name):
			return _FakeCol(name)

	class _FakeQuery:
		def __init__(self, rows):
			self._rows = rows

		def select(self, *a):
			return self

		def where(self, *a):
			return self

		def inner_join(self, *a):
			return self

		def on(self, *a):
			return self

		def orderby(self, *a, **kw):
			return self

		def run(self, as_dict=False):
			return list(self._rows)

	fake_qb_mod = types.ModuleType("frappe.query_builder")
	fake_qb_mod.DocType = lambda name: _FakeTable()
	fake_qb_mod.Order = types.SimpleNamespace(asc="ASC", desc="DESC")
	fake_frappe.qb = types.SimpleNamespace(
		from_=lambda tbl: _FakeQuery([]),
		desc="DESC",
		asc="ASC",
	)

	fake_erpnext = types.ModuleType("erpnext")
	fake_erpnext_stock = types.ModuleType("erpnext.stock")
	fake_erpnext_utils = types.ModuleType("erpnext.stock.utils")
	fake_erpnext_utils.get_incoming_rate = lambda args, **kw: 0.0
	fake_erpnext_batch_pkg = types.ModuleType("erpnext.stock.doctype.batch")
	fake_erpnext_batch = types.ModuleType("erpnext.stock.doctype.batch.batch")
	fake_erpnext_batch.get_batch_qty = lambda **kw: 0.0

	fake_doc_mod = types.ModuleType("frappe.model.document")
	fake_doc_mod.Document = type("Document", (), {})

	for name, mod in {
		"frappe": fake_frappe,
		"frappe.utils": fake_utils,
		"frappe.query_builder": fake_qb_mod,
		"frappe.model": types.ModuleType("frappe.model"),
		"frappe.model.document": fake_doc_mod,
		"erpnext": fake_erpnext,
		"erpnext.stock": fake_erpnext_stock,
		"erpnext.stock.utils": fake_erpnext_utils,
		"erpnext.stock.doctype": types.ModuleType("erpnext.stock.doctype"),
		"erpnext.stock.doctype.batch": fake_erpnext_batch_pkg,
		"erpnext.stock.doctype.batch.batch": fake_erpnext_batch,
	}.items():
		monkeypatch.setitem(sys.modules, name, mod)

	return fake_frappe, _FakeSE, _FakeDict, _FakeQuery


# ---------------------------------------------------------------------------
# Fix 1 (M01): Real PackingSolver cost-leak elimination & renderer compatibility
# ---------------------------------------------------------------------------


class TestM01PlanPayloadCostStripping:
	def test_real_packingsolver_payload_strips_all_cost_keys_and_values(self):
		opt_in = build_optimization_inputs(
			job_reference="GF-CUT-SEC-001",
			company="EAGLE MANUFACTURING LIMITED",
			provider="PackingSolver",
			sheets=[
				SheetInput(
					sheet_id="SHEET-001",
					item_code="GLS-CLEAR-8MM-3201X2601",
					material=CLEAR_8,
					width_mm=3201.0,
					height_mm=2601.0,
					available_qty=1,
					source_type="Raw Sheet",
					warehouse="Glass Raw Stock - EML",
					batch_no="Glass-8mm00001",
					material_cost=SENTINEL_COST,
					valuation_rate=SENTINEL_COST,
					valuation_currency="TZS",
					valuation_source="batch_incoming_rate",
					valuation_is_estimate=False,
					cost_basis="valuation",
				)
			],
			pieces=[
				PieceInput(
					piece_id="P1",
					width_mm=1200.0,
					height_mm=800.0,
					qty=4,
					material=CLEAR_8,
					cutting_job_row_ref="ROW-1",
					sales_order="SAL-ORD-SEC-001",
					sales_order_item="SOI-1",
					item_code="GLS-CLEAR-8MM-1200X800-POL-HOL02-TMP",
					cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
					deterministic_unit_ids=("U1", "U2", "U3", "U4"),
				)
			],
			constraints=CuttingConstraints(
				kerf_mm=3.0,
				edge_trim_mm=10.0,
				guillotine_stages=3,
				allow_rotation=True,
				cut_type="Exact",
				time_limit_sec=2.0,
			),
		)
		opt_in = [
			replace(
				opt_in[0],
				cost_basis="valuation",
				cost_basis_notes=SENTINEL_NOTE,
				remnant_preference_mode="valuation_tie_break",
				remnant_preference_weight=0.05,
			)
		]
		reg = ProviderRegistry()
		reg.register(PackingSolverProvider())
		settings = OptimizationSettings(
			enable_builtin_optimization=True,
			default_optimization_provider=ProviderType.PACKINGSOLVER.value,
			allow_provider_override=True,
			optimization_time_limit_sec=5.0,
		)
		multi = execute_multi_group_inputs(
			request_id="REQ-SEC-001",
			cutting_job="GF-CUT-SEC-001",
			company="EAGLE MANUFACTURING LIMITED",
			provider_name="PackingSolver",
			opt_inputs=opt_in,
			input_fingerprint="fp-sec-001",
			settings=settings,
			registry=reg,
		)
		assert multi.status == OptimizationStatus.VALID_COMPLETE
		assert multi.shop_floor_ready is True

		# Confirm raw PackingSolver result actually had financial metadata before stripping.
		raw_meta_with_costs = multi.groups[0].result.raw_solver_metadata
		assert "packingsolver_output" in raw_meta_with_costs
		assert "BinCost" in json.dumps(raw_meta_with_costs)

		# Cost-stripped payload (written to permlevel=0 plan_payload_json)
		stripped = sanitize_plan_payload(multi.to_dict(include_costs=False))
		raw_json = json.dumps(stripped, allow_nan=False)

		# Zero forbidden keys anywhere in the serialized tree
		forbidden_hits = _find_forbidden_keys(stripped)
		assert forbidden_hits == [], f"Forbidden cost keys leaked: {forbidden_hits}"

		# Explicit sentinel substrings and solver raw payload must be completely absent
		assert str(SENTINEL_COST) not in raw_json
		assert "83258" not in raw_json
		assert SENTINEL_NOTE not in raw_json
		assert "packingsolver_output" not in raw_json

		# Idempotent: sanitizing an already sanitized payload produces identical dict
		assert sanitize_plan_payload(stripped) == stripped

		# Safe non-financial solver telemetry is preserved
		safe_meta = stripped["groups"][0]["result"]["raw_solver_metadata"]
		assert safe_meta["objective"] == "VariableSizedBinPacking"
		assert safe_meta["cut_type"] == "Exact"
		assert safe_meta["is_proven_optimal"] is True
		assert isinstance(safe_meta["solver_time_sec"], float)

		# permlevel=1 representation (include_costs=True) still preserves full valuation evidence
		full_input = multi.groups[0].opt_input.to_dict(include_costs=True)
		assert full_input["cost_basis"] == "valuation"
		assert full_input["cost_basis_notes"] == SENTINEL_NOTE
		assert full_input["sheets"][0]["material_cost"] == SENTINEL_COST
		assert full_input["sheets"][0]["valuation_rate"] == SENTINEL_COST
		assert full_input["sheets"][0]["valuation_currency"] == "TZS"

		# Revalidation from cost-stripped payload still succeeds completely
		inputs_rt, results_rt = deserialize_plan_groups(stripped)
		val = validate_multi_group_results(inputs_rt, results_rt)
		assert val["shop_floor_ready"] is True

		# Workshop renderers & Layout Visualizer HTML render cleanly with zero cost leaks
		lv_html, lv_rows = render_plan_sheets_html(stripped, title="GF-CUT-SEC-001", revision_number=1)
		cm_html = render_cut_map_pack_html(
			job_name="GF-CUT-SEC-001",
			revision_number=1,
			plan_name="GF-CPLAN-SEC-001",
			plan_payload=stripped,
		)
		lb_html = render_piece_labels_html(
			job_name="GF-CUT-SEC-001",
			revision_number=1,
			plan_name="GF-CPLAN-SEC-001",
			plan_payload=stripped,
			include_qr_if_available=False,
		)
		assert len(lv_rows) == 4
		for rendered in (lv_html, cm_html, lb_html):
			assert "83258" not in rendered
			assert SENTINEL_NOTE not in rendered

	def test_sanitize_cutting_plan_payloads_patch_is_idempotent_and_preserves_tamper_detection(self):
		legacy_payload = {
			"request_id": "OPT-LEGACY",
			"cutting_job": "GF-CUT-2026-00006",
			"provider": "PackingSolver",
			"groups": [
				{
					"group_index": 0,
					"material_key": "CLEAR-8MM",
					"input": {
						"cost_basis": "valuation",
						"cost_basis_notes": "Using batch-specific ERPNext valuation in TZS.",
						"remnant_preference_weight": 0.1,
						"sheets": [
							{
								"sheet_id": "SHEET-001",
								"item_code": "GLS-CLEAR-8MM-3201X2601",
								"cost_basis": "valuation",
								"material_cost": 83258.01,
							}
						],
						"pieces": [{"piece_id": "P1", "width_mm": 1200.0, "height_mm": 800.0, "qty": 4}],
					},
					"result": {
						"used_sheets": [
							{
								"sheet_instance_id": "SHEET-001#1",
								"cost_basis": "valuation",
								"material_cost": 83258.01,
							}
						],
						"raw_solver_metadata": {
							"objective": "VariableSizedBinPacking",
							"cut_type": "Exact",
							"cost_basis": "valuation",
							"weight_modes": ["valuation"],
							"is_proven_optimal": True,
							"solver_time_sec": 0.002189,
							"packingsolver_output": {
								"KnapsackBound": float("inf"),
								"VariableSizedBinPackingBound": 83258.01,
								"Solution": {
									"BinCost": 83258.01,
									"CuttingCost": 0,
									"ItemProfit": 3840000.0,
									"NetCost": 83258.01,
									"SecondLeftoverValue": 3784725,
									"TotalLeftoverValue": 0.0,
								},
							},
						},
					},
				}
			],
		}
		valid_digest = compute_plan_digest(legacy_payload)
		tampered_payload = copy.deepcopy(legacy_payload)
		store = {
			"GF-CPLAN-VALID": {
				"name": "GF-CPLAN-VALID",
				"plan_payload_json": json.dumps(legacy_payload),
				"plan_digest": valid_digest,
				"cost_valuation_json": '{"keep":"me"}',
				"cost_basis_notes": "Using batch-specific ERPNext valuation in TZS.",
			},
			"GF-CPLAN-TAMPERED": {
				"name": "GF-CPLAN-TAMPERED",
				"plan_payload_json": json.dumps(tampered_payload),
				"plan_digest": "0" * 64,
			},
			"GF-CPLAN-EMPTY": {"name": "GF-CPLAN-EMPTY", "plan_payload_json": "", "plan_digest": ""},
			"GF-CPLAN-BADJSON": {"name": "GF-CPLAN-BADJSON", "plan_payload_json": "{bad", "plan_digest": ""},
		}
		writes: list[tuple[str, dict]] = []

		def _update(name: str, updates: dict):
			writes.append((name, updates))
			store[name].update(updates)

		out1 = sanitize_cutting_plan_records(get_plans=lambda: list(store.values()), update_plan=_update)
		assert out1 == {
			"GF-CPLAN-VALID": "sanitized",
			"GF-CPLAN-TAMPERED": "sanitized",
			"GF-CPLAN-EMPTY": "skipped_empty",
			"GF-CPLAN-BADJSON": "skipped_invalid_json",
		}

		# Valid plan: payload sanitized, digest updated to match sanitized payload, permlevel=1 intact
		cleaned_valid = json.loads(store["GF-CPLAN-VALID"]["plan_payload_json"])
		assert _find_forbidden_keys(cleaned_valid) == []
		assert "83258" not in store["GF-CPLAN-VALID"]["plan_payload_json"]
		assert "packingsolver_output" not in store["GF-CPLAN-VALID"]["plan_payload_json"]
		assert store["GF-CPLAN-VALID"]["plan_digest"] == compute_plan_digest(cleaned_valid)
		assert store["GF-CPLAN-VALID"]["cost_valuation_json"] == '{"keep":"me"}'
		assert store["GF-CPLAN-VALID"]["cost_basis_notes"] == "Using batch-specific ERPNext valuation in TZS."
		assert cleaned_valid["groups"][0]["result"]["raw_solver_metadata"] == {
			"objective": "VariableSizedBinPacking",
			"cut_type": "Exact",
			"is_proven_optimal": True,
			"solver_time_sec": 0.002189,
		}

		# Tampered plan: payload sanitized, mismatched digest MUST remain invalid!
		assert "83258" not in store["GF-CPLAN-TAMPERED"]["plan_payload_json"]
		assert store["GF-CPLAN-TAMPERED"]["plan_digest"] == "0" * 64

		# Second run is completely idempotent (zero writes)
		writes.clear()
		out2 = sanitize_cutting_plan_records(get_plans=lambda: list(store.values()), update_plan=_update)
		assert out2["GF-CPLAN-VALID"] == "already_clean"
		assert out2["GF-CPLAN-TAMPERED"] == "already_clean"
		assert writes == []


# ---------------------------------------------------------------------------
# Fix 2 (A1a): OPT-2 scrap rounding & transfer_qty reconciliation
# ---------------------------------------------------------------------------


class TestOpt2ScrapRoundingAndReconciliation:
	def test_append_optimization_outputs_rounds_scrap_and_skips_zero(self, monkeypatch):
		fake_frappe, fake_se_cls, fake_dict, _ = _make_fake_frappe(monkeypatch, precision=3)
		import glass_factory.glass_factory.stock_posting as sp_mod

		importlib.reload(sp_mod)
		monkeypatch.setattr(sp_mod, "frappe", fake_frappe)
		monkeypatch.setattr(sp_mod, "get_scrap_item", lambda: "Glass Scrap")
		monkeypatch.setattr(sp_mod, "_stock_uom", lambda item: "Square Meter")
		settings = fake_dict(scrap_warehouse="Glass Scrap - EML", remnants_warehouse="Glass Remnants - EML")

		se = fake_se_cls()
		cj = fake_dict(
			name="GF-CUT-2026-00006",
			source_sheets=[fake_dict(item_code="GLS-CLEAR-8MM-3201X2601")],
			optimization_remnants=[],
			optimization_waste_area_m2=0.144401,
		)
		sp_mod._append_optimization_outputs(se, cj, settings)
		assert len(se.items) == 1
		assert se.items[0].item_code == "Glass Scrap"
		assert se.items[0].qty == 0.144
		assert se.items[0].transfer_qty == 0.144

		# Tiny waste (0.0004 m²) rounds to 0.0 -> skip row (matches manual branch)
		se_zero = fake_se_cls()
		cj_tiny = fake_dict(
			name="GF-CUT-TINY",
			source_sheets=[fake_dict(item_code="GLS-CLEAR-8MM-3201X2601")],
			optimization_remnants=[],
			optimization_waste_area_m2=0.0004,
		)
		sp_mod._append_optimization_outputs(se_zero, cj_tiny, settings)
		assert se_zero.items == []

	def test_build_cutting_repack_syncs_posted_scrap_from_transfer_qty(self, monkeypatch):
		fake_frappe, _fake_se_cls, fake_dict, _ = _make_fake_frappe(monkeypatch, precision=3)
		import glass_factory.glass_factory.stock_posting as sp_mod

		importlib.reload(sp_mod)
		monkeypatch.setattr(sp_mod, "frappe", fake_frappe)
		monkeypatch.setattr(
			sp_mod,
			"_settings",
			lambda: fake_dict(
				raw_warehouse="Glass Raw Stock - EML",
				cut_wip_warehouse="Glass Cut WIP - EML",
				remnants_warehouse="Glass Remnants - EML",
				scrap_warehouse="Glass Scrap - EML",
			),
		)
		monkeypatch.setattr(sp_mod, "_company_from_job", lambda job: "EAGLE MANUFACTURING LIMITED")
		monkeypatch.setattr(sp_mod, "_stock_uom", lambda item: "Square Meter" if item == "Glass Scrap" else "Nos")
		monkeypatch.setattr(sp_mod, "item_role", lambda item: "Cut WIP" if item.endswith("-CUT") else "Raw Sheet")
		monkeypatch.setattr(sp_mod, "ensure_output_batch", lambda *a, **kw: "B-OUT")
		monkeypatch.setattr(sp_mod, "batch_row_fields", lambda item, batch: {"batch_no": batch} if batch else {})
		monkeypatch.setattr(sp_mod, "ensure_remnant_item", lambda item, length, width: f"{item}-{int(length)}X{int(width)}-REM")
		monkeypatch.setattr(sp_mod, "get_scrap_item", lambda: "Glass Scrap")
		monkeypatch.setattr(sp_mod, "_allocate_cutting_repack_rates", lambda se, cj: None)

		recorded_db_set: list[dict] = []
		cj = fake_dict(
			name="GF-CUT-2026-00006",
			docstatus=1,
			optimization_status="Imported",
			optimization_waste_area_m2=0.144401,
			optimization_used_sheets=[fake_dict(sheet_id="SHEET-001", used_qty=1)],
			optimization_remnants=[
				fake_dict(name="r1", source_sheet_id="SHEET-001", length_mm=1575, width_mm=2403, qty=1),
				fake_dict(name="r2", source_sheet_id="SHEET-001", length_mm=3181, width_mm=175, qty=1),
			],
			source_sheets=[
				fake_dict(
					idx=1,
					item_code="GLS-CLEAR-8MM-3201X2601",
					warehouse="Glass Raw Stock - EML",
					source_role="Raw Sheet",
					batch_no="Glass-8mm00001",
					length_mm=3201.0,
					width_mm=2601.0,
					qty_consumed=1.0,
				)
			],
			pieces=[
				fake_dict(
					idx=1,
					cut_wip_item="GLS-CLEAR-8MM-1200X800-CUT",
					length_mm=1200.0,
					width_mm=800.0,
					qty_required=4.0,
					qty_assigned=4.0,
					qty_cut=4.0,
				)
			],
		)
		cj.meta = MagicMock()
		cj.meta.has_field.return_value = True
		cj.db_set = lambda data, update_modified=False: recorded_db_set.append(dict(data))

		se = sp_mod.build_cutting_repack(cj)
		scrap_row = next(r for r in se.items if r.gf_source_item_role == "Scrap")
		assert scrap_row.qty == 0.144
		assert scrap_row.transfer_qty == 0.144
		assert len(recorded_db_set) == 1
		assert recorded_db_set[0]["calculated_waste_area_m2"] == 0.144401
		assert recorded_db_set[0]["posted_scrap_area_m2"] == 0.144
		assert recorded_db_set[0]["area_reconciliation_diff_m2"] == 0.000401

		# Divergent qty vs transfer_qty: sync MUST prefer transfer_qty (0.144), not qty (0.144401)
		recorded_db_set.clear()

		def _fake_divergent(se_obj, cj_obj, st):
			se_obj.append("items", {
				"item_code": "Glass Scrap",
				"t_warehouse": "Glass Scrap - EML",
				"qty": 0.144401,
				"transfer_qty": 0.144,
				"gf_source_item_role": "Scrap",
			})

		monkeypatch.setattr(sp_mod, "_append_optimization_outputs", _fake_divergent)
		sp_mod.build_cutting_repack(cj)
		assert recorded_db_set[0]["posted_scrap_area_m2"] == 0.144
		assert recorded_db_set[0]["area_reconciliation_diff_m2"] == 0.000401

		# Missing transfer_qty (None): sync falls back cleanly to qty (0.412)
		recorded_db_set.clear()

		def _fake_no_transfer_qty(se_obj, cj_obj, st):
			se_obj.append("items", {
				"item_code": "Glass Scrap",
				"t_warehouse": "Glass Scrap - EML",
				"qty": 0.412,
				"transfer_qty": None,
				"gf_source_item_role": "Scrap",
			})

		monkeypatch.setattr(sp_mod, "_append_optimization_outputs", _fake_no_transfer_qty)
		sp_mod.build_cutting_repack(cj)
		assert recorded_db_set[0]["posted_scrap_area_m2"] == 0.412

		# Explicit zero transfer_qty (OPT-2.5 Section 11.4): MUST preserve 0.0 (never fallback to qty)
		recorded_db_set.clear()

		def _fake_explicit_zero_transfer_qty(se_obj, cj_obj, st):
			se_obj.append("items", {
				"item_code": "Glass Scrap",
				"t_warehouse": "Glass Scrap - EML",
				"qty": 0.412,
				"transfer_qty": 0.0,
				"gf_source_item_role": "Scrap",
			})

		monkeypatch.setattr(sp_mod, "_append_optimization_outputs", _fake_explicit_zero_transfer_qty)
		sp_mod.build_cutting_repack(cj)
		assert recorded_db_set[0]["posted_scrap_area_m2"] == 0.0

	def test_yield_report_and_historical_reconciliation_use_transfer_qty_for_opt2_and_manual(self, monkeypatch):
		fake_frappe, _fake_se_cls, _fake_dict, fake_query_cls = _make_fake_frappe(monkeypatch, precision=3)
		jobs = [
			{
				"name": "GF-CUT-2026-00006",
				"company": "EAGLE MANUFACTURING LIMITED",
				"status": "Processing Started",
				"docstatus": 1,
				"linked_stock_entry": "MAT-STE-2026-00018",
				"optimization_status": "Imported",
				"optimization_waste_area_m2": 0.144401,
				"creation": "2026-12-29",
			},
			{
				"name": "GF-CUT-2026-00005",
				"company": "EAGLE MANUFACTURING LIMITED",
				"status": "Processing Started",
				"docstatus": 1,
				"linked_stock_entry": "MAT-STE-2026-00016",
				"optimization_status": "Not Exported",
				"optimization_waste_area_m2": 0.0,
				"creation": "2026-12-27",
			},
		]
		fake_frappe.qb.from_ = lambda tbl: fake_query_cls(jobs)
		fake_frappe.get_all = lambda *a, **kw: [
			{"name": "MAT-STE-2026-00018", "docstatus": 1},
			{"name": "MAT-STE-2026-00016", "docstatus": 1},
		]

		import glass_factory.glass_factory.cutting_area as ca_mod
		import glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report.glass_cutting_yield_and_waste_report as rep_mod

		importlib.reload(ca_mod)
		importlib.reload(rep_mod)
		monkeypatch.setattr(rep_mod, "frappe", fake_frappe)
		monkeypatch.setattr(rep_mod, "apply_company_permission_filter", lambda q, *a: q)
		monkeypatch.setattr(rep_mod, "apply_creation_date_filter", lambda q, *a: q)
		monkeypatch.setattr(rep_mod, "_wip_warehouse", lambda: "Glass Cut WIP - EML")
		monkeypatch.setattr(
			rep_mod,
			"_source_sheets_by_job",
			lambda names: {
				"GF-CUT-2026-00006": [{"item_code": "GLS-CLEAR-8MM-3201X2601", "warehouse": "Glass Raw Stock - EML", "length_mm": 3201, "width_mm": 2601, "qty_consumed": 1}],
				"GF-CUT-2026-00005": [{"item_code": "GLS-CLEAR-8MM-3201X2601", "warehouse": "Glass Raw Stock - EML", "length_mm": 3201, "width_mm": 2601, "qty_consumed": 1}],
			},
		)
		monkeypatch.setattr(
			rep_mod,
			"_pieces_by_job",
			lambda names: {
				"GF-CUT-2026-00006": [{"length_mm": 1200, "width_mm": 800, "qty_cut": 4}],
				"GF-CUT-2026-00005": [{"length_mm": 3000, "width_mm": 2000, "qty_cut": 1}],
			},
		)
		monkeypatch.setattr(
			rep_mod,
			"_opt_used_sheets_by_job",
			lambda names: {"GF-CUT-2026-00006": [{"sheet_id": "SHEET-001", "used_qty": 1}]},
		)
		monkeypatch.setattr(rep_mod, "_opt_placed_pieces_by_job", lambda names: {})
		monkeypatch.setattr(rep_mod, "_opt_remnants_by_job", lambda names: {})
		se_details_map = {
			"GF-CUT-2026-00006": [
				{"item_code": "GLS-CLEAR-8MM-3201X2601", "qty": 1.0, "transfer_qty": 1.0, "basic_amount": 83258.01, "s_warehouse": "Glass Raw Stock - EML", "t_warehouse": "", "gf_source_item_role": "Raw Sheet"},
				{"item_code": "GLS-CLEAR-8MM-1575X2403-REM", "qty": 1.0, "transfer_qty": 1.0, "t_warehouse": "Glass Remnants - EML", "gf_source_item_role": "Remnant"},
				{"item_code": "GLS-CLEAR-8MM-3181X175-REM", "qty": 1.0, "transfer_qty": 1.0, "t_warehouse": "Glass Remnants - EML", "gf_source_item_role": "Remnant"},
				# Live MAT-STE-2026-00018 shape: unrounded qty=0.144401 vs stock-rounded transfer_qty=0.144
				{"item_code": "Glass Scrap", "qty": 0.144401, "transfer_qty": 0.144, "t_warehouse": "Glass Scrap - EML", "gf_source_item_role": "Scrap"},
			],
			"GF-CUT-2026-00005": [
				{"item_code": "GLS-CLEAR-8MM-3201X2601", "qty": 1.0, "transfer_qty": 1.0, "basic_amount": 83258.01, "s_warehouse": "Glass Raw Stock - EML", "t_warehouse": "", "gf_source_item_role": "Raw Sheet"},
				{"item_code": "GLS-CLEAR-8MM-3201X598-REM", "qty": 1.0, "transfer_qty": 1.0, "t_warehouse": "Glass Remnants - EML", "gf_source_item_role": "Remnant"},
				{"item_code": "Glass Scrap", "qty": 0.412, "transfer_qty": 0.412, "t_warehouse": "Glass Scrap - EML", "gf_source_item_role": "Scrap"},
			],
		}
		monkeypatch.setattr(rep_mod, "_submitted_cutting_se_details", lambda names: se_details_map)

		rows = rep_mod._data({"company": "EAGLE MANUFACTURING LIMITED"}, show_costs=True)
		by_job = {r["cutting_job"]: r for r in rows}

		# GF-CUT-2026-00006 reconciles against transfer_qty=0.144 -> +0.000401 (OK Stock Rounding)
		r6 = by_job["GF-CUT-2026-00006"]
		assert r6["waste_area_m2"] == 0.144401
		assert r6["posted_scrap_m2"] == 0.144
		assert r6["reconciliation_diff_m2"] == 0.000401
		assert r6["area_balance_status"] == "OK (Stock Rounding)"

		# Historical baseline GF-CUT-2026-00005 remains 100% unchanged
		r5 = by_job["GF-CUT-2026-00005"]
		assert r5["waste_area_m2"] == 0.411603
		assert r5["posted_scrap_m2"] == 0.412
		assert r5["reconciliation_diff_m2"] == -0.000397
		assert r5["area_balance_status"] == "OK (Stock Rounding)"

		# Historical reconciliation helper matches report identically (including qty fallback when transfer_qty is unset)
		bal6 = ca_mod.compute_historical_cutting_job_area_balance(
			{
				**jobs[0],
				"source_sheets": [{"item_code": "GLS-CLEAR-8MM-3201X2601", "length_mm": 3201, "width_mm": 2601, "qty_consumed": 1}],
				"pieces": [{"length_mm": 1200, "width_mm": 800, "qty_cut": 4}],
				"optimization_used_sheets": [{"sheet_id": "SHEET-001", "used_qty": 1}],
			},
			se_details=se_details_map["GF-CUT-2026-00006"],
		)
		assert bal6["posted_scrap_area_m2"] == 0.144
		assert bal6["area_reconciliation_diff_m2"] == 0.000401
		assert bal6["area_balance_status"] == "OK (Stock Rounding)"

		# Legacy/mocked row without transfer_qty falls back cleanly to qty
		bal_fallback = ca_mod.compute_historical_cutting_job_area_balance(
			{
				**jobs[1],
				"source_sheets": [{"item_code": "GLS-CLEAR-8MM-3201X2601", "length_mm": 3201, "width_mm": 2601, "qty_consumed": 1}],
				"pieces": [{"length_mm": 3000, "width_mm": 2000, "qty_cut": 1}],
			},
			se_details=[
				{"item_code": "GLS-CLEAR-8MM-3201X598-REM", "qty": 1.0, "t_warehouse": "Glass Remnants - EML", "gf_source_item_role": "Remnant"},
				{"item_code": "Glass Scrap", "qty": 0.412, "t_warehouse": "Glass Scrap - EML", "gf_source_item_role": "Scrap"},
			],
		)
		assert bal_fallback["posted_scrap_area_m2"] == 0.412
		assert bal_fallback["area_reconciliation_diff_m2"] == -0.000397

	def test_reconcile_posted_scrap_transfer_qty_patch_is_idempotent(self):
		jobs = {
			"GF-CUT-2026-00006": {
				"name": "GF-CUT-2026-00006",
				"calculated_waste_area_m2": 0.144401,
				"posted_scrap_area_m2": 0.144401,
				"area_reconciliation_diff_m2": 0.0,
			},
			"GF-CUT-2026-00005": {
				"name": "GF-CUT-2026-00005",
				"calculated_waste_area_m2": 0.411603,
				"posted_scrap_area_m2": 0.412,
				"area_reconciliation_diff_m2": -0.000397,
			},
			"GF-CUT-NO-SE": {
				"name": "GF-CUT-NO-SE",
				"calculated_waste_area_m2": 0.5,
				"posted_scrap_area_m2": 0.0,
				"area_reconciliation_diff_m2": 0.0,
			},
		}
		se_map = {
			"GF-CUT-2026-00006": [
				{"item_code": "Glass Scrap", "qty": 0.144401, "transfer_qty": 0.144, "t_warehouse": "Glass Scrap - EML", "gf_source_item_role": "Scrap"}
			],
			"GF-CUT-2026-00005": [
				{"item_code": "Glass Scrap", "qty": 0.412, "transfer_qty": 0.412, "t_warehouse": "Glass Scrap - EML", "gf_source_item_role": "Scrap"}
			],
			"GF-CUT-NO-SE": None,
		}
		updates_seen: list[tuple[str, dict]] = []

		def _update(name: str, data: dict):
			updates_seen.append((name, data))
			jobs[name].update(data)

		out1 = reconcile_posted_scrap_records(
			get_jobs=lambda: list(jobs.values()),
			get_se_details=se_map.get,
			update_job=_update,
		)
		assert out1 == {
			"GF-CUT-2026-00006": "updated",
			"GF-CUT-2026-00005": "already_reconciled",
			"GF-CUT-NO-SE": "skipped_no_se",
		}
		assert jobs["GF-CUT-2026-00006"]["posted_scrap_area_m2"] == 0.144
		assert jobs["GF-CUT-2026-00006"]["area_reconciliation_diff_m2"] == 0.000401
		assert len(updates_seen) == 1

		# Second run is completely idempotent
		updates_seen.clear()
		out2 = reconcile_posted_scrap_records(
			get_jobs=lambda: list(jobs.values()),
			get_se_details=se_map.get,
			update_job=_update,
		)
		assert out2["GF-CUT-2026-00006"] == "already_reconciled"
		assert out2["GF-CUT-2026-00005"] == "already_reconciled"
		assert updates_seen == []

"""OPT-2 Phase B tests: stock selection, material partitioning, conflicts, UOM, and valuation."""

from __future__ import annotations

from glass_factory.glass_factory.optimization.input_builder import (
	allocate_group_time_budgets,
	expand_piece_unit_ids,
)
from glass_factory.glass_factory.optimization.models import CuttingConstraints, MaterialSpec
from glass_factory.glass_factory.optimization.stock_selector import (
	build_authoritative_inputs,
	determine_group_cost_basis,
	suggest_available_sources,
	validate_selected_sources,
)


class FakeStockBackend:
	def __init__(
		self,
		*,
		company: str = "Eagle Glass",
		currency: str = "EGP",
		items: dict | None = None,
		batches: dict | None = None,
		batch_qty: dict | None = None,
		incoming_rates: dict | None = None,
		bin_rates: dict | None = None,
		commitments: list | None = None,
		warehouses: dict | None = None,
		wh_companies: dict | None = None,
		readable_jobs: set | None = None,
		view_costs: bool = True,
		denied_warehouses: set | None = None,
		denied_items: set | None = None,
		today_str: str = "2026-12-28",
	):
		self.company = company
		self.currency = currency
		self.items = items or {}
		self.batches = batches or {}
		self.batch_qty = batch_qty or {}
		self.incoming_rates = incoming_rates or {}
		self.bin_rates = bin_rates or {}
		self.commitments = commitments or []
		self.warehouses = warehouses or {"Raw Sheet": "Raw Glass - EG", "Remnant": "Glass Remnants - EG"}
		self.wh_companies = wh_companies or {
			"Raw Glass - EG": company,
			"Glass Remnants - EG": company,
		}
		self.readable_jobs = readable_jobs if readable_jobs is not None else set()
		self._view_costs = view_costs
		self.denied_warehouses = denied_warehouses or set()
		self.denied_items = denied_items or set()
		self._today = today_str

	def today(self) -> str:
		return self._today

	def get_company_currency(self, company: str) -> str:
		return self.currency if company == self.company else "USD"

	def get_configured_warehouses(self) -> dict[str, str]:
		return dict(self.warehouses)

	def get_warehouse_company(self, warehouse: str) -> str | None:
		return self.wh_companies.get(warehouse)

	def list_candidate_items(self, *, roles):
		return [
			info
			for info in self.items.values()
			if info.get("gf_glass_item_role") in roles
			and info.get("is_stock_item", 1)
			and info.get("has_batch_no", 1)
			and not info.get("disabled", 0)
		]

	def get_item_info(self, item_code: str):
		return self.items.get(item_code)

	def list_batches_in_warehouse(
		self,
		*,
		item_code: str,
		warehouse: str,
		posting_date=None,
		posting_time=None,
	):
		out = []
		for bname, info in self.batches.items():
			if info.get("item") != item_code:
				continue
			qty = self.batch_qty.get((item_code, warehouse, bname), 0.0)
			if qty > 0:
				out.append({**info, "name": bname, "batch_no": bname, "qty": qty})
		return out

	def get_batch_info(self, batch_no: str):
		info = self.batches.get(batch_no)
		return {**info, "name": batch_no} if info else None

	def get_batch_qty(
		self,
		*,
		item_code: str,
		warehouse: str,
		batch_no: str,
		posting_date=None,
		posting_time=None,
	) -> float:
		return float(self.batch_qty.get((item_code, warehouse, batch_no), 0.0))

	def get_stock_balance(
		self,
		*,
		item_code: str,
		warehouse: str,
		posting_date=None,
		posting_time=None,
	) -> float:
		return sum(v for (ic, wh, _b), v in self.batch_qty.items() if ic == item_code and wh == warehouse)

	def get_incoming_rate(
		self,
		*,
		item_code: str,
		warehouse: str,
		batch_no: str,
		company: str,
		posting_date=None,
		posting_time=None,
	):
		return self.incoming_rates.get((item_code, warehouse, batch_no))

	def get_bin_valuation_rate(self, *, item_code: str, warehouse: str):
		return self.bin_rates.get((item_code, warehouse))

	def get_existing_commitments(self, *, exclude_cutting_job=None, company=None):
		return [
			c for c in self.commitments if c.get("cutting_job") != exclude_cutting_job
		]

	def can_read_job(self, cutting_job: str) -> bool:
		return cutting_job in self.readable_jobs

	def can_view_costs(self) -> bool:
		return self._view_costs

	def has_warehouse_permission(self, warehouse: str) -> bool:
		return warehouse not in self.denied_warehouses

	def has_item_permission(self, item_code: str) -> bool:
		return item_code not in self.denied_items


def _base_fixture():
	items = {
		"GLS-CLEAR-8MM-3200X2600": {
			"item_code": "GLS-CLEAR-8MM-3200X2600",
			"gf_glass_item_role": "Raw Sheet",
			"gf_base_glass_type": "CLEAR",
			"gf_thickness_mm": 8.0,
			"gf_length_mm": 3200.0,
			"gf_width_mm": 2600.0,
			"stock_uom": "Nos",
			"is_stock_item": 1,
			"has_batch_no": 1,
			"disabled": 0,
		},
		"GLS-CLEAR-8MM-1800X1100-REM": {
			"item_code": "GLS-CLEAR-8MM-1800X1100-REM",
			"gf_glass_item_role": "Remnant",
			"gf_base_glass_type": "CLEAR",
			"gf_thickness_mm": 8.0,
			"gf_length_mm": 1800.0,
			"gf_width_mm": 1100.0,
			"stock_uom": "Nos",
			"is_stock_item": 1,
			"has_batch_no": 1,
			"disabled": 0,
		},
		"GLS-BRONZE-10MM-2440X1830": {
			"item_code": "GLS-BRONZE-10MM-2440X1830",
			"gf_glass_item_role": "Raw Sheet",
			"gf_base_glass_type": "BRONZE",
			"gf_thickness_mm": 10.0,
			"gf_length_mm": 2440.0,
			"gf_width_mm": 1830.0,
			"stock_uom": "Nos",
			"is_stock_item": 1,
			"has_batch_no": 1,
			"disabled": 0,
		},
	}
	batches = {
		"B-RAW-NEW": {"item": "GLS-CLEAR-8MM-3200X2600", "disabled": 0, "expiry_date": "2028-01-01"},
		"B-RAW-OLD": {"item": "GLS-CLEAR-8MM-3200X2600", "disabled": 0, "expiry_date": "2027-02-01"},
		"B-RAW-EXP": {"item": "GLS-CLEAR-8MM-3200X2600", "disabled": 0, "expiry_date": "2025-01-01"},
		"B-REM-01": {
			"item": "GLS-CLEAR-8MM-1800X1100-REM",
			"disabled": 0,
			"gf_length_mm": 1800.0,
			"gf_width_mm": 1100.0,
		},
		"B-BRZ-01": {"item": "GLS-BRONZE-10MM-2440X1830", "disabled": 0},
	}
	batch_qty = {
		("GLS-CLEAR-8MM-3200X2600", "Raw Glass - EG", "B-RAW-NEW"): 3.0,
		("GLS-CLEAR-8MM-3200X2600", "Raw Glass - EG", "B-RAW-OLD"): 2.0,
		("GLS-CLEAR-8MM-3200X2600", "Raw Glass - EG", "B-RAW-EXP"): 1.0,
		("GLS-CLEAR-8MM-1800X1100-REM", "Glass Remnants - EG", "B-REM-01"): 1.0,
		("GLS-BRONZE-10MM-2440X1830", "Raw Glass - EG", "B-BRZ-01"): 2.0,
	}
	return items, batches, batch_qty


def _draft_job(pieces=None, name="GF-CUT-2026-00001", company="Eagle Glass"):
	return {
		"name": name,
		"company": company,
		"docstatus": 0,
		"linked_stock_entry": None,
		"pieces": pieces or [
			{
				"name": "ROW-1",
				"sales_order": "SO-001",
				"sales_order_item": "SOI-001",
				"customer": "CUST-A",
				"customer_name": "Alpha Windows",
				"raw_sheet_item": "GLS-CLEAR-8MM-3200X2600",
				"cut_wip_item": "GLS-CLEAR-8MM-1200X800-CUT",
				"final_item": "GLS-CLEAR-8MM-1200X800",
				"glass_type": "CLEAR",
				"thickness_mm": 8.0,
				"length_mm": 1200.0,
				"width_mm": 800.0,
				"qty_required": 2,
				"qty_assigned": 2,
				"processing_flags": "POL",
			},
			{
				"name": "ROW-2",
				"sales_order": "SO-002",
				"sales_order_item": "SOI-002",
				"customer": "CUST-B",
				"customer_name": "Beta Facades",
				"raw_sheet_item": "GLS-CLEAR-8MM-3200X2600",
				"cut_wip_item": "GLS-CLEAR-8MM-1200X800-CUT",
				"final_item": "GLS-CLEAR-8MM-1200X800",
				"glass_type": "CLEAR",
				"thickness_mm": 8.0,
				"length_mm": 1200.0,
				"width_mm": 800.0,
				"qty_required": 2,
				"qty_assigned": 2,
				"processing_flags": "TMP",
			},
		],
	}


def test_suggest_sources_fifo_expiry_and_excludes_expired():
	items, batches, batch_qty = _base_fixture()
	backend = FakeStockBackend(items=items, batches=batches, batch_qty=batch_qty)
	res = suggest_available_sources(_draft_job(), backend=backend, include_remnants=True)
	batch_ids = [c.batch_no for c in res.candidates]
	assert "B-RAW-EXP" not in batch_ids
	assert "B-REM-01" in batch_ids
	# Older expiry raw sheet must rank ahead of newer expiry raw sheet
	assert batch_ids.index("B-RAW-OLD") < batch_ids.index("B-RAW-NEW")


def test_remnant_inclusion_flag_separate_from_preference():
	items, batches, batch_qty = _base_fixture()
	backend = FakeStockBackend(items=items, batches=batches, batch_qty=batch_qty)
	res = suggest_available_sources(_draft_job(), backend=backend, include_remnants=False)
	assert all(c.source_type == "Raw Sheet" for c in res.candidates)

	_, errs, _ = validate_selected_sources(
		_draft_job(),
		[
			{
				"item_code": "GLS-CLEAR-8MM-1800X1100-REM",
				"warehouse": "Glass Remnants - EG",
				"batch_no": "B-REM-01",
				"source_role": "Remnant",
				"qty_consumed": 1,
			}
		],
		backend=backend,
		include_remnants=False,
	)
	assert any("Include Remnants is disabled" in e for e in errs)


def test_conflicts_firm_vs_advisory_and_inaccessible_job_redaction():
	items, batches, batch_qty = _base_fixture()
	commitments = [
		{
			"cutting_job": "GF-CUT-SECRET-99",
			"item_code": "GLS-CLEAR-8MM-1800X1100-REM",
			"warehouse": "Glass Remnants - EG",
			"batch_no": "B-REM-01",
			"qty": 1.0,
			"conflict_level": "firm",
			"conflict_source": "applied_plan",
		},
		{
			"cutting_job": "GF-CUT-DRAFT-02",
			"item_code": "GLS-CLEAR-8MM-3200X2600",
			"warehouse": "Raw Glass - EG",
			"batch_no": "B-RAW-OLD",
			"qty": 1.0,
			"conflict_level": "advisory",
			"conflict_source": "draft_cutting_job",
		},
	]
	backend = FakeStockBackend(
		items=items, batches=batches, batch_qty=batch_qty,
		commitments=commitments, readable_jobs={"GF-CUT-DRAFT-02"},
	)
	res = suggest_available_sources(_draft_job(), backend=backend, include_remnants=True)
	by_batch = {c.batch_no: c for c in res.candidates}
	rem = by_batch["B-REM-01"]
	assert rem.eligible is False
	assert rem.available_qty == 0.0
	assert rem.conflicts[0].reference_label == "Restricted job"
	assert "GF-CUT-SECRET-99" not in str(res.to_public_dict())

	raw_old = by_batch["B-RAW-OLD"]
	assert raw_old.eligible is True
	assert raw_old.available_qty == 2.0  # advisory does not subtract firm stock
	assert raw_old.committed_advisory_qty == 1.0
	assert raw_old.conflicts[0].reference_label == "GF-CUT-DRAFT-02"


def test_missing_valuation_falls_back_to_area_for_entire_group_and_redacts_costs():
	items, batches, batch_qty = _base_fixture()
	incoming = {("GLS-CLEAR-8MM-3200X2600", "Raw Glass - EG", "B-RAW-OLD"): 1500.0}
	bin_rates = {("GLS-CLEAR-8MM-3200X2600", "Raw Glass - EG"): 1400.0}
	# Remnant intentionally has NO valuation -> entire CLEAR-8MM group must use "area"!
	backend = FakeStockBackend(
		items=items, batches=batches, batch_qty=batch_qty,
		incoming_rates=incoming, bin_rates=bin_rates, view_costs=False,
	)
	res = suggest_available_sources(_draft_job(), backend=backend, include_remnants=True)
	assert res.cost_basis_by_material["CLEAR-8MM"] == "area"
	pub = res.to_public_dict(include_costs=False)
	for cand in pub["candidates"]:
		assert cand["valuation"] is None

	# When planner CAN view costs, Bin rate is marked estimate=True
	backend_cost = FakeStockBackend(
		items=items, batches=batches, batch_qty=batch_qty,
		incoming_rates=incoming, bin_rates=bin_rates, view_costs=True,
	)
	groups, errs, _ = build_authoritative_inputs(
		_draft_job(),
		[
			{"item_code": "GLS-CLEAR-8MM-3200X2600", "warehouse": "Raw Glass - EG", "batch_no": "B-RAW-OLD", "source_role": "Raw Sheet", "qty_consumed": 1},
			{"item_code": "GLS-CLEAR-8MM-3200X2600", "warehouse": "Raw Glass - EG", "batch_no": "B-RAW-NEW", "source_role": "Raw Sheet", "qty_consumed": 1},
		],
		backend=backend_cost,
		constraints=CuttingConstraints(kerf_mm=3.0, time_limit_sec=5.0),
		provider="PackingSolver",
	)
	assert not errs
	assert groups[0].cost_basis == "valuation"
	by_b = {s.batch_no: s for s in groups[0].sheets}
	assert by_b["B-RAW-OLD"].valuation_source == "batch_incoming_rate"
	assert by_b["B-RAW-OLD"].valuation_is_estimate is False
	assert by_b["B-RAW-NEW"].valuation_source == "warehouse_bin_estimate"
	assert by_b["B-RAW-NEW"].valuation_is_estimate is True


def test_fractional_sheet_count_and_cross_company_warehouse_rejected():
	items, batches, batch_qty = _base_fixture()
	batch_qty[("GLS-CLEAR-8MM-3200X2600", "Raw Glass - EG", "B-RAW-NEW")] = 1.5
	backend = FakeStockBackend(
		items=items, batches=batches, batch_qty=batch_qty,
		wh_companies={"Raw Glass - EG": "Other Co", "Glass Remnants - EG": "Eagle Glass"},
	)
	_, errs, _ = validate_selected_sources(
		_draft_job(),
		[{"item_code": "GLS-CLEAR-8MM-3200X2600", "warehouse": "Raw Glass - EG", "batch_no": "B-RAW-NEW", "source_role": "Raw Sheet", "qty_consumed": 1}],
		backend=backend,
	)
	assert any("Other Co" in e for e in errs)

	backend2 = FakeStockBackend(items=items, batches=batches, batch_qty=batch_qty)
	_, errs2, _ = validate_selected_sources(
		_draft_job(),
		[{"item_code": "GLS-CLEAR-8MM-3200X2600", "warehouse": "Raw Glass - EG", "batch_no": "B-RAW-NEW", "source_role": "Raw Sheet", "qty_consumed": 1}],
		backend=backend2,
	)
	assert any("fractional" in e.lower() for e in errs2)


def test_repeated_dimensions_across_orders_keep_unique_ids_and_material_grouping():
	items, batches, batch_qty = _base_fixture()
	backend = FakeStockBackend(items=items, batches=batches, batch_qty=batch_qty)
	job = _draft_job()
	job["pieces"].append({
		"name": "ROW-3",
		"sales_order": "SO-003",
		"sales_order_item": "SOI-003",
		"customer": "CUST-C",
		"raw_sheet_item": "GLS-BRONZE-10MM-2440X1830",
		"final_item": "GLS-BRONZE-10MM-900X700",
		"glass_type": "BRONZE",
		"thickness_mm": 10.0,
		"length_mm": 900.0,
		"width_mm": 700.0,
		"qty_required": 1,
		"qty_assigned": 1,
	})
	groups, errs, _ = build_authoritative_inputs(
		job,
		[
			{"item_code": "GLS-CLEAR-8MM-3200X2600", "warehouse": "Raw Glass - EG", "batch_no": "B-RAW-OLD", "source_role": "Raw Sheet", "qty_consumed": 2},
			{"item_code": "GLS-CLEAR-8MM-1800X1100-REM", "warehouse": "Glass Remnants - EG", "batch_no": "B-REM-01", "source_role": "Remnant", "qty_consumed": 1},
			{"item_code": "GLS-BRONZE-10MM-2440X1830", "warehouse": "Raw Glass - EG", "batch_no": "B-BRZ-01", "source_role": "Raw Sheet", "qty_consumed": 1},
		],
		backend=backend,
		constraints=CuttingConstraints(kerf_mm=3.0, time_limit_sec=6.0),
		provider="PackingSolver",
		total_time_budget_sec=6.0,
	)
	assert not errs
	assert [g.material.material_key for g in groups] == ["BRONZE-10MM", "CLEAR-8MM"]
	clear_grp = groups[1]
	# All 4 pieces share 1200x800 dimensions but have 4 distinct deterministic unit IDs across 2 orders!
	all_uids = [u for p in clear_grp.pieces for u in p.deterministic_unit_ids]
	assert len(all_uids) == 4
	assert len(set(all_uids)) == 4
	assert {p.customer for p in clear_grp.pieces} == {"CUST-A", "CUST-B"}
	assert sum(g.constraints.time_limit_sec for g in groups) <= 6.01

	# Deterministic helper test
	ids_a = expand_piece_unit_ids(piece_id="P1", sales_order="SO-1", sales_order_item="R1", qty=2)
	ids_b = expand_piece_unit_ids(piece_id="P1", sales_order="SO-2", sales_order_item="R1", qty=2)
	assert set(ids_a).isdisjoint(set(ids_b))
	assert len(allocate_group_time_budgets(groups, 5.0)) == 2


def test_material_spec_coating_and_attributes_partitioning():
	a = MaterialSpec("CLEAR", 8.0, coating="LOW-E")
	b = MaterialSpec("CLEAR", 8.0, coating="")
	c = MaterialSpec("CLEAR", 8.0, color_or_tint="GREEN")
	d = MaterialSpec("CLEAR", 8.0)
	assert a.material_key != b.material_key
	assert c.material_key != d.material_key
	assert d.material_key == "CLEAR-8MM"
	basis, _ = determine_group_cost_basis([])
	assert basis == "area"

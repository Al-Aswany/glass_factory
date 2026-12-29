"""OPT-2.1 UAT hotfix regression tests (OPT2-P1-001, OPT2-P2-001..003)."""

from __future__ import annotations

import datetime
import json
import re
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from glass_factory.glass_factory.optimization.config import (
	load_optimization_settings,
	validate_optimization_settings_values,
)
from glass_factory.glass_factory.optimization.exceptions import StockLookupError
from glass_factory.glass_factory.optimization.lifecycle import (
	apply_plan_to_job_object,
	compute_plan_digest,
	preview_apply_plan,
)
from glass_factory.glass_factory.optimization.models import CuttingConstraints
from glass_factory.glass_factory.optimization.print_renderer import (
	render_workshop_print_blocked_html,
)
from glass_factory.glass_factory.optimization.stock_selector import (
	FrappeStockBackend,
	get_stock_snapshot_datetime,
	suggest_available_sources,
	validate_selected_sources,
)
from glass_factory.glass_factory.optimization.tests.test_opt2_stock_selector import (
	FakeStockBackend,
	_base_fixture,
	_draft_job,
)
from glass_factory.patches.v0_0.backfill_optimization_settings_defaults import (
	OPTIMIZATION_SAFE_DEFAULTS,
	backfill_optimization_defaults,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
PRINT_FMT_CUT_MAP = (
	REPO_ROOT
	/ "glass_factory"
	/ "glass_factory"
	/ "print_format"
	/ "cutting_job_cut_map_pack"
	/ "cutting_job_cut_map_pack.json"
)
PRINT_FMT_LABELS = (
	REPO_ROOT
	/ "glass_factory"
	/ "glass_factory"
	/ "print_format"
	/ "cutting_job_piece_labels"
	/ "cutting_job_piece_labels.json"
)


def _erpnext_v16_get_combine_datetime(posting_date, posting_time):
	"""Exact mirror of erpnext/stock/utils.py::get_combine_datetime contract."""
	if isinstance(posting_date, str):
		posting_date = datetime.date.fromisoformat(posting_date[:10])
	if isinstance(posting_time, str):
		posting_time = datetime.time.fromisoformat(posting_time)
	if isinstance(posting_time, datetime.timedelta):
		posting_time = (datetime.datetime.min + posting_time).time()
	return datetime.datetime.combine(posting_date, posting_time)


def _install_fake_frappe_and_erpnext(
	monkeypatch,
	*,
	batch_qty_fn,
	stock_balance_fn=None,
	incoming_rate_fn=None,
	extra_frappe_attrs=None,
):
	class _FakePermError(Exception):
		pass

	class _FakeDict(dict):
		def __getattr__(self, k):
			try:
				return self[k]
			except KeyError as exc:
				raise AttributeError(k) from exc

		def __setattr__(self, k, v):
			self[k] = v

	fake_frappe = types.ModuleType("frappe")
	fake_frappe.PermissionError = _FakePermError
	fake_frappe._ = lambda s: s
	fake_frappe._dict = _FakeDict
	fake_frappe.throw = lambda msg, exc=None, title=None: (_ for _ in ()).throw((exc or RuntimeError)(f"{title or ''}: {msg}" if title else str(msg)))
	fake_frappe.whitelist = lambda fn=None, **kw: fn if fn is not None else (lambda f: f)
	fake_frappe.validate_and_sanitize_search_inputs = lambda fn: fn
	fake_frappe.session = types.SimpleNamespace(user="planner@example.com")
	fake_frappe.db = types.SimpleNamespace(
		exists=lambda *a, **kw: False,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		set_value=lambda *a, **kw: None,
	)
	fake_meta = MagicMock()
	fake_meta.has_field.return_value = True
	fake_frappe.get_meta = lambda *a, **kw: fake_meta
	fake_frappe.get_all = lambda *a, **kw: []
	fake_frappe.has_permission = lambda *a, **kw: True
	fake_frappe.get_cached_value = lambda *a, **kw: "EGP"
	if extra_frappe_attrs:
		for k, v in extra_frappe_attrs.items():
			setattr(fake_frappe, k, v)

	fake_frappe_utils = types.ModuleType("frappe.utils")
	fake_frappe_utils.now_datetime = lambda: datetime.datetime(2026, 12, 29, 10, 15, 30)
	fake_frappe_utils.getdate = lambda v: v if isinstance(v, datetime.date) else datetime.date.fromisoformat(str(v)[:10])
	fake_frappe_utils.get_time = lambda v: v if isinstance(v, datetime.time) else datetime.time.fromisoformat(str(v))
	fake_frappe_utils.cint = lambda v: int(v or 0)
	fake_frappe_utils.flt = lambda v, precision=None: round(float(v or 0), precision) if precision is not None else float(v or 0)
	fake_frappe_utils.today = lambda: "2026-12-29"
	fake_frappe_utils.nowdate = lambda: "2026-12-29"
	fake_frappe_utils.nowtime = lambda: "10:15:30"
	fake_frappe_utils.add_to_date = lambda dt, **kw: dt

	fake_frappe_qb_mod = types.ModuleType("frappe.query_builder")
	fake_frappe_qb_mod.DocType = lambda name: name
	fake_frappe_qb_mod.Order = types.SimpleNamespace(asc="ASC", desc="DESC")
	fake_frappe_qb_fn = types.ModuleType("frappe.query_builder.functions")
	fake_frappe_qb_fn.Sum = lambda x: x
	fake_frappe_qb_fn.Coalesce = lambda *a: a[0]
	fake_frappe_qb_fn.IfNull = lambda a, b: a

	fake_frappe_model = types.ModuleType("frappe.model")
	fake_frappe_doc = types.ModuleType("frappe.model.document")

	class _FakeDocument:
		pass

	fake_frappe_doc.Document = _FakeDocument

	fake_erpnext = types.ModuleType("erpnext")
	fake_erpnext_stock = types.ModuleType("erpnext.stock")
	fake_erpnext_doctype = types.ModuleType("erpnext.stock.doctype")
	fake_erpnext_batch_pkg = types.ModuleType("erpnext.stock.doctype.batch")
	fake_erpnext_batch_mod = types.ModuleType("erpnext.stock.doctype.batch.batch")
	fake_erpnext_batch_mod.get_batch_qty = batch_qty_fn

	fake_erpnext_utils = types.ModuleType("erpnext.stock.utils")
	fake_erpnext_utils.get_stock_balance = stock_balance_fn or (lambda **kw: 0.0)
	fake_erpnext_utils.get_incoming_rate = incoming_rate_fn or (lambda args, **kw: 0.0)
	fake_erpnext_utils.get_combine_datetime = _erpnext_v16_get_combine_datetime

	modules = {
		"frappe": fake_frappe,
		"frappe.utils": fake_frappe_utils,
		"frappe.query_builder": fake_frappe_qb_mod,
		"frappe.query_builder.functions": fake_frappe_qb_fn,
		"frappe.model": fake_frappe_model,
		"frappe.model.document": fake_frappe_doc,
		"erpnext": fake_erpnext,
		"erpnext.stock": fake_erpnext_stock,
		"erpnext.stock.doctype": fake_erpnext_doctype,
		"erpnext.stock.doctype.batch": fake_erpnext_batch_pkg,
		"erpnext.stock.doctype.batch.batch": fake_erpnext_batch_mod,
		"erpnext.stock.utils": fake_erpnext_utils,
	}
	for mod_name, mod_obj in modules.items():
		monkeypatch.setitem(sys.modules, mod_name, mod_obj)
	return fake_frappe


# ---------------------------------------------------------------------------
# OPT2-P1-001: get_batch_qty() / posting_time snapshot contract
# ---------------------------------------------------------------------------


class TestStockSnapshotPostingTime:
	@pytest.mark.parametrize(
		("raw_date", "raw_time"),
		[
			(None, None),
			("2026-12-29", None),
			(datetime.date(2026, 12, 29), None),
			(datetime.datetime(2026, 12, 29, 14, 30, 5, 123456), None),
			("2026-12-29", "09:45:12"),
			("2026-12-29", "09:45:12.654321"),
			("2026-12-29", datetime.timedelta(hours=8, minutes=20)),
			("2026-12-29", datetime.time(16, 5, 0, 999)),
		],
	)
	def test_snapshot_always_returns_valid_date_str_time_str_and_datetime(self, raw_date, raw_time):
		p_date, p_time, p_dt = get_stock_snapshot_datetime(raw_date, raw_time)
		assert isinstance(p_date, str)
		assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", p_date), p_date
		assert isinstance(p_time, str)
		assert not isinstance(p_time, datetime.time)
		assert p_time is not None
		assert re.fullmatch(r"\d{2}:\d{2}:\d{2}", p_time), p_time
		assert isinstance(p_dt, datetime.datetime)
		assert p_dt.microsecond == 0
		# Must satisfy ERPNext v16 get_combine_datetime without TypeError
		assert _erpnext_v16_get_combine_datetime(p_date, p_time) == p_dt

	def test_frappe_stock_backend_passes_valid_posting_time_everywhere(self, monkeypatch):
		recorded: list[dict] = []

		def _assert_runtime_types(kwargs):
			p_date = kwargs.get("posting_date")
			p_time = kwargs.get("posting_time")
			assert isinstance(p_date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p_date)
			assert p_time is not None
			assert not isinstance(p_time, datetime.time)
			assert isinstance(p_time, str) and re.fullmatch(r"\d{2}:\d{2}:\d{2}", p_time)
			if "posting_datetime" in kwargs:
				p_dt = kwargs["posting_datetime"]
				assert isinstance(p_dt, datetime.datetime) and p_dt.microsecond == 0
				assert _erpnext_v16_get_combine_datetime(p_date, p_time) == p_dt
			else:
				_erpnext_v16_get_combine_datetime(p_date, p_time)

		def _strict_get_batch_qty(**kwargs):
			recorded.append({"fn": "get_batch_qty", **kwargs})
			# Simulate exact ERPNext v16 batch.py @frappe.whitelist runtime type validator + combine_datetime
			assert kwargs.get("ignore_reserved_stock") is False
			_assert_runtime_types(kwargs)
			if kwargs.get("batch_no"):
				return 3.0
			return [{"batch_no": "B-001", "qty": 3.0}]

		def _strict_stock_balance(**kwargs):
			recorded.append({"fn": "get_stock_balance", **kwargs})
			_assert_runtime_types(kwargs)
			return 3.0

		def _strict_incoming_rate(args, raise_error_if_no_rate=False):
			recorded.append({"fn": "get_incoming_rate", **dict(args)})
			_assert_runtime_types(args)
			return 425.0

		_install_fake_frappe_and_erpnext(
			monkeypatch,
			batch_qty_fn=_strict_get_batch_qty,
			stock_balance_fn=_strict_stock_balance,
			incoming_rate_fn=_strict_incoming_rate,
		)

		backend = FrappeStockBackend()
		rows = backend.list_batches_in_warehouse(item_code="GLS-CLEAR-8MM-3200X2600", warehouse="Raw Glass - EG")
		assert len(rows) == 1 and rows[0]["batch_no"] == "B-001"
		assert backend.get_batch_qty(item_code="GLS-CLEAR-8MM-3200X2600", warehouse="Raw Glass - EG", batch_no="B-001") == 3.0
		assert backend.get_stock_balance(item_code="GLS-CLEAR-8MM-3200X2600", warehouse="Raw Glass - EG") == 3.0
		assert (
			backend.get_incoming_rate(
				item_code="GLS-CLEAR-8MM-3200X2600",
				warehouse="Raw Glass - EG",
				batch_no="B-001",
				company="Eagle Glass",
			)
			== 425.0
		)
		assert len(recorded) == 4

	def test_real_erpnext_runtime_type_validator_accepts_snapshot_and_rejects_datetime_time(self):
		pytest.importorskip("erpnext")
		pytest.importorskip("frappe")
		from erpnext.stock.doctype.batch.batch import get_batch_qty
		from frappe.exceptions import FrappeTypeError
		from frappe.utils.typing_validations import validate_argument_types

		def _probe(
			batch_no=None,
			warehouse=None,
			item_code=None,
			posting_datetime=None,
			posting_date=None,
			posting_time=None,
			ignore_reserved_stock=False,
		):
			return True

		target = get_batch_qty.__wrapped__ if hasattr(get_batch_qty, "__wrapped__") else get_batch_qty
		_probe.__annotations__ = {
			k: v
			for k, v in target.__annotations__.items()
			if k in _probe.__code__.co_varnames
		}
		validated_probe = validate_argument_types(_probe)

		p_date, p_time, p_dt = get_stock_snapshot_datetime()
		assert (
			validated_probe(
				item_code="GLS-CLEAR-8MM-3201X2601",
				warehouse="Glass Raw Stock - EML",
				posting_date=p_date,
				posting_time=p_time,
				posting_datetime=p_dt,
				ignore_reserved_stock=False,
			)
			is True
		)
		with pytest.raises(FrappeTypeError, match="posting_time"):
			validated_probe(
				item_code="GLS-CLEAR-8MM-3201X2601",
				warehouse="Glass Raw Stock - EML",
				posting_date=p_date,
				posting_time=datetime.time(12, 0, 0),
				posting_datetime=p_dt,
				ignore_reserved_stock=False,
			)

	def test_backend_wraps_unexpected_error_as_stock_lookup_error_and_propagates_permission_error(self, monkeypatch):
		def _boom(**kwargs):
			raise TypeError("simulated backend error")

		_install_fake_frappe_and_erpnext(monkeypatch, batch_qty_fn=_boom)
		backend = FrappeStockBackend()
		with pytest.raises(StockLookupError, match="Stock lookup failed"):
			backend.list_batches_in_warehouse(item_code="GLS-CLEAR-8MM-3200X2600", warehouse="Raw Glass - EG")
		with pytest.raises(StockLookupError, match="Stock lookup failed"):
			backend.get_batch_qty(item_code="GLS-CLEAR-8MM-3200X2600", warehouse="Raw Glass - EG", batch_no="B-001")

		fake_frappe2 = _install_fake_frappe_and_erpnext(monkeypatch, batch_qty_fn=lambda **kw: 0.0)

		def _perm(**kwargs):
			raise fake_frappe2.PermissionError("denied")

		monkeypatch.setattr(sys.modules["erpnext.stock.doctype.batch.batch"], "get_batch_qty", _perm)
		with pytest.raises(fake_frappe2.PermissionError, match="denied") as exc_info:
			backend.get_batch_qty(item_code="GLS-CLEAR-8MM-3200X2600", warehouse="Raw Glass - EG", batch_no="B-001")
		assert not isinstance(exc_info.value, StockLookupError)

	def test_selector_and_preview_apply_forward_posting_time(self):
		items, batches, batch_qty = _base_fixture()
		seen_times: list[tuple[str, str]] = []

		class _RecordingBackend(FakeStockBackend):
			def list_batches_in_warehouse(self, *, item_code, warehouse, posting_date=None, posting_time=None):
				assert isinstance(posting_time, str) and re.fullmatch(r"\d{2}:\d{2}:\d{2}", posting_time)
				assert not isinstance(posting_time, datetime.time)
				seen_times.append(("list", posting_time))
				return super().list_batches_in_warehouse(
					item_code=item_code, warehouse=warehouse, posting_date=posting_date, posting_time=posting_time
				)

			def get_batch_qty(self, *, item_code, warehouse, batch_no, posting_date=None, posting_time=None):
				assert isinstance(posting_time, str) and re.fullmatch(r"\d{2}:\d{2}:\d{2}", posting_time)
				assert not isinstance(posting_time, datetime.time)
				seen_times.append(("qty", posting_time))
				return super().get_batch_qty(
					item_code=item_code,
					warehouse=warehouse,
					batch_no=batch_no,
					posting_date=posting_date,
					posting_time=posting_time,
				)

			def get_incoming_rate(self, *, item_code, warehouse, batch_no, company, posting_date=None, posting_time=None):
				assert isinstance(posting_time, str) and re.fullmatch(r"\d{2}:\d{2}:\d{2}", posting_time)
				assert not isinstance(posting_time, datetime.time)
				seen_times.append(("rate", posting_time))
				return super().get_incoming_rate(
					item_code=item_code,
					warehouse=warehouse,
					batch_no=batch_no,
					company=company,
					posting_date=posting_date,
					posting_time=posting_time,
				)

		backend = _RecordingBackend(items=items, batches=batches, batch_qty=batch_qty)
		job = _draft_job()
		res = suggest_available_sources(job, backend=backend)
		assert len(res.candidates) > 0
		assert any(kind == "list" for kind, _ in seen_times)
		assert any(kind == "rate" for kind, _ in seen_times)

		seen_times.clear()
		validated, errs, _ = validate_selected_sources(
			job,
			[{"item_code": "GLS-CLEAR-8MM-3200X2600", "warehouse": "Raw Glass - EG", "batch_no": "B-RAW-NEW", "source_role": "Raw Sheet", "qty_consumed": 1}],
			backend=backend,
		)
		assert not errs and len(validated) == 1
		assert any(kind == "qty" for kind, _ in seen_times)

		# preview_apply_plan also forwards posting_time cleanly
		seen_times.clear()
		plan = {
			"name": "GF-CPLAN-1",
			"cutting_job": job["name"],
			"revision_number": 1,
			"plan_status": "Approved",
			"shop_floor_ready": 1,
			"is_valid": 1,
			"is_complete": 1,
			"plan_payload_json": json.dumps({"groups": []}),
			"plan_digest": compute_plan_digest({"groups": []}),
			"input_fingerprint": "",
		}
		preview = preview_apply_plan(job, plan, backend=backend)
		assert preview.cutting_job == job["name"]

	def test_runner_creates_zero_orphan_runs_on_stock_lookup_failure(self, monkeypatch):
		inserted_runs: list[dict] = []

		class _FakeRunDoc:
			name = "GF-OPTRUN-1"

			def insert(self, **kw):
				inserted_runs.append({"inserted": True})

		fake_frappe = _install_fake_frappe_and_erpnext(
			monkeypatch,
			batch_qty_fn=lambda **kw: (_ for _ in ()).throw(TypeError("boom")),
		)
		fake_frappe.get_doc = lambda data: _FakeRunDoc()
		fake_frappe.db.get_value = lambda *a, **kw: None
		fake_frappe.get_all = lambda *a, **kw: []

		import glass_factory.glass_factory.optimization.runner as runner_mod

		monkeypatch.setattr(runner_mod, "load_optimization_settings", lambda company="": load_optimization_settings({
			"enable_builtin_optimization": 1,
			"default_optimization_provider": "PackingSolver",
			"optimization_time_limit_sec": 5,
		}))
		monkeypatch.setattr(runner_mod, "build_authoritative_inputs", lambda *a, **kw: (_ for _ in ()).throw(StockLookupError("ERPNext batch lookup failed")))

		job = types.SimpleNamespace(name="GF-CUT-2026-00006", company="Eagle Glass", docstatus=0, get=lambda k, d=None: d)
		with pytest.raises(StockLookupError, match="ERPNext batch lookup failed"):
			runner_mod.start_optimization_run(job, [], backend=FakeStockBackend())
		assert inserted_runs == []


# ---------------------------------------------------------------------------
# OPT2-P2-002: Blocked workshop print format states
# ---------------------------------------------------------------------------


class TestWorkshopPrintFormatBlockedStates:
	def test_print_format_jsons_use_safe_entrypoints(self):
		cut_map = json.loads(PRINT_FMT_CUT_MAP.read_text(encoding="utf-8"))
		labels = json.loads(PRINT_FMT_LABELS.read_text(encoding="utf-8"))
		assert "render_cut_map_pack_print_format" in cut_map["html"]
		assert "render_piece_labels_print_format" in labels["html"]
		assert "doc.applied_cutting_plan or ''" not in cut_map["html"]
		assert "doc.applied_cutting_plan or ''" not in labels["html"]

	def test_blocked_html_has_no_svgs_barcodes_or_costs(self):
		html = render_workshop_print_blocked_html(
			job_name="GF-CUT-2026-00006",
			document_title="Cut Map Pack",
			heading="Workshop Printing Unavailable — No Eligible Cutting Plan",
			reason="No applied plan.",
			guidance="Run optimization, approve, and apply.",
		)
		assert 'data-gf-print-blocked="1"' in html
		assert "Workshop Printing Unavailable" in html
		assert "<svg" not in html.lower()
		assert "gf-barcode-svg" not in html
		assert "rate_per_sheet" not in html
		assert "valuation" not in html.lower()

	def test_print_format_api_handles_planless_stale_tampered_draft_and_applied(self, monkeypatch):
		from glass_factory.glass_factory.optimization.tests.test_opt2_print_and_visualizer import (
			_dense_plan_payload,
		)

		payload = _dense_plan_payload(piece_count=4)
		valid_digest = compute_plan_digest(payload)

		job_state = {
			"name": "GF-CUT-2026-00006",
			"docstatus": 0,
			"applied_cutting_plan": None,
			"applied_rows_digest": "",
			"optimization_status": "Not Exported",
			"optimization_waste_area_m2": 0.0,
			"source_sheets": [],
			"optimization_used_sheets": [],
			"optimization_placed_pieces": [],
			"optimization_remnants": [],
		}
		plans_store: dict[str, dict] = {}

		class _DocWrapper(dict):
			def __getattr__(self, k):
				return self.get(k)

			def __setattr__(self, k, v):
				self[k] = v

		fake_frappe = _install_fake_frappe_and_erpnext(monkeypatch, batch_qty_fn=lambda **kw: 0.0)
		fake_frappe.db.exists = lambda dt, name: name in plans_store if dt == "Glass Cutting Plan" else False
		fake_frappe.get_doc = lambda dt, name: _DocWrapper(job_state) if dt == "Cutting Job" else _DocWrapper(plans_store[name])

		import glass_factory.glass_factory.optimization.api as api_mod

		monkeypatch.setattr(api_mod, "require_doc_permission", lambda doc, ptype: None)
		monkeypatch.setattr(api_mod, "can_manage_optimization", lambda: True)

		# 1. Planless -> blocked notice (no exception!)
		res_cm = api_mod.render_cut_map_pack_print_format("GF-CUT-2026-00006")
		res_lb = api_mod.render_piece_labels_print_format("GF-CUT-2026-00006")
		assert res_cm["ok"] is False and res_cm["blocked"] is True and res_cm["reason_code"] == "no_plan"
		assert res_lb["ok"] is False and res_lb["blocked"] is True and res_lb["reason_code"] == "no_plan"
		assert "<svg" not in res_cm["html"].lower() and "<svg" not in res_lb["html"].lower()

		# Strict endpoint with empty plan_name throws PermissionError instead of DoesNotExistError
		with pytest.raises(fake_frappe.PermissionError, match="No eligible Glass Cutting Plan"):
			api_mod.render_cut_map_pack("GF-CUT-2026-00006", "", preview_draft=0)

		# 2. Candidate/draft -> blocked for operational Print Format, watermarked for draft preview
		plans_store["GF-CPLAN-1"] = {
			"name": "GF-CPLAN-1",
			"cutting_job": "GF-CUT-2026-00006",
			"revision_number": 1,
			"plan_status": "Candidate",
			"is_valid": 1,
			"is_complete": 1,
			"shop_floor_ready": 1,
			"plan_digest": valid_digest,
			"plan_payload_json": json.dumps(payload),
		}
		job_state["applied_cutting_plan"] = "GF-CPLAN-1"
		res_cand = api_mod.render_cut_map_pack_print_format("GF-CUT-2026-00006")
		assert res_cand["ok"] is False and res_cand["blocked"] is True and res_cand["reason_code"] == "ineligible_plan"
		res_draft = api_mod.render_cut_map_pack("GF-CUT-2026-00006", "GF-CPLAN-1", preview_draft=1)
		assert res_draft["ok"] is True and res_draft["draft_watermark"] is True
		assert "DRAFT" in res_draft["html"] and "DO NOT CUT" in res_draft["html"]

		# 3. Stale -> blocked with stale_plan reason_code
		plans_store["GF-CPLAN-1"]["plan_status"] = "Stale"
		res_stale = api_mod.render_cut_map_pack_print_format("GF-CUT-2026-00006")
		assert res_stale["ok"] is False and res_stale["blocked"] is True and res_stale["reason_code"] == "stale_plan"
		assert "Plan Stale" in res_stale["html"] and "<svg" not in res_stale["html"].lower()

		# 4. Tampered digest -> blocked with integrity message
		plans_store["GF-CPLAN-1"]["plan_status"] = "Applied"
		plans_store["GF-CPLAN-1"]["plan_digest"] = "0" * 64
		apply_plan_to_job_object(
			job_state,
			plans_store["GF-CPLAN-1"],
			projected={"source_sheets": [], "optimization_used_sheets": [], "optimization_placed_pieces": [], "optimization_remnants": [], "optimization_waste_area_m2": 0.0},
		)
		res_tampered = api_mod.render_cut_map_pack_print_format("GF-CUT-2026-00006")
		assert res_tampered["ok"] is False and res_tampered["blocked"] is True
		assert "Integrity" in res_tampered["html"] and "<svg" not in res_tampered["html"].lower()

		# 5. Applied, fresh, untampered -> operational HTML with zero watermark & zero costs
		plans_store["GF-CPLAN-1"]["plan_digest"] = valid_digest
		res_ok_cm = api_mod.render_cut_map_pack_print_format("GF-CUT-2026-00006")
		res_ok_lb = api_mod.render_piece_labels_print_format("GF-CUT-2026-00006")
		assert res_ok_cm["ok"] is True and res_ok_cm["blocked"] is False and res_ok_cm["draft_watermark"] is False
		assert "<svg" in res_ok_cm["html"].lower() and 'class="gf-watermark"' not in res_ok_cm["html"]
		assert res_ok_lb["ok"] is True and res_ok_lb["blocked"] is False and "gf-barcode-svg" in res_ok_lb["html"]


# ---------------------------------------------------------------------------
# OPT2-P2-003: Settings defaults, validation, and idempotent backfill patch
# ---------------------------------------------------------------------------


class TestSettingsDefaultsAndBackfill:
	def test_backfill_fills_only_null_or_blank_and_is_idempotent(self):
		singles = {
			"enable_builtin_optimization": None,
			"default_optimization_provider": "",
			"allow_provider_override": "   ",
			"guillotine_cutting_stages": None,
			"default_edge_trim_mm": "0",  # explicit zero must NOT be overwritten
			"allow_piece_rotation": None,
			"optimization_time_limit_sec": None,
			"prefer_existing_remnants": "0",  # explicit 0 must NOT be overwritten
		}
		writes: list[tuple[str, object]] = []

		def _get(f):
			return singles.get(f)

		def _set(f, v):
			writes.append((f, v))
			singles[f] = str(v)

		first = backfill_optimization_defaults(_get, _set)
		assert first["enable_builtin_optimization"] == 0
		assert first["default_optimization_provider"] == "Manual"
		assert first["guillotine_cutting_stages"] == "3"
		assert first["optimization_time_limit_sec"] == 5
		assert "default_edge_trim_mm" not in first
		assert "prefer_existing_remnants" not in first
		assert singles["default_edge_trim_mm"] == "0"
		assert singles["prefer_existing_remnants"] == "0"
		assert set(first.keys()).issubset(set(OPTIMIZATION_SAFE_DEFAULTS.keys()))

		writes.clear()
		second = backfill_optimization_defaults(_get, _set)
		assert second == {} and writes == []

	def test_backfill_execute_uses_get_singles_dict_uncast_and_update_modified_false(self, monkeypatch):
		import glass_factory.patches.v0_0.backfill_optimization_settings_defaults as patch_mod

		calls: list[tuple] = []
		fake_frappe = _install_fake_frappe_and_erpnext(monkeypatch, batch_qty_fn=lambda **kw: 0.0)
		fake_frappe.db.exists = lambda dt, name=None: dt == "DocType" and name == "Glass Factory Settings"

		def _get_singles_dict(doctype, debug=False, *, for_update=False, cast=False):
			calls.append(("get_singles_dict", doctype, cast))
			return {"default_edge_trim_mm": "0", "optimization_time_limit_sec": ""}

		def _set_single_value(doctype, fieldname, value, *, update_modified=True):
			calls.append(("set_single_value", doctype, fieldname, value, update_modified))

		fake_frappe.db.get_singles_dict = _get_singles_dict
		fake_frappe.db.set_single_value = _set_single_value

		patch_mod.execute()
		assert ("get_singles_dict", "Glass Factory Settings", False) in calls
		set_calls = {c[2]: (c[3], c[4]) for c in calls if c[0] == "set_single_value"}
		assert "default_edge_trim_mm" not in set_calls
		assert set_calls["optimization_time_limit_sec"] == (5, False)
		assert set_calls["default_optimization_provider"] == ("Manual", False)
		assert set_calls["enable_builtin_optimization"] == (0, False)

	def test_settings_validation_bounds_and_disabled_zero_or_five(self):
		assert validate_optimization_settings_values({"enable_builtin_optimization": 0, "optimization_time_limit_sec": 0}) == []
		assert validate_optimization_settings_values({"enable_builtin_optimization": 0, "optimization_time_limit_sec": 5}) == []
		assert validate_optimization_settings_values({"enable_builtin_optimization": 1, "default_optimization_provider": "PackingSolver", "optimization_time_limit_sec": 0}) != []
		errs_over = validate_optimization_settings_values({"enable_builtin_optimization": 0, "optimization_time_limit_sec": 3601})
		assert any("3600" in e for e in errs_over)
		errs_prov = validate_optimization_settings_values({"enable_builtin_optimization": 1, "default_optimization_provider": "UnknownEngine"})
		assert any("Default Optimization Provider" in e for e in errs_prov)
		cfg = load_optimization_settings({})
		assert cfg.optimization_time_limit_sec == 5.0


# ---------------------------------------------------------------------------
# OPT2-P2-001: Historical submitted Cutting Job area reconciliation
# ---------------------------------------------------------------------------


class TestHistoricalAreaReconciliation:
	def test_gf_cut_2026_00005_reconciles_identically_to_yield_report(self, monkeypatch):
		_install_fake_frappe_and_erpnext(monkeypatch, batch_qty_fn=lambda **kw: 0.0)
		from glass_factory.glass_factory.cutting_area import (
			compute_historical_cutting_job_area_balance,
			needs_historical_area_reconciliation,
		)
		from glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report.glass_cutting_yield_and_waste_report import (
			compute_cutting_yield_metrics,
		)

		# Synthetic mirror of historical submitted GF-CUT-2026-00005
		# Raw: 8.325801 m², Produced: 6.0 m², Remnant: 1.914198 m², Posted Scrap: 0.412 m²
		job = {
			"name": "GF-CUT-2026-00005",
			"docstatus": 1,
			"total_raw_area_m2": 0.0,
			"total_produced_area_m2": 0.0,
			"total_remnant_area_m2": 0.0,
			"calculated_waste_area_m2": 0.0,
			"posted_scrap_area_m2": 0.0,
			"area_reconciliation_diff_m2": 0.0,
			"optimization_status": "Not Exported",
			"source_sheets": [
				{"item_code": "GLS-RAW-TEST", "length_mm": 3201.0, "width_mm": 2601.0, "qty_consumed": 1.0}
			],
			"pieces": [
				{"length_mm": 2000.0, "width_mm": 1000.0, "qty_required": 3.0, "qty_assigned": 3.0, "qty_cut": 3.0}
			],
		}
		se_details = [
			{
				"item_code": "GLS-REM-TEST",
				"qty": 1.0,
				"t_warehouse": "Glass Remnants - EG",
				"gf_source_item_role": "Remnant",
			},
			{
				"item_code": "GLS-SCRAP",
				"qty": 0.412,
				"t_warehouse": "Glass Scrap - EG",
				"gf_source_item_role": "Scrap",
			},
		]
		area_cache = {"GLS-RAW-TEST": 8.325801, "GLS-REM-TEST": 1.914198}
		assert needs_historical_area_reconciliation(job) is True
		assert needs_historical_area_reconciliation({**job, "docstatus": 0}) is False
		assert needs_historical_area_reconciliation({**job, "total_raw_area_m2": 8.325801}) is False

		# Override sheet dims to match exact 8.325801 m² via area_cache
		job["source_sheets"][0]["length_mm"] = 0
		job["source_sheets"][0]["width_mm"] = 0

		bal = compute_historical_cutting_job_area_balance(job, se_details=se_details, area_cache=area_cache)
		report_metrics = compute_cutting_yield_metrics(
			raw_area_m2=8.325801,
			finished_area_m2=6.0,
			remnant_area_m2=1.914198,
			posted_scrap_m2=0.412,
		)
		assert bal["total_raw_area_m2"] == report_metrics["raw_area_m2"] == 8.325801
		assert bal["total_produced_area_m2"] == report_metrics["finished_area_m2"] == 6.0
		assert bal["total_remnant_area_m2"] == report_metrics["remnant_area_m2"] == 1.914198
		assert bal["calculated_waste_area_m2"] == report_metrics["waste_area_m2"] == 0.411603
		assert bal["posted_scrap_area_m2"] == report_metrics["posted_scrap_m2"] == 0.412
		assert bal["area_reconciliation_diff_m2"] == report_metrics["reconciliation_diff_m2"] == -0.000397
		assert bal["area_balance_status"] == report_metrics["area_balance_status"] == "OK (Stock Rounding)"

	def test_cutting_job_onload_hydrates_read_only_without_db_writes(self, monkeypatch):
		db_writes: list[tuple] = []
		fake_frappe = _install_fake_frappe_and_erpnext(monkeypatch, batch_qty_fn=lambda **kw: 0.0)
		fake_frappe.db.set_value = lambda *a, **kw: db_writes.append(("set_value", a, kw))
		import glass_factory.glass_factory.cutting_area as cutting_area_mod
		import glass_factory.glass_factory.doctype.cutting_job.cutting_job as cj_mod

		monkeypatch.setattr(
			cj_mod,
			"fetch_submitted_cutting_se_details_for_job",
			lambda name: [
				{"item_code": "GLS-REM-TEST", "qty": 1.0, "t_warehouse": "Glass Remnants - EG", "gf_source_item_role": "Remnant"},
				{"item_code": "GLS-SCRAP", "qty": 0.412, "t_warehouse": "Glass Scrap - EG", "gf_source_item_role": "Scrap"},
			],
		)
		monkeypatch.setattr(
			cutting_area_mod,
			"item_area_from_code_or_doc",
			lambda code, cache=None: {"GLS-RAW-TEST": 8.325801, "GLS-REM-TEST": 1.914198}.get(code, 0.0),
		)

		job = cj_mod.CuttingJob()
		data = {
			"name": "GF-CUT-2026-00005",
			"docstatus": 1,
			"total_raw_area_m2": 0.0,
			"total_produced_area_m2": 0.0,
			"total_remnant_area_m2": 0.0,
			"calculated_waste_area_m2": 0.0,
			"posted_scrap_area_m2": 0.0,
			"area_reconciliation_diff_m2": 0.0,
			"optimization_status": "Not Exported",
			"source_sheets": [{"item_code": "GLS-RAW-TEST", "length_mm": 0, "width_mm": 0, "qty_consumed": 1.0}],
			"pieces": [{"length_mm": 2000.0, "width_mm": 1000.0, "qty_required": 3.0, "qty_assigned": 3.0, "qty_cut": 3.0}],
		}
		job.meta = MagicMock()
		job.meta.has_field.return_value = True
		job.name = data["name"]
		job.get = data.get
		job.set = data.__setitem__

		job.onload()
		assert data["total_raw_area_m2"] == 8.325801
		assert data["total_produced_area_m2"] == 6.0
		assert data["total_remnant_area_m2"] == 1.914198
		assert data["calculated_waste_area_m2"] == 0.411603
		assert data["posted_scrap_area_m2"] == 0.412
		assert data["area_reconciliation_diff_m2"] == -0.000397
		assert db_writes == []

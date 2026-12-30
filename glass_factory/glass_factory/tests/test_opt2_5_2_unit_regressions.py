"""Isolated pure-Python unit regression tests for OPT-2.5.2 (no live MariaDB required)."""

from __future__ import annotations

import datetime
import sys
import types
import unittest
from unittest.mock import patch


def _bootstrap_frappe_shim() -> None:
	# Match test_opt2_5_1_hotfixes.py: NEVER inject erpnext or frappe.query_builder.
	if "frappe" in sys.modules:
		return
	frappe_mod = types.ModuleType("frappe")
	frappe_mod.ValidationError = type("ValidationError", (Exception,), {})
	frappe_mod.PermissionError = type("PermissionError", (Exception,), {})
	frappe_mod._ = lambda s: s
	frappe_mod._dict = dict
	frappe_mod.throw = lambda msg, exc=None, title=None: (_ for _ in ()).throw((exc or frappe_mod.ValidationError)(msg))
	frappe_mod.whitelist = lambda fn=None, **kw: fn if fn is not None else (lambda f: f)
	frappe_mod.parse_json = lambda x: x
	frappe_mod.has_permission = lambda *a, **kw: True
	frappe_mod.session = types.SimpleNamespace(user="Administrator")
	frappe_mod.flags = types.SimpleNamespace()
	frappe_mod.get_precision = lambda *a, **kw: 3
	frappe_mod.db = types.SimpleNamespace(
		exists=lambda *a, **kw: False,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		set_value=lambda *a, **kw: None,
	)
	utils_mod = types.ModuleType("frappe.utils")
	utils_mod.cint = lambda v: int(v or 0)
	utils_mod.flt = lambda v, prec=None: round(float(v or 0), prec) if prec is not None else float(v or 0)
	utils_mod.nowdate = lambda: "2026-12-30"
	utils_mod.nowtime = lambda: "12:00:00"
	utils_mod.today = lambda: "2026-12-30"
	utils_mod.getdate = lambda v=None: v
	utils_mod.now_datetime = lambda: datetime.datetime(2026, 12, 30, 12, 0, 0)
	sys.modules["frappe"] = frappe_mod
	sys.modules["frappe.utils"] = utils_mod


_bootstrap_frappe_shim()

import glass_factory.glass_factory.cutting_area as cutting_area
import glass_factory.glass_factory.manufacturing_cancellation as mc


class TestOPT252UnitRegressions(unittest.TestCase):
	def test_cancel_ignore_policy_strictly_scoped_to_glass_vouchers(self):
		fake_rows = {
			"SE-PLAIN": {"gf_created_by_glass_factory": 0, "gf_glass_stock_flow": None},
			"SE-OTHER-FLOW": {"gf_created_by_glass_factory": 1, "gf_glass_stock_flow": "Material Transfer"},
			"SE-REPACK1": {"gf_created_by_glass_factory": 1, "gf_glass_stock_flow": "Raw to Cut WIP"},
			"SE-REPACK2": {"gf_created_by_glass_factory": 1, "gf_glass_stock_flow": "Cut WIP to Final"},
		}
		fake_db = types.SimpleNamespace(get_value=lambda _dt, name, _fields, as_dict=True: fake_rows.get(name))
		with patch.object(mc, "frappe", types.SimpleNamespace(db=fake_db, parse_json=lambda x: x, throw=lambda m: (_ for _ in ()).throw(ValueError(m)), whitelist=lambda fn: fn)):
			self.assertIsNone(mc.glass_manufacturing_cancel_ignore_doctypes("Stock Entry", "SE-PLAIN"))
			self.assertIsNone(mc.glass_manufacturing_cancel_ignore_doctypes("Stock Entry", "SE-OTHER-FLOW"))
			self.assertIn("Sales Order", mc.glass_manufacturing_cancel_ignore_doctypes("Stock Entry", "SE-REPACK1"))
			self.assertIn("Glass Processing Job", mc.glass_manufacturing_cancel_ignore_doctypes("Stock Entry", "SE-REPACK2"))
			self.assertIn("Sales Order", mc.glass_manufacturing_cancel_ignore_doctypes("Glass Processing Job", "PJ-1"))
			self.assertIn("Sales Order", mc.glass_manufacturing_cancel_ignore_doctypes("Cutting Job", "CJ-1"))

	def test_cancel_all_blocks_upstream_sales_order_and_passes_through_non_glass(self):
		called = []
		fake_core = types.SimpleNamespace(
			get_submitted_linked_docs=lambda dt, name, ignore_doctypes_on_cancel_all=None: {"docs": [{"doctype": "Stock Entry", "name": "SE-DOWN"}], "called_with": ignore_doctypes_on_cancel_all},
			cancel_all_linked_docs=lambda **kw: called.append(kw) or {"ok": True},
		)
		fake_rows = {
			"SE-REPACK1": {"gf_created_by_glass_factory": 1, "gf_glass_stock_flow": "Raw to Cut WIP"},
			"SE-REPACK2": {"gf_created_by_glass_factory": 1, "gf_glass_stock_flow": "Cut WIP to Final"},
			"SE-PLAIN": {"gf_created_by_glass_factory": 0, "gf_glass_stock_flow": None},
		}
		fake_db = types.SimpleNamespace(
			get_value=lambda _dt, name, _fields, as_dict=True: fake_rows.get(name)
		)
		def _throw(msg):
			raise ValueError(msg)
		fake_frappe = types.SimpleNamespace(db=fake_db, parse_json=lambda x: x, throw=_throw)
		desk_mod = types.ModuleType("frappe.desk")
		form_mod = types.ModuleType("frappe.desk.form")
		desk_mod.form = form_mod
		form_mod.linked_with = fake_core
		with (
			patch.object(mc, "frappe", fake_frappe),
			patch.dict(
				sys.modules,
				{
					"frappe.desk": desk_mod,
					"frappe.desk.form": form_mod,
					"frappe.desk.form.linked_with": fake_core,
				},
			),
		):
			# Non-glass Stock Entry passes straight through unchanged
			mc.cancel_all_linked_docs(
				docs=[{"doctype": "Sales Order", "name": "SO-1", "docstatus": 1}],
				root_doctype="Stock Entry",
				root_name="SE-PLAIN",
			)
			self.assertEqual(len(called), 1)
			self.assertEqual(called[0]["root_name"], "SE-PLAIN")

			# Glass Repack #2 rejects bulk-cancelling Sales Order
			with self.assertRaisesRegex(ValueError, "Bulk cancellation"):
				mc.cancel_all_linked_docs(
					docs=[{"doctype": "Sales Order", "name": "SO-1", "docstatus": 1}],
					root_doctype="Stock Entry",
					root_name="SE-REPACK2",
				)

			# Glass Repack #2 rejects bulk-cancelling upstream Cutting Job
			with self.assertRaisesRegex(ValueError, "Bulk cancellation"):
				mc.cancel_all_linked_docs(
					docs=[{"doctype": "Cutting Job", "name": "CJ-1", "docstatus": 1}],
					root_doctype="Stock Entry",
					root_name="SE-REPACK2",
				)

			# Glass Repack #2 rejects bulk-cancelling upstream Repack #1 Stock Entry
			with self.assertRaisesRegex(ValueError, "Bulk cancellation"):
				mc.cancel_all_linked_docs(
					docs=[{"doctype": "Stock Entry", "name": "SE-REPACK1", "docstatus": 1}],
					root_doctype="Stock Entry",
					root_name="SE-REPACK2",
				)

	def test_sync_cutting_job_posted_scrap_distinguishes_unposted_posted_and_cancelled(self):
		recorded: list[dict] = []

		class FakeCJ(dict):
			meta = types.SimpleNamespace(has_field=lambda _f: True)

			def db_set(self, data, update_modified=False):
				recorded.append(dict(data))
				self.update(data)

		cj = FakeCJ(
			name="GF-CUT-TEST",
			execution_status="Confirmed",
			calculated_waste_area_m2=0.144401,
			total_irrecoverable_waste_m2=0.144401,
			posted_scrap_area_m2=0.144,
			area_reconciliation_diff_m2=0.000401,
		)
		fake_frappe = types.SimpleNamespace(
			db=types.SimpleNamespace(
				exists=lambda *_a: True,
				get_single_value=lambda *_a: "Glass Scrap",
			)
		)

		# 1. Draft / no submitted SE -> resets posted scrap & diff to 0, preserves physical waste
		with (
			patch.object(cutting_area, "frappe", fake_frappe),
			patch.object(cutting_area, "fetch_submitted_cutting_se_details_for_job", return_value=None),
		):
			res = cutting_area.sync_cutting_job_posted_scrap(cj)
			self.assertFalse(res["is_posted"])
			self.assertEqual(res["posted_scrap_area_m2"], 0.0)
			self.assertEqual(res["area_reconciliation_diff_m2"], 0.0)
			self.assertEqual(res["projected_scrap_area_m2"], 0.144)
			self.assertEqual(cj["calculated_waste_area_m2"], 0.144401)

		# 2. Submitted SE -> persists exact transfer_qty scrap & rounding diff
		with (
			patch.object(cutting_area, "frappe", fake_frappe),
			patch.object(
				cutting_area,
				"fetch_submitted_cutting_se_details_for_job",
				return_value=[
					{"parent": "SE-1", "item_code": "Glass Scrap", "gf_source_item_role": "Scrap", "t_warehouse": "Scrap", "qty": 0.144401, "transfer_qty": 0.144},
				],
			),
		):
			res = cutting_area.sync_cutting_job_posted_scrap(cj)
			self.assertTrue(res["is_posted"])
			self.assertEqual(res["posted_scrap_area_m2"], 0.144)
			self.assertAlmostEqual(res["area_reconciliation_diff_m2"], 0.000401, places=6)

			# 3. Cancelled SE excluded -> returns to unposted
			res_c = cutting_area.sync_cutting_job_posted_scrap(cj, exclude_stock_entry="SE-1")
			self.assertFalse(res_c["is_posted"])
			self.assertEqual(res_c["posted_scrap_area_m2"], 0.0)
			self.assertEqual(res_c["area_reconciliation_diff_m2"], 0.0)

	def test_yield_report_exposes_projected_scrap_and_posting_status_columns(self):
		fake_qb = types.ModuleType("frappe.query_builder")
		fake_qb.DocType = lambda name: name
		fake_qb.Order = types.SimpleNamespace(asc="ASC", desc="DESC")
		fake_qb_fns = types.ModuleType("frappe.query_builder.functions")
		fake_qb_fns.Sum = lambda *a, **kw: None
		fake_qb.functions = fake_qb_fns
		fake_model = types.ModuleType("frappe.model")
		fake_model.__path__ = []
		fake_doc_mod = types.ModuleType("frappe.model.document")
		fake_doc_mod.Document = type("Document", (), {})
		with patch.dict(
			sys.modules,
			{
				"frappe.query_builder": fake_qb,
				"frappe.query_builder.functions": fake_qb_fns,
				"frappe.model": fake_model,
				"frappe.model.document": fake_doc_mod,
			},
		):
			from glass_factory.glass_factory.report.glass_cutting_yield_and_waste_report.glass_cutting_yield_and_waste_report import (
				_columns as yield_columns,
			)

			cols = yield_columns(show_costs=False)
		names = [c["fieldname"] for c in cols]
		self.assertIn("projected_scrap_m2", names)
		self.assertIn("posted_scrap_m2", names)
		self.assertIn("scrap_posting_status", names)
		self.assertIn("reconciliation_diff_m2", names)

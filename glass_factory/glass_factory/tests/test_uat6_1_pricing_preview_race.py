"""UAT-6.1 regression tests for Glass Product Specification pricing preview race condition."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from glass_factory.glass_factory.doctype.glass_product_specification.glass_product_specification import (
    PREVIEW_EXCLUDED_RESULT_KEYS,
    preview_spec_pricing,
)
from glass_factory.glass_factory.report.glass_costing_and_margin_report.glass_costing_and_margin_report import (
    execute as run_costing_margin,
)

COMPANY = "EAGLE MANUFACTURING LIMITED"
RAW_SHEET_ITEM = "GLS-CLEAR-8MM-3201X2601"
JS_TEST_PATH = Path(__file__).parent / "js" / "test_spec_pricing_preview_race.mjs"
JS_DOM_TEST_PATH = Path(__file__).parent / "js" / "test_spec_input_dom_behavior.mjs"


def _spec_payload(**overrides):
    data = {
        "company": COMPANY,
        "currency": "TZS",
        "price_list": "Standard Selling",
        "raw_sheet_item": RAW_SHEET_ITEM,
        "length_mm": 3000,
        "width_mm": 2000,
        "qty": 1,
        "polish": 1,
        "bevel": 1,
        "temper": 0,
        "sandblast": 0,
        "laminate": 0,
        "hole_count": 3,
        "special_hole_count": 0,
        "slot_count": 2,
        "special_slot_count": 0,
        "waste_percent": 4.94,
        "manual_selling_rate_per_m2": 0,
        "operation_pricing": [],
    }
    data.update(overrides)
    return data


class TestUAT61PricingPreviewRace(IntegrationTestCase):
    def test_deterministic_js_preview_race_suite(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js not available.")
        for js_path in (JS_TEST_PATH, JS_DOM_TEST_PATH):
            self.assertTrue(js_path.exists(), f"Missing JS test file: {js_path}")
            proc = subprocess.run(
                [node_bin, "--test", str(js_path)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"JS test suite failed ({js_path.name}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )

    def test_preview_endpoint_reference_values_and_stateless_contract(self):
        before_count = frappe.db.count("Glass Product Specification")
        frappe.response.pop("docs", None)

        r_3_0 = preview_spec_pricing(json.dumps(_spec_payload(hole_count=3, slot_count=0)))
        r_3_2 = preview_spec_pricing(json.dumps(_spec_payload(hole_count=3, slot_count=2)))
        r_4_2 = preview_spec_pricing(json.dumps(_spec_payload(hole_count=4, slot_count=2)))
        r_4_3 = preview_spec_pricing(json.dumps(_spec_payload(hole_count=4, slot_count=3)))

        after_count = frappe.db.count("Glass Product Specification")
        self.assertEqual(before_count, after_count, "preview_spec_pricing must never persist specs")
        self.assertFalse(frappe.response.get("docs"), "preview_spec_pricing must never populate response.docs")

        # Verify no mutable input keys are echoed back
        for key in PREVIEW_EXCLUDED_RESULT_KEYS:
            self.assertNotIn(key, r_3_2, f"Mutable input key '{key}' must not be returned by preview")

        self.assertAlmostEqual(flt(r_3_0["amount"]), 129499.98, places=2)
        self.assertAlmostEqual(flt(r_3_2["amount"]), 136500.00, places=2)
        self.assertAlmostEqual(flt(r_3_2["processing_cost_per_piece"]), 16400.00, places=2)
        self.assertAlmostEqual(flt(r_3_2["estimated_cost_per_piece"]), 79518.03, places=2)
        self.assertAlmostEqual(flt(r_4_2["amount"]), 138000.00, places=2)
        self.assertAlmostEqual(flt(r_4_2["processing_cost_per_piece"]), 16900.00, places=2)
        self.assertAlmostEqual(flt(r_4_3["amount"]), 141499.98, places=2)
        self.assertAlmostEqual(flt(r_4_3["processing_cost_per_piece"]), 18100.00, places=2)

    def test_preview_endpoint_preserves_explicit_zero_waste_and_manual_overrides(self):
        prev_default = frappe.db.get_single_value("Glass Factory Settings", "default_waste_percent")
        try:
            frappe.db.set_single_value("Glass Factory Settings", "default_waste_percent", 12.5)
            # Explicit 0 MUST NOT be replaced by 12.5%
            r_zero = preview_spec_pricing(_spec_payload(waste_percent=0))
            self.assertAlmostEqual(flt(r_zero["adjusted_material_cost_per_piece"]), 60000.00, places=2)
            self.assertAlmostEqual(flt(r_zero["estimated_cost_per_piece"]), 76400.00, places=2)

            # Blank waste initializes from Settings
            r_blank = preview_spec_pricing(_spec_payload(waste_percent=""))
            self.assertGreater(flt(r_blank["adjusted_material_cost_per_piece"]), 60000.00)

            # Out-of-range waste returns skipped instead of throwing modal mid-typing
            r_bad = preview_spec_pricing(_spec_payload(waste_percent=100))
            self.assertTrue(r_bad.get("skipped"))

            # Manual selling rate override honored
            r_manual = preview_spec_pricing(_spec_payload(waste_percent=0, manual_selling_rate_per_m2=25000))
            self.assertEqual(r_manual["price_override"], 1)
            self.assertAlmostEqual(flt(r_manual["selling_rate_per_m2"]), 25000.00, places=2)
            self.assertAlmostEqual(flt(r_manual["amount"]), 150000.00, places=2)

            # Manual operation_pricing override honored without altering internal cost
            r_op = preview_spec_pricing(
                _spec_payload(
                    waste_percent=0,
                    operation_pricing=[
                        {
                            "operation": "Hole",
                            "currency": "TZS",
                            "is_overridden": 1,
                            "rate": 2500,
                            "default_rate": 1500,
                            "source": "Manual",
                        }
                    ],
                )
            )
            self.assertAlmostEqual(flt(r_op["amount"]), 139500.00, places=2)
            self.assertAlmostEqual(flt(r_op["processing_cost_per_piece"]), 16400.00, places=2)
        finally:
            frappe.db.set_single_value("Glass Factory Settings", "default_waste_percent", flt(prev_default or 0))

    def test_preview_endpoint_permissions_and_cost_hiding(self):
        orig_user = frappe.session.user
        temp_email = "uat61_sales_tmp@example.com"
        sp = "uat61_perm_sp"
        frappe.db.savepoint(sp)
        try:
            frappe.set_user("Guest")
            with self.assertRaises(frappe.PermissionError):
                preview_spec_pricing(_spec_payload())

            frappe.set_user("Administrator")
            if not frappe.db.exists("User", temp_email):
                user = frappe.get_doc(
                    {
                        "doctype": "User",
                        "email": temp_email,
                        "first_name": "UAT61",
                        "last_name": "Sales",
                        "send_welcome_email": 0,
                        "roles": [{"role": "Glass Sales User"}, {"role": "Sales User"}],
                    }
                )
                user.insert(ignore_permissions=True)
            frappe.set_user(temp_email)
            res = preview_spec_pricing(_spec_payload())
            self.assertAlmostEqual(flt(res["amount"]), 136500.00, places=2)
            for cost_key in (
                "raw_sheet_rate_per_piece",
                "raw_cost_per_m2",
                "raw_cost_per_finished_piece",
                "adjusted_material_cost_per_piece",
                "estimated_cost_per_piece",
                "gross_profit_per_piece",
                "gross_profit_percent",
                "total_gross_profit",
            ):
                self.assertNotIn(cost_key, res, f"Cost key '{cost_key}' leaked to Glass Sales User")
        finally:
            frappe.set_user(orig_user)
            frappe.db.rollback(save_point=sp)

    def test_immediate_save_and_duplicate_persist_latest_values(self):
        sp = "uat61_save_dup_sp"
        frappe.db.savepoint(sp)
        try:
            customer = frappe.db.get_value("Glass Product Specification", "GF-SPEC-2026-00006", "customer")
            doc = frappe.get_doc(
                {
                    "doctype": "Glass Product Specification",
                    "customer": customer,
                    **_spec_payload(hole_count=4, slot_count=3, waste_percent=4.94),
                }
            )
            doc.insert()
            self.assertEqual(doc.hole_count, 4)
            self.assertEqual(doc.slot_count, 3)
            self.assertAlmostEqual(flt(doc.amount), 141499.98, places=2)
            self.assertAlmostEqual(flt(doc.processing_cost_per_piece), 18100.00, places=2)
            self.assertAlmostEqual(flt(doc.waste_percent), 4.94, places=2)
            self.assertTrue(doc.operation_pricing)

            dup = frappe.copy_doc(doc)
            dup.hole_count = 3
            dup.slot_count = 2
            dup.insert()
            self.assertEqual(dup.hole_count, 3)
            self.assertEqual(dup.slot_count, 2)
            self.assertAlmostEqual(flt(dup.amount), 136500.00, places=2)
            self.assertAlmostEqual(flt(dup.processing_cost_per_piece), 16400.00, places=2)
            self.assertAlmostEqual(flt(dup.estimated_cost_per_piece), 79518.03, places=2)
        finally:
            frappe.db.rollback(save_point=sp)

    def test_retained_uat_drafts_00007_00008_and_updated_report_totals(self):
        for expected_name, expected_tag in (
            ("GF-SPEC-2026-00007", "UAT6-Osama-Review"),
            ("GF-SPEC-2026-00008", "UAT6-1-Pricing-Review"),
        ):
            self.assertTrue(frappe.db.exists("Glass Product Specification", expected_name))
            spec = frappe.db.get_value(
                "Glass Product Specification",
                expected_name,
                [
                    "docstatus",
                    "hole_count",
                    "slot_count",
                    "waste_percent",
                    "estimated_cost_per_piece",
                    "amount",
                    "_user_tags",
                ],
                as_dict=True,
            )
            self.assertEqual(spec.docstatus, 0)
            self.assertEqual(spec.hole_count, 3)
            self.assertEqual(spec.slot_count, 2)
            self.assertAlmostEqual(flt(spec.waste_percent), 4.94, places=2)
            self.assertAlmostEqual(flt(spec.estimated_cost_per_piece), 79518.03, places=2)
            self.assertAlmostEqual(flt(spec.amount), 136500.00, places=2)
            self.assertIn(expected_tag, spec._user_tags or "")

        _c, sub_rows, *_ = run_costing_margin({"company": COMPANY, "document_status": "Submitted"})
        _c, draft_rows, *_ = run_costing_margin({"company": COMPANY, "document_status": "Draft"})
        _c, all_rows, *_ = run_costing_margin({"company": COMPANY, "document_status": "All"})

        self.assertEqual(len(sub_rows), 3)
        self.assertAlmostEqual(sum(flt(r["selling_amount"]) for r in sub_rows), 254001.98, places=2)
        self.assertAlmostEqual(sum(flt(r["finished_cost"]) for r in sub_rows), 152551.00, places=2)

        self.assertEqual(len(draft_rows), 3)
        self.assertEqual(
            {r["specification"] for r in draft_rows},
            {"GF-SPEC-2026-00004", "GF-SPEC-2026-00007", "GF-SPEC-2026-00008"},
        )
        self.assertAlmostEqual(sum(flt(r["selling_amount"]) for r in draft_rows), 318000.00, places=2)
        self.assertAlmostEqual(sum(flt(r["finished_cost"]) for r in draft_rows), 189036.06, places=2)

        self.assertEqual(len(all_rows), 6)
        self.assertAlmostEqual(sum(flt(r["selling_amount"]) for r in all_rows), 572001.98, places=2)
        self.assertAlmostEqual(sum(flt(r["finished_cost"]) for r in all_rows), 341587.06, places=2)

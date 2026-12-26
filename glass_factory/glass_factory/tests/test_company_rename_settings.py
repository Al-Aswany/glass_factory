"""Regression: a supported Company rename must not be blocked by Glass Factory Settings ownership checks."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from glass_factory.glass_factory import settings_validation as sv

MODULE = "glass_factory.glass_factory.settings_validation"
WAREHOUSES = {
	"raw_warehouse": "Raw - OLD",
	"cut_wip_warehouse": "Cut - OLD",
	"final_goods_warehouse": "Final - OLD",
	"remnants_warehouse": "Remnant - OLD",
	"scrap_warehouse": "Scrap - OLD",
}


class _Settings(frappe._dict):
	def __init__(self, company, before_company):
		super().__init__(company=company, **WAREHOUSES)
		self._before = frappe._dict(company=before_company) if before_company else None

	def get_doc_before_save(self):
		return self._before


def _exists_factory(companies):
	def _exists(doctype, name=None, *args, **kwargs):
		if doctype == "Company":
			return name in companies
		return True

	return _exists


class TestCompanyRenameSettingsValidation(IntegrationTestCase):
	def _warehouse_errors(self, settings, companies, owner):
		with patch(f"{MODULE}.frappe.db.exists", side_effect=_exists_factory(companies)), patch(
			f"{MODULE}.frappe.db.get_value", return_value=owner
		):
			return sv._validate_warehouses(settings)

	def test_rename_in_progress_detected(self):
		settings = _Settings("NEW CO", "OLD CO")
		with patch(f"{MODULE}.frappe.db.exists", side_effect=_exists_factory({"NEW CO"})):
			self.assertEqual(sv.company_rename_in_progress(settings), "OLD CO")

	def test_mid_rename_old_owner_is_accepted(self):
		settings = _Settings("NEW CO", "OLD CO")
		self.assertEqual(self._warehouse_errors(settings, {"NEW CO"}, "OLD CO"), [])

	def test_mid_rename_new_owner_is_accepted(self):
		settings = _Settings("NEW CO", "OLD CO")
		self.assertEqual(self._warehouse_errors(settings, {"NEW CO"}, "NEW CO"), [])

	def test_switching_to_another_existing_company_still_rejected(self):
		# Old company still exists: this is a company change, not a rename.
		settings = _Settings("NEW CO", "OLD CO")
		errors = self._warehouse_errors(settings, {"NEW CO", "OLD CO"}, "OLD CO")
		self.assertEqual(len(errors), 5)
		self.assertIn("belongs to company", errors[0])

	def test_unrelated_owner_rejected_even_mid_rename(self):
		settings = _Settings("NEW CO", "OLD CO")
		errors = self._warehouse_errors(settings, {"NEW CO", "THIRD CO"}, "THIRD CO")
		self.assertEqual(len(errors), 5)

	def test_no_before_save_keeps_strict_check(self):
		settings = _Settings("NEW CO", None)
		errors = self._warehouse_errors(settings, {"NEW CO"}, "OLD CO")
		self.assertEqual(len(errors), 5)

	def test_capitalization_account_accepted_mid_rename(self):
		settings = _Settings("NEW CO", "OLD CO")
		settings.update(capitalize_processing_costs=1, processing_cost_expense_account="Exp - OLD")

		def fake_account_errors(account, company):
			return [] if company == "OLD CO" else ["wrong company"]

		with patch(f"{MODULE}.frappe.db.exists", side_effect=_exists_factory({"NEW CO"})), patch(
			f"{MODULE}.valuation_account_errors", side_effect=fake_account_errors
		), patch(f"{MODULE}._processing_cost_center_errors", return_value=[]):
			self.assertEqual(sv._validate_processing_cost_capitalization(settings), [])

	def test_capitalization_account_rejected_without_rename(self):
		settings = _Settings("NEW CO", "NEW CO")
		settings.update(capitalize_processing_costs=1, processing_cost_expense_account="Exp - OLD")
		with patch(f"{MODULE}.frappe.db.exists", side_effect=_exists_factory({"NEW CO", "OLD CO"})), patch(
			f"{MODULE}.valuation_account_errors", return_value=["wrong company"]
		), patch(f"{MODULE}._processing_cost_center_errors", return_value=[]):
			self.assertEqual(sv._validate_processing_cost_capitalization(settings), ["wrong company"])

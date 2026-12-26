"""Audited manager override for Glass Factory payment gates (Milestone 2C)."""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, now_datetime

from glass_factory.glass_factory.payment_controls import (
	STAGE_DELIVERY,
	STAGE_PRODUCTION,
	VALID_STAGE_DOCTYPES,
	assert_override_approver,
	collect_document_sales_orders,
	get_payment_control_settings,
	get_sales_order_payment_status,
)


class GlassPaymentOverride(Document):
	def validate(self):
		self._validate_reason()
		self._validate_target_and_stage()
		self._populate_server_fields(is_submit=False)

	def before_submit(self):
		settings = get_payment_control_settings()
		if not cint(settings.get("enable_payment_controls")):
			frappe.throw(_("Payment Controls are currently disabled in Glass Factory Settings."))
		if not cint(settings.get("allow_payment_overrides")):
			frappe.throw(_("Manager payment overrides are disabled in Glass Factory Settings."))
		assert_override_approver(settings)
		self._validate_reason()
		self._validate_target_and_stage(require_draft_target=True)
		self._validate_no_duplicate_active_override()
		self._populate_server_fields(is_submit=True)

	def on_update_after_submit(self):
		frappe.throw(
			_("Submitted Glass Payment Override records are immutable audit entries and cannot be modified.")
		)

	def before_cancel(self):
		settings = get_payment_control_settings()
		assert_override_approver(settings)
		if self.status == "Consumed":
			target_docstatus = (
				frappe.db.get_value(self.consumed_by_doctype, self.consumed_by_document, "docstatus")
				if self.consumed_by_doctype and self.consumed_by_document
				else None
			)
			if cint(target_docstatus) == 1:
				frappe.throw(
					_(
						"Cannot cancel Glass Payment Override {0} because it has already been consumed by "
						"submitted {1} {2}."
					).format(self.name, self.consumed_by_doctype, self.consumed_by_document)
				)
		self.db_set("status", "Cancelled", update_modified=False)

	def on_trash(self):
		if cint(self.docstatus) != 0 or self.status in ("Approved", "Consumed"):
			frappe.throw(
				_("Submitted or consumed Glass Payment Override audit records cannot be deleted.")
			)

	def _validate_reason(self):
		reason = (self.reason or "").strip()
		if not reason:
			frappe.throw(_("A non-empty justification Reason is required for a payment override."))
		self.reason = reason

	def _validate_target_and_stage(self, *, require_draft_target: bool = False):
		if self.override_stage not in VALID_STAGE_DOCTYPES:
			frappe.throw(
				_("Override Stage must be either {0} or {1}.").format(STAGE_PRODUCTION, STAGE_DELIVERY)
			)

		allowed_doctypes = VALID_STAGE_DOCTYPES[self.override_stage]
		if self.reference_doctype not in allowed_doctypes:
			frappe.throw(
				_("Override Stage {0} only supports reference DocType(s): {1}.").format(
					self.override_stage, ", ".join(allowed_doctypes)
				)
			)

		if not self.sales_order or not frappe.db.exists("Sales Order", self.sales_order):
			frappe.throw(_("Sales Order {0} does not exist.").format(self.sales_order or ""))

		so_row = frappe.db.get_value(
			"Sales Order",
			self.sales_order,
			["company", "customer", "docstatus", "currency"],
			as_dict=True,
		)
		if cint(so_row.docstatus) != 1:
			frappe.throw(
				_("Sales Order {0} must be submitted before requesting or approving a payment override.").format(
					self.sales_order
				)
			)

		if not self.reference_document or not frappe.db.exists(self.reference_doctype, self.reference_document):
			frappe.throw(
				_("{0} {1} does not exist.").format(self.reference_doctype, self.reference_document or "")
			)

		target_doc = frappe.get_doc(self.reference_doctype, self.reference_document)
		if target_doc.docstatus == 2:
			frappe.throw(
				_("Cannot create or approve a payment override for cancelled {0} {1}.").format(
					self.reference_doctype, self.reference_document
				)
			)
		if require_draft_target and target_doc.docstatus != 0:
			frappe.throw(
				_("{0} {1} must be in Draft state to approve a new payment override.").format(
					self.reference_doctype, self.reference_document
				)
			)

		if self.reference_doctype == "Sales Invoice" and not cint(target_doc.get("update_stock")):
			frappe.throw(
				_("Sales Invoice {0} does not update stock and does not require a delivery payment override.").format(
					self.reference_document
				)
			)

		if target_doc.get("company") and target_doc.company != so_row.company:
			frappe.throw(
				_("{0} {1} belongs to company {2}, not Sales Order company {3}.").format(
					self.reference_doctype, self.reference_document, target_doc.company, so_row.company
				)
			)

		linked_orders = collect_document_sales_orders(target_doc)
		if self.sales_order not in linked_orders:
			frappe.throw(
				_("{0} {1} is not linked to Sales Order {2}.").format(
					self.reference_doctype, self.reference_document, self.sales_order
				)
			)

		# Authoritatively derive company and customer from the Sales Order
		self.company = so_row.company
		self.customer = so_row.customer

	def _validate_no_duplicate_active_override(self):
		existing = frappe.db.get_value(
			"Glass Payment Override",
			{
				"sales_order": self.sales_order,
				"override_stage": self.override_stage,
				"reference_doctype": self.reference_doctype,
				"reference_document": self.reference_document,
				"docstatus": 1,
				"status": "Approved",
				"name": ["!=", self.name or ""],
			},
			"name",
		)
		if existing:
			frappe.throw(
				_(
					"An active Approved Glass Payment Override ({0}) already exists for "
					"{1} {2} on Sales Order {3} ({4})."
				).format(
					existing,
					self.reference_doctype,
					self.reference_document,
					self.sales_order,
					self.override_stage,
				)
			)

	def _populate_server_fields(self, *, is_submit: bool):
		"""Server-authoritative population of financial snapshot and audit metadata.

		Never trusts client-supplied financial numbers, status, or approval/consumption fields.
		"""
		status_data = get_sales_order_payment_status(self.sales_order)
		if status_data.get("ambiguous_allocation"):
			frappe.throw(
				status_data.get("ambiguity_error")
				or _("Cannot approve payment override while payment allocation is ambiguous.")
			)

		self.currency = status_data["currency"]
		self.sales_order_total = flt(status_data["order_total"])
		self.policy_source_at_approval = status_data.get("policy_source") or ""

		if self.override_stage == STAGE_PRODUCTION:
			self.required_payment_percent = flt(status_data["production_required_percentage"])
			self.required_payment_amount = flt(status_data["production_required_amount"])
			self.shortfall_at_approval = flt(status_data["production_shortfall"])
		else:
			self.required_payment_percent = flt(status_data["delivery_required_percentage"])
			self.required_payment_amount = flt(status_data["delivery_required_amount"])
			self.shortfall_at_approval = flt(status_data["delivery_shortfall"])

		self.paid_amount_at_approval = flt(status_data["paid_amount"])

		# Preserve original requester from DB on draft edits; set fresh on insert.
		existing_req = (
			frappe.db.get_value("Glass Payment Override", self.name, ["requested_by", "requested_on"], as_dict=True)
			if not self.is_new() and self.name and frappe.db.exists("Glass Payment Override", self.name)
			else None
		)
		if existing_req and existing_req.requested_by:
			self.requested_by = existing_req.requested_by
			self.requested_on = existing_req.requested_on
		else:
			self.requested_by = frappe.session.user
			self.requested_on = now_datetime()

		# Always clear consumption fields on draft/submit (only transactional consumption sets them).
		self.consumed_by_doctype = None
		self.consumed_by_document = None
		self.consumed_on = None

		if is_submit:
			self.approved_by = frappe.session.user
			self.approved_on = now_datetime()
			self.status = "Approved"
		else:
			self.approved_by = None
			self.approved_on = None
			self.status = "Pending Approval"

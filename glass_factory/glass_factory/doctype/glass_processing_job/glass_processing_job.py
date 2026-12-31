"""Manual Glass Processing Job controller for Phase 0."""

from __future__ import annotations

import frappe
from frappe.model.document import Document
from frappe.utils import cint, flt

from glass_factory.glass_factory.authorization import require_doc_permission, require_stock_movement_authority
from glass_factory.glass_factory.cutting_execution import (
	accepted_cut_wip_qty_by_so_item,
	allocated_processing_qty_by_so_item,
	is_whole_positive_int,
)
from glass_factory.glass_factory.selling_uom import sales_order_item_pieces
from glass_factory.glass_factory.settings_validation import assert_operating_company
from glass_factory.glass_factory.stock_movements import (
	CUTTING_FLOW,
	PROCESSING_FLOW,
	assert_job_cancel_allowed,
	clear_cancelled_link,
	guard_linked_movement,
	lock_job,
	mark_posted_after_submit,
	output_qty_by_sales_order_item,
	submitted_movements,
)
from glass_factory.glass_factory.stock_posting import build_processing_repack

OPERATION_LABELS = {
	"POL": "Polishing",
	"BEV": "Beveling",
	"HOL": "Drilling",
	"SHOL": "Special Hole",
	"SLT": "Slotting",
	"SSLT": "Special Slot",
	"TMP": "Tempering",
	"SBL": "Sandblasting",
	"LAM": "Laminating",
}


class GlassProcessingJob(Document):
	def validate(self):
		self._validate_company_consistency()
		self._validate_inputs_outputs()

	def before_submit(self):
		if not (self.get("inputs") or []):
			frappe.throw("Add at least one Cut WIP input row before submitting the Glass Processing Job.")
		if not (self.get("outputs") or []):
			frappe.throw("Add at least one Final output row before submitting the Glass Processing Job.")

	def _validate_company_consistency(self):
		expected_company = None
		if self.cutting_job:
			cj_company = frappe.db.get_value("Cutting Job", self.cutting_job, "company")
			if cj_company:
				expected_company = cj_company
				if not self.company:
					self.company = cj_company
				elif self.company != cj_company:
					frappe.throw(
						f"Glass Processing Job company {self.company} does not match "
						f"Cutting Job {self.cutting_job} company {cj_company}."
					)

		so_companies: set[str] = set()
		for row in list(self.get("inputs") or []) + list(self.get("outputs") or []):
			if row.sales_order:
				so_company = frappe.db.get_value("Sales Order", row.sales_order, "company")
				if so_company:
					so_companies.add(so_company)

		if len(so_companies) > 1:
			frappe.throw(
				"Cannot combine Sales Orders from different companies in one Glass Processing Job: "
				+ ", ".join(sorted(so_companies))
				+ "."
			)

		if so_companies:
			so_company = next(iter(so_companies))
			if expected_company and expected_company != so_company:
				frappe.throw(
					f"Glass Processing Job Sales Order company {so_company} does not match "
					f"Cutting Job company {expected_company}."
				)
			if not self.company:
				self.company = so_company
			elif self.company != so_company:
				frappe.throw(
					f"Glass Processing Job company {self.company} does not match Sales Order company {so_company}."
				)

		if self.company:
			assert_operating_company(self.company, context=f"Glass Processing Job {self.name or ''}".strip())
			for label, rows in (("Input", self.get("inputs") or []), ("Output", self.get("outputs") or [])):
				for row in rows:
					if row.warehouse:
						wh_company = frappe.db.get_value("Warehouse", row.warehouse, "company")
						if wh_company and wh_company != self.company:
							frappe.throw(
								f"{label} row {row.idx}: warehouse {row.warehouse} belongs to company {wh_company}, "
								f"not Glass Processing Job company {self.company}."
							)

	@frappe.whitelist()
	def before_insert(self):
		if self.get("amended_from"):
			self.status = "Ready for Processing"
			self.linked_stock_entry = None
			for op in self.get("operations") or []:
				op.status = "Pending"

	def before_cancel(self):
		lock_job("Glass Processing Job", self.name)
		if self.cutting_job and frappe.db.exists("Cutting Job", self.cutting_job):
			lock_job("Cutting Job", self.cutting_job)
		assert_job_cancel_allowed(self)

	def on_cancel(self):
		from glass_factory.glass_factory.manufacturing_cancellation import (
			record_cancellation_audit,
			release_processing_job_references_on_cancel,
		)

		self.ignore_linked_doctypes = ("Cutting Job", "Stock Entry")
		self.db_set("status", "Cancelled")
		release_processing_job_references_on_cancel(self)
		record_cancellation_audit(
			self,
			parent_doctype="Cutting Job" if self.cutting_job else None,
			parent_name=self.cutting_job,
			reason=getattr(frappe.flags, "gf_cancel_reason", None),
		)

	@frappe.whitelist()
	def create_repack_stock_entry(self):
		if self.docstatus != 1:
			frappe.throw("Submit the Processing Job before creating a final stock movement.")
		self._validate_operations_completed()
		require_stock_movement_authority(self, PROCESSING_FLOW)
		locked = lock_job(self.doctype, self.name)
		linked = guard_linked_movement(locked, flow=PROCESSING_FLOW)
		if linked:
			return {"stock_entry": linked, "message": "Existing final stock movement kept."}
		se = build_processing_repack(locked)
		se.insert(ignore_permissions=True)
		locked.db_set("linked_stock_entry", se.name)
		if locked.status != "Final Stock Posted":
			locked.db_set("status", "Processing In Progress")
		self.reload()  # the job was changed through the locked copy; hand the caller the committed state
		return {"message": "Draft final stock movement created.", "stock_entry": se.name}

	@frappe.whitelist()
	def submit_repack_stock_entry(self):
		if self.docstatus != 1:
			frappe.throw("Submit the Processing Job before posting a final stock movement.")
		self._validate_operations_completed()
		require_stock_movement_authority(self, PROCESSING_FLOW)
		locked = lock_job(self.doctype, self.name)
		if not locked.linked_stock_entry:
			self.create_repack_stock_entry()
			locked = lock_job(self.doctype, self.name)
		linked = guard_linked_movement(locked, flow=PROCESSING_FLOW)
		se = frappe.get_doc("Stock Entry", linked)
		if se.docstatus == 0:
			se.submit()
			se.reload()
		if se.docstatus != 1:
			frappe.throw(
				f"Stock Entry {se.name} is not submitted, so the Processing Job was not marked as posted."
			)
		for row in locked.get("outputs") or []:
			if row.sales_order_item:
				self._update_so_item(row.sales_order_item, {"gf_processing_job": locked.name})
		mark_posted_after_submit(locked, se.name)
		self.reload()  # the job was changed through the locked copy; hand the caller the committed state
		return {"message": "Final stock movement submitted.", "stock_entry": se.name}

	@frappe.whitelist()
	def recover_cancelled_stock_movement(self):
		"""Clear a cancelled movement link. Does not create a replacement Stock Entry."""
		cancelled_name = clear_cancelled_link(self, flow=PROCESSING_FLOW)
		return {
			"message": (
				f"Cancelled Stock Entry {cancelled_name} was unlinked. "
				"Create a new final stock movement when you are ready to post again."
			),
			"stock_entry": cancelled_name,
		}

	@frappe.whitelist()
	def complete_job(self):
		if self.status != "Final Stock Posted":
			frappe.throw("Submit the final stock movement before completing the Processing Job.")
		require_doc_permission(self, "write")
		self.status = "Completed"
		self.save(ignore_permissions=True)
		return {"message": "Glass Processing Job completed."}

	@frappe.whitelist()
	def get_valid_actions(self):
		return get_valid_actions_for_doc(self)

	@frappe.whitelist()
	def run_action(self, action: str):
		valid_actions = {row["action"]: row for row in get_valid_actions_for_doc(self)}
		if action not in valid_actions:
			frappe.throw("This action is not valid for the current Processing Job status.")

		if action.startswith("start_operation::"):
			return self._set_operation_status(action.split("::", 1)[1], "In Progress")
		if action.startswith("complete_operation::"):
			return self._set_operation_status(action.split("::", 1)[1], "Completed")
		if action == "create_final_stock_movement":
			return self.create_repack_stock_entry()
		if action == "submit_final_stock_movement":
			return self.submit_repack_stock_entry()
		if action == "recover_cancelled_movement":
			return self.recover_cancelled_stock_movement()
		if action == "complete_job":
			return self.complete_job()

		frappe.throw("Unsupported Processing Job action.")

	def _set_operation_status(self, row_name: str, status: str):
		require_doc_permission(self, "write")
		for row in self.operations:
			if row.name != row_name:
				continue
			row.status = status
			self.status = "Processing In Progress"
			self.save(ignore_permissions=True)
			return {"message": f"{_operation_label(row)} marked {status}."}
		frappe.throw("Processing operation was not found.")

	def _validate_inputs_outputs(self):
		output_by_so_item = {}
		for row in self.outputs:
			if flt(row.qty) <= 0:
				frappe.throw(f"Output row {row.idx}: quantity must be greater than zero.")
			if not is_whole_positive_int(row.qty):
				frappe.throw(f"Output row {row.idx}: physical glass piece quantity ({row.qty}) must be a positive whole integer.")
			so_item = frappe.db.get_value(
				"Sales Order Item",
				row.sales_order_item,
				["item_code", "gf_final_item"],
				as_dict=True,
			)
			if so_item and row.final_item != (so_item.gf_final_item or so_item.item_code):
				frappe.throw(f"Output row {row.idx}: final Item must match Sales Order Item.")
			output_by_so_item[row.sales_order_item] = output_by_so_item.get(row.sales_order_item, 0) + flt(row.qty)
			# Output is a piece count; the Sales Order row may be sold in m², so compare in pieces.
			if so_item and flt(output_by_so_item[row.sales_order_item], 3) > flt(
				sales_order_item_pieces(row.sales_order_item), 3
			):
				frappe.throw(f"Output row {row.idx}: output quantity exceeds Sales Order quantity.")

		input_by_so_item = {}
		for row in self.inputs:
			if flt(row.qty) <= 0:
				frappe.throw(f"Input row {row.idx}: quantity must be greater than zero.")
			if not is_whole_positive_int(row.qty):
				frappe.throw(f"Input row {row.idx}: physical glass piece quantity ({row.qty}) must be a positive whole integer.")
			input_by_so_item[row.sales_order_item] = input_by_so_item.get(row.sales_order_item, 0) + flt(row.qty)

		for so_item, output_qty in output_by_so_item.items():
			if output_qty > input_by_so_item.get(so_item, 0):
				frappe.throw(f"Output quantity for Sales Order Item {so_item} exceeds Cut WIP input quantity.")

		if self.cutting_job and frappe.db.exists("Cutting Job", self.cutting_job):
			cj = frappe.get_doc("Cutting Job", self.cutting_job)
			if cint(cj.docstatus) != 1:
				frappe.throw(
					f"Cutting Job {self.cutting_job} must be submitted before creating or saving a Glass Processing Job."
				)
			repack1_movements = submitted_movements(flow=CUTTING_FLOW, cutting_job=self.cutting_job)
			if not repack1_movements:
				frappe.throw(
					f"Cannot save Glass Processing Job linked to Cutting Job {self.cutting_job}: "
					"submit the cutting stock movement (Repack #1) posting eligible Cut WIP first. "
					"There is no submitted cutting stock movement yet."
				)
			accepted_map = accepted_cut_wip_qty_by_so_item(cj)
			other_alloc_map = allocated_processing_qty_by_so_item(
				self.cutting_job,
				exclude_processing_job=self.name,
			)
			posted_map = output_qty_by_sales_order_item(
				flow=CUTTING_FLOW,
				cutting_job=self.cutting_job,
				job=cj,
			)
			eligible_by_soi: dict[str, float] = {}
			for soi in set(accepted_map) | set(posted_map):
				if not soi:
					continue
				eligible_by_soi[soi] = min(flt(accepted_map.get(soi, 0.0)), flt(posted_map.get(soi, 0.0)))
			total_eligible = sum(eligible_by_soi.values())
			if total_eligible <= 1e-6:
				frappe.throw(
					f"Cannot save Glass Processing Job linked to Cutting Job {self.cutting_job}: "
					"Cutting Job has zero eligible posted Cut WIP pieces."
				)
			remaining_total = sum(
				max(0.0, flt(qty) - flt(other_alloc_map.get(soi, 0.0)))
				for soi, qty in eligible_by_soi.items()
			)
			if remaining_total <= 1e-6:
				frappe.throw(
					f"Cannot save Glass Processing Job linked to Cutting Job {self.cutting_job}: "
					"all eligible posted Cut WIP pieces are already allocated to existing Processing Jobs."
				)
			if not (self.get("inputs") or []):
				frappe.throw(
					f"Cannot save an empty Glass Processing Job linked to Cutting Job {self.cutting_job}: "
					"add at least one eligible Cut WIP input row or use Start Processing after Repack #1 is submitted."
				)
			for so_item, cur_qty in input_by_so_item.items():
				if not so_item:
					continue
				accepted_limit = flt(accepted_map.get(so_item, 0.0))
				other_used = flt(other_alloc_map.get(so_item, 0.0))
				if other_used + cur_qty > accepted_limit + 1e-6:
					frappe.throw(
						f"Input quantity for Sales Order Item {so_item} ({other_used + cur_qty:g}) exceeds "
						f"accepted Cut WIP quantity ({accepted_limit:g}) on Cutting Job {self.cutting_job}."
					)
				posted_limit = flt(posted_map.get(so_item, 0.0))
				if posted_limit <= 0:
					frappe.throw(
						f"Cannot process Cut WIP for Sales Order Item {so_item}: Cutting Job {self.cutting_job} "
						"has no submitted cutting stock movement (Repack #1) posting Cut WIP yet."
					)
				if other_used + cur_qty > posted_limit + 1e-6:
					frappe.throw(
						f"Input quantity for Sales Order Item {so_item} ({other_used + cur_qty:g}) exceeds "
						f"posted Cut WIP quantity ({posted_limit:g}) from Repack #1."
					)

	def _validate_operations_completed(self):
		for row in self.operations:
			if row.status != "Completed":
				frappe.throw("Complete all processing operations before creating the final stock movement.")

	def _update_so_item(self, row_name, values):
		for fieldname, value in values.items():
			frappe.db.set_value("Sales Order Item", row_name, fieldname, value, update_modified=False)


def get_valid_actions_for_doc(doc) -> list[dict[str, str]]:
	"""Return the operation-driven next actions for a Processing Job."""
	if doc.docstatus != 1 or doc.status in ("Completed", "Cancelled"):
		return []

	for row in doc.get("operations") or []:
		if row.status == "In Progress":
			return [{"action": f"complete_operation::{row.name}", "label": f"Complete {_operation_label(row)}"}]

	for row in doc.get("operations") or []:
		if row.status in ("", "Pending"):
			return [{"action": f"start_operation::{row.name}", "label": f"Start {_operation_label(row)}"}]

	if not doc.get("linked_stock_entry"):
		return [{"action": "create_final_stock_movement", "label": "Create Final Stock Movement"}]
	if _movement_state(doc) == 2:
		return [{"action": "recover_cancelled_movement", "label": "Recover Cancelled Movement"}]
	if doc.status != "Final Stock Posted":
		return [{"action": "submit_final_stock_movement", "label": "Submit Final Stock Movement"}]
	return [{"action": "complete_job", "label": "Complete Job"}]


def _movement_state(doc) -> int | None:
	"""Docstatus of the linked movement. Unsaved test docs are treated as drafts."""
	explicit = doc.get("_movement_docstatus") if hasattr(doc, "get") else None
	if explicit not in (None, ""):
		return cint(explicit)
	linked = doc.get("linked_stock_entry") if hasattr(doc, "get") else None
	if not linked:
		return None
	if doc.get("doctype") != "Glass Processing Job" or not doc.get("name"):
		return 0
	value = frappe.db.get_value("Stock Entry", linked, "docstatus")
	if value is None:
		return 0
	return cint(value)


def _operation_label(operation_row) -> str:
	if hasattr(operation_row, "get"):
		label = operation_row.get("operation_label")
		if label:
			return label
		operation = operation_row.get("operation")
	else:
		label = getattr(operation_row, "operation_label", None)
		if label:
			return label
		operation = getattr(operation_row, "operation", None)
	return OPERATION_LABELS.get(operation, operation or "Operation")


@frappe.whitelist()
def resolve_empty_legacy_processing_draft(
	processing_job_name: str,
	action: str = "unlink",
	reason: str | None = None,
) -> dict:
	"""Authorized resolution path for an empty historical draft Processing Job.

	Supports ``action='unlink'`` (clears ``cutting_job`` so the draft remains as an
	unlinked historical record) or ``action='delete'`` (deletes the empty draft).
	Never affects populated, linked-stock, or submitted Processing Jobs.
	"""
	from frappe.utils import now_datetime

	from glass_factory.glass_factory.manufacturing_cancellation import is_empty_legacy_processing_draft

	if action not in ("unlink", "delete"):
		frappe.throw("Resolution action must be 'unlink' or 'delete'.")
	if not frappe.db.exists("Glass Processing Job", processing_job_name):
		frappe.throw(f"Glass Processing Job {processing_job_name} was not found.")
	if not is_empty_legacy_processing_draft(processing_job_name):
		frappe.throw(
			f"Glass Processing Job {processing_job_name} is not an empty legacy draft "
			"(it has inputs, outputs, operations, a stock entry, or is not in Draft status)."
		)

	doc = frappe.get_doc("Glass Processing Job", processing_job_name)
	prev_cj = doc.cutting_job
	user = frappe.session.user or "Administrator"
	ts = str(now_datetime())
	clean_reason = str(reason or "").strip()
	audit_msg = f"[Empty Legacy Draft Resolved: {action}] {doc.name}"
	if prev_cj:
		audit_msg += f" (previously linked to Cutting Job {prev_cj})"
	audit_msg += f" by {user} at {ts}."
	if clean_reason:
		audit_msg += f" Reason: {clean_reason}"

	if action == "unlink":
		require_doc_permission(doc, "write")
		doc.cutting_job = None
		doc.save(ignore_permissions=True)
		doc.add_comment("Info", audit_msg)
		if prev_cj and frappe.db.exists("Cutting Job", prev_cj):
			frappe.get_doc("Cutting Job", prev_cj).add_comment("Info", audit_msg)
		return {
			"ok": True,
			"action": "unlink",
			"processing_job": doc.name,
			"previous_cutting_job": prev_cj,
			"message": f"Empty legacy draft {doc.name} unlinked from {prev_cj or 'Cutting Job'}.",
		}

	require_doc_permission(doc, "delete")
	if prev_cj and frappe.db.exists("Cutting Job", prev_cj):
		frappe.get_doc("Cutting Job", prev_cj).add_comment("Info", audit_msg)
	frappe.delete_doc("Glass Processing Job", doc.name)
	return {
		"ok": True,
		"action": "delete",
		"processing_job": processing_job_name,
		"previous_cutting_job": prev_cj,
		"message": f"Empty legacy draft {processing_job_name} deleted.",
	}

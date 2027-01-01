"""Manual Cutting Job controller for Phase 0 glass MVP."""

from __future__ import annotations

import json

import frappe
from frappe.model.document import Document
from frappe.utils import cint, flt, now_datetime

from glass_factory.glass_factory.authorization import (
	require_doc_permission,
	require_doctype_permission,
	require_stock_movement_authority,
)
from glass_factory.glass_factory.cutting_area import (
	AREA_BALANCE_TOLERANCE_M2,
	AREA_RECONCILIATION_FIELDS,
	compute_cutting_job_area_balance,
	compute_historical_cutting_job_area_balance,
	fetch_submitted_cutting_se_details_for_job,
	is_demand_only_planning_draft,
	is_missing_qty,
	needs_historical_area_reconciliation,
)
from glass_factory.glass_factory.cutting_execution import (
	EXECUTION_STATUS_CONFIRMED,
	EXECUTION_STATUS_IN_PROGRESS,
	EXECUTION_STATUS_NOT_STARTED,
	allocated_processing_qty_by_so_item,
	assert_execution_confirmed_for_posting,
	build_execution_audit_comment,
	consumed_demand_for_sales_order_item,
	eligible_processing_qty_for_piece,
	guard_server_managed_execution_fields,
	is_whole_nonnegative_int,
	lock_sales_order_items,
	sync_execution_totals_on_job,
)
from glass_factory.glass_factory.cutting_execution import (
	confirm_cutting_execution as _api_confirm_cutting_execution,
)
from glass_factory.glass_factory.cutting_execution import get_execution_summary as _api_get_execution_summary
from glass_factory.glass_factory.cutting_execution import (
	initialize_actual_execution as _api_initialize_actual_execution,
)
from glass_factory.glass_factory.cutting_execution import (
	reopen_cutting_execution as _api_reopen_cutting_execution,
)
from glass_factory.glass_factory.item_resolver import get_item_glass_meta, item_role
from glass_factory.glass_factory.selling_uom import row_pieces, sales_order_item_pieces
from glass_factory.glass_factory.settings_validation import assert_operating_company, get_raw_warehouse
from glass_factory.glass_factory.spec_production import (
	build_cutting_piece_from_so_item,
	build_processing_input_row,
	build_processing_operations_from_piece,
	build_processing_output_row,
	is_glass_production_row,
	piece_has_processing,
	resolve_processing_job_customer,
	sales_order_has_glass_production_items,
)
from glass_factory.glass_factory.stock_movements import (
	CUTTING_FLOW,
	assert_job_cancel_allowed,
	clear_cancelled_link,
	guard_linked_movement,
	lock_job,
	mark_posted_after_submit,
	movement_docstatus,
	output_qty_by_sales_order_item,
)
from glass_factory.glass_factory.stock_posting import build_cutting_repack


class CuttingJob(Document):
	def onload(self):
		# Hydrate read-only display values for historical submitted jobs without writing to DB.
		if needs_historical_area_reconciliation(self):
			se_details = fetch_submitted_cutting_se_details_for_job(self.name)
			bal = compute_historical_cutting_job_area_balance(self, se_details=se_details)
			for fieldname in AREA_RECONCILIATION_FIELDS:
				if self.meta.has_field(fieldname):
					self.set(fieldname, bal[fieldname])
			sheets = self.get("source_sheets") or []
			if (
				len(sheets) == 1
				and flt(bal.get("calculated_waste_area_m2")) > 0
				and flt(sheets[0].get("calculated_waste_area_m2")) == 0
				and hasattr(sheets[0], "meta")
				and sheets[0].meta.has_field("calculated_waste_area_m2")
			):
				sheets[0].calculated_waste_area_m2 = bal["calculated_waste_area_m2"]

	def before_insert(self):
		if self.get("amended_from"):
			self.status = "Planned" if self.get("pieces") else "Draft"
			self.linked_stock_entry = None
			self.linked_processing_job = None
			self.posted_scrap_area_m2 = 0
			self.area_reconciliation_diff_m2 = 0
			# Clear transient OPT-2 references on amend so the new job starts clean.
			for fieldname in (
				"current_optimization_run",
				"active_cutting_plan",
				"applied_cutting_plan",
				"applied_plan_revision",
				"cutting_plan_status",
				"cutting_plan_fingerprint",
				"applied_rows_digest",
				"gf_reconciled_sources_snapshot_json",
				"cutting_plan_yield_pct",
				"cutting_plan_utilization_pct",
			):
				if self.meta.has_field(fieldname):
					self.set(fieldname, "None" if fieldname == "cutting_plan_status" else (0 if fieldname in ("applied_plan_revision", "cutting_plan_yield_pct", "cutting_plan_utilization_pct") else None))

			# Clear transient OPT-2.5 actual execution references/totals on amend.
			for fieldname in (
				"execution_status",
				"execution_confirmed_by",
				"execution_confirmed_on",
				"execution_remarks",
				"execution_fingerprint",
				"total_planned_qty",
				"total_actual_cut_qty",
				"total_broken_qty",
				"total_remaining_qty",
				"total_unaccounted_qty",
				"total_actual_cut_area_m2",
				"total_broken_area_m2",
				"total_actual_remnant_area_m2",
				"total_kerf_trim_waste_m2",
				"total_lost_remnant_area_m2",
				"total_other_scrap_area_m2",
				"total_irrecoverable_waste_m2",
			):
				if self.meta.has_field(fieldname):
					val = (
						EXECUTION_STATUS_NOT_STARTED
						if fieldname == "execution_status"
						else (0.0 if fieldname.startswith("total_") else None)
					)
					self.set(fieldname, val)
			if self.meta.has_field("actual_remnants"):
				self.set("actual_remnants", [])
			if self.meta.has_field("piece_sheet_allocations"):
				self.set("piece_sheet_allocations", [])

	def validate(self):
		guard_server_managed_execution_fields(self)
		if cint(self.docstatus) == 0 and self.meta.has_field("execution_status") and not self.get("execution_status"):
			self.execution_status = EXECUTION_STATUS_NOT_STARTED
		self._validate_sales_orders()
		self._validate_company_consistency()
		self._validate_pieces()
		self._validate_assignment_limits()
		self._validate_source_sheets()
		self._validate_opt2_integrity()
		self._sync_area_reconciliation()

	def before_submit(self):
		if not (self.get("pieces") or []):
			frappe.throw("Add at least one cutting piece before submitting the Cutting Job.")
		if not (self.get("source_sheets") or []):
			frappe.throw("Add at least one source sheet before submitting the Cutting Job.")
		for row in self.get("pieces") or []:
			assigned = flt(row.get("qty_required")) if is_missing_qty(row.get("qty_assigned")) else flt(row.get("qty_assigned"))
			if assigned <= 0:
				frappe.throw(f"Piece row {row.idx}: assigned quantity must be greater than zero before submission.")
		if self.meta.has_field("execution_status") and self.get("execution_status") != EXECUTION_STATUS_CONFIRMED:
			frappe.throw(
				"Confirm Actual Cutting Execution before submitting the Cutting Job "
				f"(current status: {self.get('execution_status') or EXECUTION_STATUS_NOT_STARTED})."
			)
		assert_execution_confirmed_for_posting(self)
		self._sync_area_reconciliation()
		from glass_factory.glass_factory.optimization.lifecycle import assert_cutting_job_handoff_valid

		assert_cutting_job_handoff_valid(self)

	def _validate_opt2_integrity(self):
		from glass_factory.glass_factory.optimization.lifecycle import validate_cutting_job_opt2_integrity

		validate_cutting_job_opt2_integrity(self, for_handoff=False)

	def before_cancel(self):
		lock_job("Cutting Job", self.name)
		so_items = [row.sales_order_item for row in self.get("pieces") or [] if row.get("sales_order_item")]
		if so_items:
			lock_sales_order_items(so_items)
		assert_job_cancel_allowed(self)

	def on_cancel(self):
		from glass_factory.glass_factory.manufacturing_cancellation import (
			record_cancellation_audit,
			release_cutting_job_references_on_cancel,
		)

		self.ignore_linked_doctypes = ("Glass Payment Override", "Stock Entry", "Glass Processing Job")
		self.db_set("status", "Cancelled")
		release_cutting_job_references_on_cancel(self)
		record_cancellation_audit(self, reason=getattr(frappe.flags, "gf_cancel_reason", None))

	def _sync_area_reconciliation(self):
		if not self.get("source_sheets") and not self.get("pieces"):
			if self.meta.has_field("total_raw_area_m2"):
				self.total_raw_area_m2 = 0.0
				self.total_produced_area_m2 = 0.0
				self.total_remnant_area_m2 = 0.0
				self.calculated_waste_area_m2 = 0.0
				self.area_reconciliation_diff_m2 = 0.0
			if self.meta.has_field("total_required_area_m2"):
				self.total_required_area_m2 = 0.0
			return
		bal = compute_cutting_job_area_balance(self)
		if self.meta.has_field("total_required_area_m2"):
			self.total_required_area_m2 = bal["total_required_area_m2"]
		if self.meta.has_field("total_raw_area_m2"):
			self.total_raw_area_m2 = bal["total_raw_area_m2"]
			self.total_produced_area_m2 = bal["total_produced_area_m2"]
			self.total_remnant_area_m2 = bal["total_remnant_area_m2"]
			self.calculated_waste_area_m2 = bal["calculated_waste_area_m2"]
			if self.get("posted_scrap_area_m2") and cint(self.docstatus) == 1:
				self.area_reconciliation_diff_m2 = flt(
					bal["calculated_waste_area_m2"] - flt(self.posted_scrap_area_m2), 6
				)
			else:
				self.area_reconciliation_diff_m2 = bal["area_reconciliation_diff_m2"]

		if bal.get("is_demand_only_draft"):
			return

		exec_status = str(self.get("execution_status") or "")
		if exec_status in (EXECUTION_STATUS_IN_PROGRESS, EXECUTION_STATUS_CONFIRMED):
			sync_execution_totals_on_job(
				self,
				strict_for_confirm=(exec_status == EXECUTION_STATUS_CONFIRMED),
			)
			# Keep planning source_sheets/optimization_* untouched when execution is active.
			return

		sheets = self.get("source_sheets") or []
		if len(sheets) == 1:
			src = sheets[0]
			prev_calc = flt(src.get("calculated_waste_area_m2"), 6)
			new_calc = bal["calculated_waste_area_m2"]
			if hasattr(src, "meta") and src.meta.has_field("calculated_waste_area_m2"):
				src.calculated_waste_area_m2 = new_calc
			cur_scrap = flt(src.get("scrap_qty"), 6)
			scrap_was_auto = (
				cur_scrap <= 0
				or (prev_calc > 0 and abs(cur_scrap - prev_calc) <= 1e-6)
			)
			# Auto-fill or track calculated waste when user hasn't entered a manual override.
			if (
				new_calc > AREA_BALANCE_TOLERANCE_M2
				and scrap_was_auto
				and self.get("optimization_status") != "Imported"
			):
				src.scrap_qty = new_calc
				if self.meta.has_field("area_reconciliation_diff_m2"):
					self.area_reconciliation_diff_m2 = 0.0

		if not sheets:
			if (
				bal["total_produced_area_m2"] > AREA_BALANCE_TOLERANCE_M2
				or bal["total_remnant_area_m2"] > AREA_BALANCE_TOLERANCE_M2
				or bal["entered_scrap_area_m2"] > AREA_BALANCE_TOLERANCE_M2
				or self.get("applied_cutting_plan")
				or self.get("optimization_status") == "Imported"
				or cint(self.docstatus) == 1
			):
				frappe.throw(
					f"Area balance error: Produced ({bal['total_produced_area_m2']:.6f} m²) + "
					f"Remnant ({bal['total_remnant_area_m2']:.6f} m²) exceeds Raw Input "
					f"({bal['total_raw_area_m2']:.6f} m²)."
				)
			return

		if bal["calculated_waste_area_m2"] < -AREA_BALANCE_TOLERANCE_M2:
			frappe.throw(
				f"Area balance error: Produced ({bal['total_produced_area_m2']:.6f} m²) + "
				f"Remnant ({bal['total_remnant_area_m2']:.6f} m²) exceeds Raw Input "
				f"({bal['total_raw_area_m2']:.6f} m²)."
			)

		opt_active = (
			self.get("optimization_status") == "Imported"
			and bool(self.get("optimization_used_sheets"))
		)
		if (
			not opt_active
			and bal["actual_produced_area_m2"] == 0
			and bal["total_assigned_area_m2"] > 0
			and (bal["total_raw_area_m2"] - bal["total_assigned_area_m2"] - bal["total_remnant_area_m2"])
			< -AREA_BALANCE_TOLERANCE_M2
		):
			frappe.throw(
				f"Area balance error: Assigned ({bal['total_assigned_area_m2']:.6f} m²) + "
				f"Remnant ({bal['total_remnant_area_m2']:.6f} m²) exceeds Raw Input "
				f"({bal['total_raw_area_m2']:.6f} m²)."
			)

	def _save_after_submit(self):
		if self.docstatus == 1:
			self.flags.ignore_validate_update_after_submit = True
		self.save(ignore_permissions=True)

	@frappe.whitelist()
	def pull_from_sales_orders(self, replace_existing=1):
		"""Populate pieces and source sheets from linked submitted Sales Orders."""
		require_doc_permission(self, "write")
		added = self._populate_from_sales_orders(replace_existing=bool(cint(replace_existing)))
		self.save(ignore_permissions=True)
		return {
			"message": (
				f"Loaded {added} glass piece row(s) "
				f"({len(self.pieces)} total piece row(s), {len(self.source_sheets)} source sheet row(s))."
			),
			"added": added,
		}

	def _populate_from_sales_orders(self, *, replace_existing: bool = True) -> int:
		if replace_existing:
			self.set("pieces", [])
		existing_so_items = {row.sales_order_item for row in self.get("pieces") or [] if row.sales_order_item}
		added = 0
		for link in self.get("sales_orders") or []:
			if not link.sales_order:
				continue
			so = frappe.get_doc("Sales Order", link.sales_order)
			if so.docstatus != 1:
				frappe.throw(f"Sales Order {so.name} must be submitted before cutting.")
			if not self.company and so.company:
				self.company = so.company
			for item in so.items:
				if not is_glass_production_row(item):
					continue
				if not replace_existing and item.name in existing_so_items:
					continue
				# Cutting assignments are piece counts; the row quantity can be m².
				remaining = flt(row_pieces(item) - self._assigned_qty(item.name), 6)
				if remaining <= 0:
					continue
				self.append("pieces", build_cutting_piece_from_so_item(so, item, remaining))
				existing_so_items.add(item.name)
				added += 1
		if replace_existing or not self.get("source_sheets"):
			self._populate_source_sheets_from_pieces()
		else:
			self._append_missing_source_sheets_from_pieces()
		self.status = "Planned"
		return added

	def _populate_source_sheets_from_pieces(self):
		self.set("source_sheets", [])
		self._append_missing_source_sheets_from_pieces()

	def _append_missing_source_sheets_from_pieces(self):
		raw_warehouse = _raw_warehouse()
		seen: set[str] = {s.item_code for s in self.get("source_sheets") or [] if s.item_code}
		for piece in self.get("pieces") or []:
			raw_item = piece.get("raw_sheet_item")
			if not raw_item or raw_item in seen:
				continue
			seen.add(raw_item)
			meta = get_item_glass_meta(raw_item)
			self.append("source_sheets", {
				"item_code": raw_item,
				"source_role": meta.get("gf_glass_item_role") or "Raw Sheet",
				"warehouse": raw_warehouse,
				"length_mm": meta.get("gf_length_mm") or 0,
				"width_mm": meta.get("gf_width_mm") or 0,
				"qty_consumed": 1,
			})

	# Backward-compatible old button method name.
	def pull_pieces_from_sales_orders(self):
		return self.pull_from_sales_orders()

	@frappe.whitelist()
	def create_repack_stock_entry(self):
		if self.docstatus != 1:
			frappe.throw("Submit the Cutting Job before creating a stock movement.")
		from glass_factory.glass_factory.optimization.lifecycle import assert_cutting_job_handoff_valid

		assert_cutting_job_handoff_valid(self)
		assert_execution_confirmed_for_posting(self)
		self._validate_source_sheet_batches()
		require_stock_movement_authority(self, CUTTING_FLOW)
		locked = lock_job(self.doctype, self.name)
		linked = guard_linked_movement(locked, flow=CUTTING_FLOW)
		if linked:
			return {"stock_entry": linked, "message": "Existing cutting stock movement kept."}
		se = build_cutting_repack(locked)
		se.insert(ignore_permissions=True)
		locked.db_set("linked_stock_entry", se.name)
		locked.db_set("status", "Ready for Cutting")
		from glass_factory.glass_factory.cutting_area import sync_cutting_job_posted_scrap

		# Draft Repack #1 must NOT populate posted_scrap_area_m2 or area_reconciliation_diff_m2 yet.
		# Keep physical waste untouched and reset posted fields until Repack #1 is submitted.
		sync_cutting_job_posted_scrap(locked)
		if hasattr(locked, "add_comment"):
			locked.add_comment(
				"Info",
				build_execution_audit_comment(
					"Repack #1 Created",
					locked,
					user=frappe.session.user or "Administrator",
					timestamp=str(now_datetime()),
					detail=f"Stock Entry: {se.name}.",
				),
			)
		message = "Draft cutting stock movement created."
		if locked.get("optimization_status") == "Imported" and locked.get("optimization_used_sheets"):
			message = "Draft cutting stock movement created from imported optimization result."
		self.reload()  # the job was changed through the locked copy; hand the caller the committed state
		return {"message": message, "stock_entry": se.name}

	@frappe.whitelist()
	def submit_repack_stock_entry(self):
		if self.docstatus != 1:
			frappe.throw("Submit the Cutting Job before posting a stock movement.")
		from glass_factory.glass_factory.optimization.lifecycle import assert_cutting_job_handoff_valid

		assert_cutting_job_handoff_valid(self)
		assert_execution_confirmed_for_posting(self)
		require_stock_movement_authority(self, CUTTING_FLOW)
		locked = lock_job(self.doctype, self.name)
		if not locked.linked_stock_entry:
			self.create_repack_stock_entry()
			locked = lock_job(self.doctype, self.name)
		linked = guard_linked_movement(locked, flow=CUTTING_FLOW)
		se = frappe.get_doc("Stock Entry", linked)
		if se.docstatus == 0:
			se.submit()
			se.reload()
		if se.docstatus != 1:
			frappe.throw(f"Stock Entry {se.name} is not submitted, so the Cutting Job was not marked as posted.")
		for piece in locked.get("pieces") or []:
			if piece.sales_order_item:
				self._update_so_item(piece.sales_order_item, {"gf_cutting_job": locked.name})
		mark_posted_after_submit(locked, se.name)
		self.reload()  # the job was changed through the locked copy; hand the caller the committed state
		return {"message": "Cutting stock movement submitted.", "stock_entry": se.name}

	@frappe.whitelist()
	def recover_cancelled_stock_movement(self):
		"""Clear a cancelled movement link. Does not create a replacement Stock Entry."""
		cancelled_name = clear_cancelled_link(self, flow=CUTTING_FLOW)
		if hasattr(self, "add_comment"):
			self.add_comment(
				"Info",
				build_execution_audit_comment(
					"Repack #1 Recovered",
					self,
					user=frappe.session.user or "Administrator",
					timestamp=str(now_datetime()),
					detail=f"Cancelled Stock Entry {cancelled_name} unlinked.",
				),
			)
		return {
			"message": (
				f"Cancelled Stock Entry {cancelled_name} was unlinked. "
				"Create a new cutting stock movement when you are ready to post again."
			),
			"stock_entry": cancelled_name,
		}

	@frappe.whitelist()
	def initialize_actual_execution(self, use_planned_as_actual=0, overwrite_existing=0, expected_modified=None):
		return _api_initialize_actual_execution(
			self.name,
			use_planned_as_actual=use_planned_as_actual,
			overwrite_existing=overwrite_existing,
			expected_modified=expected_modified,
		)

	@frappe.whitelist()
	def confirm_cutting_execution(self, execution_remarks=None, expected_modified=None):
		return _api_confirm_cutting_execution(
			self.name,
			execution_remarks=execution_remarks,
			expected_modified=expected_modified,
		)

	@frappe.whitelist()
	def reopen_cutting_execution(self, reason: str, expected_modified=None):
		return _api_reopen_cutting_execution(
			self.name,
			reason=reason,
			expected_modified=expected_modified,
		)

	@frappe.whitelist()
	def get_execution_summary(self):
		return _api_get_execution_summary(self.name)

	@frappe.whitelist()
	def make_processing_job(self):
		if self.status not in ("Cut Stock Posted", "Processing Started", "Completed"):
			frappe.throw("Submit the cutting stock movement before creating a Glass Processing Job.")
		if movement_docstatus(self.linked_stock_entry) != 1:
			frappe.throw("The cutting stock movement must be submitted before creating a Glass Processing Job.")
		require_doc_permission(self, "write")
		require_doctype_permission(
			"Glass Processing Job",
			"create",
			company=self.company,
			message="You do not have permission to create a Glass Processing Job.",
		)
		# Compute remaining unprocessed ACCEPTED & POSTED Cut WIP quantities (never broken/planned/unposted!)
		already_allocated = allocated_processing_qty_by_so_item(self.name)
		posted_map = output_qty_by_sales_order_item(flow=CUTTING_FLOW, cutting_job=self.name, job=self)
		external_out_map: dict[str, float] = {}
		if self.name and frappe.db.exists("Cutting Job", self.name):
			from glass_factory.glass_factory.cutting_ux import evaluate_processing_start_eligibility

			elig = evaluate_processing_start_eligibility(self, stock_entry_name=self.linked_stock_entry)
			ready_map = elig.get("ready_by_so_item") or {}
		else:
			ready_map = None
		remaining_rows: list[tuple] = []
		total_eligible = 0.0
		for piece in self.pieces:
			accepted_qty = eligible_processing_qty_for_piece(self, piece)
			if piece.sales_order_item:
				accepted_qty = min(accepted_qty, flt(posted_map.get(piece.sales_order_item, 0.0)))
			total_eligible += accepted_qty
			if accepted_qty <= 0:
				continue
			soi_key = piece.sales_order_item or ""
			if ready_map is not None and soi_key in ready_map:
				rem_cap = flt(ready_map.get(soi_key, 0.0))
				used = flt(external_out_map.get(soi_key, 0.0))
				rem = flt(min(accepted_qty, max(0.0, rem_cap - used)), 6)
				if rem > 0:
					external_out_map[soi_key] = used + rem
					remaining_rows.append((piece, rem))
			else:
				used = flt(already_allocated.get(soi_key, 0.0))
				rem = flt(accepted_qty - used, 6)
				if rem > 0:
					already_allocated[soi_key] = used + rem
					remaining_rows.append((piece, rem))

		if total_eligible <= 0:
			frappe.throw(
				f"Cannot create Glass Processing Job: Cutting Job {self.name} has zero accepted and posted Cut WIP pieces."
			)

		if not remaining_rows:
			from glass_factory.glass_factory.manufacturing_cancellation import classify_linked_processing_jobs

			active_pjs, _empty_drafts = classify_linked_processing_jobs(self.name)
			existing = (
				self.get("linked_processing_job")
				if self.get("linked_processing_job") in active_pjs
				else (active_pjs[-1] if active_pjs else None)
			)
			if existing:
				return {"message": "All accepted Cut WIP pieces are already assigned to processing.", "processing_job": existing}
			frappe.throw(f"No remaining unprocessed accepted pieces exist on Cutting Job {self.name}.")

		job = frappe.new_doc("Glass Processing Job")
		job.cutting_job = self.name
		if self.company:
			job.company = self.company
		job.status = "Ready for Processing"
		for piece, qty in remaining_rows:
			job.append("inputs", build_processing_input_row(piece, qty))
			job.append("outputs", build_processing_output_row(piece, qty))
			for operation in build_processing_operations_from_piece(piece, qty):
				job.append("operations", operation)

		customer, customer_name, customer_display = resolve_processing_job_customer([p for p, _q in remaining_rows])
		job.customer = customer
		job.customer_name = customer_name
		job.customer_display = customer_display
		job.insert(ignore_permissions=True)
		if not self.get("linked_processing_job"):
			self.linked_processing_job = job.name
			self.save(ignore_permissions=True)
		return {"message": "Glass Processing Job created.", "processing_job": job.name}

	@frappe.whitelist()
	def start_processing(self):
		if self.docstatus != 1:
			frappe.throw("Submit the Cutting Job before starting processing.")
		require_doc_permission(self, "write")
		if not self.linked_stock_entry:
			frappe.throw("Submit the cutting stock movement before starting processing.")
		stock_status = movement_docstatus(self.linked_stock_entry)
		if stock_status == 2:
			frappe.throw(
				f"Stock Entry {self.linked_stock_entry} is cancelled. "
				"Recover the cancelled movement and submit a new cutting stock movement before starting processing."
			)
		if stock_status != 1:
			frappe.throw("Submit the cutting stock movement before starting processing.")
		if self.name and frappe.db.exists("Cutting Job", self.name):
			from glass_factory.glass_factory.cutting_ux import evaluate_processing_start_eligibility

			elig = evaluate_processing_start_eligibility(self, stock_entry_name=self.linked_stock_entry)
			if not elig.get("can_start_now"):
				exc_cls = frappe.PermissionError if elig.get("state") == "permission_blocked" else frappe.ValidationError
				frappe.throw(
					elig.get("blocking_reason") or "Processing cannot be started right now.",
					exc_cls,
				)
		result = self.make_processing_job()
		processing_job = result.get("processing_job")
		self.status = "Processing Started"
		self.linked_processing_job = processing_job
		self.save(ignore_permissions=True)
		if self.linked_stock_entry and frappe.db.exists("Stock Entry", self.linked_stock_entry):
			frappe.db.set_value("Stock Entry", self.linked_stock_entry, "gf_processing_job", processing_job, update_modified=False)
		return {
			"message": "Processing started.",
			"doctype": "Glass Processing Job",
			"name": processing_job,
			"processing_job": processing_job,
		}

	@frappe.whitelist()
	def complete_job(self):
		if self.status not in ("Cut Stock Posted", "Processing Started"):
			frappe.throw("Submit the cutting stock movement before completing the Cutting Job.")
		if self._processing_required():
			if not self.linked_processing_job:
				frappe.throw("Complete the Glass Processing Job before completing the Cutting Job.")
			processing_status = frappe.db.get_value("Glass Processing Job", self.linked_processing_job, "status")
			if processing_status != "Completed":
				frappe.throw("Complete the Glass Processing Job before completing the Cutting Job.")
		require_doc_permission(self, "write")
		self.status = "Completed"
		self._save_after_submit()
		return {"message": "Cutting Job completed."}

	def _validate_sales_orders(self):
		seen = set()
		for row in self.get("sales_orders") or []:
			if not row.sales_order:
				continue
			if row.sales_order in seen:
				frappe.throw(f"Sales Order {row.sales_order} is duplicated.")
			seen.add(row.sales_order)
			if frappe.db.get_value("Sales Order", row.sales_order, "docstatus") != 1:
				frappe.throw(f"Sales Order {row.sales_order} must be submitted.")

	def _validate_company_consistency(self):
		so_companies: dict[str, str] = {}
		for row in self.get("sales_orders") or []:
			if not row.sales_order:
				continue
			so_company = frappe.db.get_value("Sales Order", row.sales_order, "company")
			if so_company:
				so_companies[row.sales_order] = so_company

		for row in self.get("pieces") or []:
			if row.sales_order and row.sales_order not in so_companies:
				so_company = frappe.db.get_value("Sales Order", row.sales_order, "company")
				if so_company:
					so_companies[row.sales_order] = so_company

		unique_so_companies = set(so_companies.values())
		if len(unique_so_companies) > 1:
			frappe.throw(
				"Cannot combine Sales Orders from different companies in one Cutting Job: "
				+ ", ".join(sorted(unique_so_companies))
				+ "."
			)

		if unique_so_companies:
			source_company = next(iter(unique_so_companies))
			assert_operating_company(source_company, context="Cutting Job")
			if not self.company:
				self.company = source_company
			elif self.company != source_company:
				frappe.throw(
					f"Cutting Job company {self.company} does not match linked Sales Order company {source_company}."
				)
		elif self.company:
			assert_operating_company(self.company, context=f"Cutting Job {self.name or ''}".strip())

		if not self.company:
			return

		for row in self.get("source_sheets") or []:
			if row.warehouse:
				wh_company = frappe.db.get_value("Warehouse", row.warehouse, "company")
				if wh_company and wh_company != self.company:
					frappe.throw(
						f"Source sheet row {row.idx}: warehouse {row.warehouse} belongs to company {wh_company}, "
						f"not Cutting Job company {self.company}."
					)

		for row in self.get("pieces") or []:
			if row.target_warehouse:
				wh_company = frappe.db.get_value("Warehouse", row.target_warehouse, "company")
				if wh_company and wh_company != self.company:
					frappe.throw(
						f"Piece row {row.idx}: target warehouse {row.target_warehouse} belongs to company {wh_company}, "
						f"not Cutting Job company {self.company}."
					)

	def _validate_pieces(self):
		allow_zero_assigned = is_demand_only_planning_draft(self)
		for row in self.get("pieces") or []:
			if not row.sales_order or not row.sales_order_item:
				frappe.throw(f"Piece row {row.idx}: Sales Order and Sales Order Item are required.")
			if not row.cut_wip_item or not row.final_item:
				frappe.throw(f"Piece row {row.idx}: Cut WIP Item and Final Item are required.")
			if flt(row.get("qty_required")) <= 0:
				frappe.throw(f"Piece row {row.idx}: required quantity must be greater than zero.")
			raw_assigned = row.get("qty_assigned")
			assigned = flt(row.get("qty_required")) if is_missing_qty(raw_assigned) else flt(raw_assigned)
			if assigned < 0:
				frappe.throw(f"Piece row {row.idx}: assigned quantity cannot be negative.")
			if assigned == 0 and not allow_zero_assigned:
				frappe.throw(f"Piece row {row.idx}: assigned quantity must be greater than zero.")
			if assigned > flt(row.get("qty_required")):
				frappe.throw(f"Piece row {row.idx}: assigned quantity cannot exceed required quantity.")
			raw_cut = row.get("qty_cut")
			cut_qty = 0.0 if is_missing_qty(raw_cut) else flt(raw_cut)
			if cut_qty < 0:
				frappe.throw(f"Piece row {row.idx}: actual accepted quantity cannot be negative.")
			if not is_whole_nonnegative_int(cut_qty):
				frappe.throw(f"Piece row {row.idx}: actual accepted quantity ({cut_qty}) must be a whole integer.")
			if cut_qty > assigned:
				frappe.throw(f"Piece row {row.idx}: actual accepted quantity cannot exceed assigned quantity.")

			raw_broken = row.get("qty_broken")
			broken_qty = 0.0 if is_missing_qty(raw_broken) else flt(raw_broken)
			if broken_qty < 0:
				frappe.throw(f"Piece row {row.idx}: broken quantity cannot be negative.")
			if not is_whole_nonnegative_int(broken_qty):
				frappe.throw(f"Piece row {row.idx}: broken quantity ({broken_qty}) must be a whole integer.")
			if broken_qty > 0 and not str(row.get("broken_reason") or "").strip():
				frappe.throw(f"Piece row {row.idx}: breakage reason is required when broken quantity is greater than zero.")

			raw_planned = row.get("qty_planned")
			if not is_missing_qty(raw_planned) and flt(raw_planned) > 0:
				planned_qty = flt(raw_planned)
				if not is_whole_nonnegative_int(planned_qty):
					frappe.throw(f"Piece row {row.idx}: planned quantity ({planned_qty}) must be a whole integer.")
				if planned_qty > assigned:
					frappe.throw(f"Piece row {row.idx}: planned quantity cannot exceed assigned quantity.")
				if cut_qty + broken_qty > planned_qty:
					frappe.throw(
						f"Piece row {row.idx}: accepted ({cut_qty:g}) + broken ({broken_qty:g}) "
						f"cannot exceed planned quantity ({planned_qty:g})."
					)
			elif cut_qty + broken_qty > assigned:
				frappe.throw(
					f"Piece row {row.idx}: accepted ({cut_qty:g}) + broken ({broken_qty:g}) "
					f"cannot exceed assigned quantity ({assigned:g})."
				)

			so_item = frappe.db.get_value("Sales Order Item", row.sales_order_item, ["item_code", "gf_final_item"], as_dict=True)
			if so_item and row.final_item != (so_item.gf_final_item or so_item.item_code):
				frappe.throw(f"Piece row {row.idx}: final Item must match Sales Order Item.")

	def _validate_assignment_limits(self):
		totals: dict[str, float] = {}
		for row in self.get("pieces") or []:
			if not row.sales_order_item:
				continue
			raw_assigned = row.get("qty_assigned")
			assigned = flt(row.get("qty_required")) if is_missing_qty(raw_assigned) else flt(raw_assigned)
			totals[row.sales_order_item] = totals.get(row.sales_order_item, 0) + assigned

		if totals:
			lock_sales_order_items(sorted(totals.keys()))

		for so_item_name, assigned_total in totals.items():
			if assigned_total <= 0:
				continue
			ordered_qty = sales_order_item_pieces(so_item_name)
			other_jobs_qty = consumed_demand_for_sales_order_item(
				so_item_name,
				exclude_cutting_job=self.name,
				lock_rows=True,
			)
			if other_jobs_qty + assigned_total > ordered_qty:
				frappe.throw(
					f"Sales Order Item {so_item_name}: assigned quantity "
					f"{other_jobs_qty + assigned_total} exceeds ordered quantity {ordered_qty}."
				)

	def _validate_source_sheet_batches(self):
		for row in self.get("source_sheets") or []:
			if not row.item_code:
				continue
			if not row.get("batch_no"):
				frappe.throw(f"Source sheet row {row.idx}: Batch is required.")

			from glass_factory.glass_factory.batch_utils import validate_source_sheet_batch

			validate_source_sheet_batch(
				row.batch_no,
				row.item_code,
				row.warehouse,
				row.get("source_role"),
			)

	def _validate_source_sheets(self):
		for row in self.get("source_sheets") or []:
			if not row.item_code:
				continue
			role = row.get("source_role") or item_role(row.item_code)
			if role not in ("Raw Sheet", "Remnant"):
				frappe.throw(f"Source sheet row {row.idx}: source Item must be Raw Sheet or Remnant.")

	def _processing_required(self) -> bool:
		exec_status = str(self.get("execution_status") or "")
		for piece in self.get("pieces") or []:
			if not piece_has_processing(piece):
				continue
			if exec_status == EXECUTION_STATUS_CONFIRMED:
				if eligible_processing_qty_for_piece(self, piece) <= 0:
					continue
			return True
		return False

	def _assigned_qty(self, so_item_name):
		"""Pieces consumed by other live Cutting Jobs for this Sales Order row.

		Confirmed jobs release broken shortfalls (count accepted qty_cut); Draft / In Progress
		/ Legacy jobs reserve qty_assigned; Cancelled jobs release demand.
		"""
		return consumed_demand_for_sales_order_item(
			so_item_name,
			exclude_cutting_job=self.name,
			lock_rows=False,
		)

	def _update_so_item(self, row_name, values):
		for fieldname, value in values.items():
			frappe.db.set_value("Sales Order Item", row_name, fieldname, value, update_modified=False)

	@frappe.whitelist()
	def generate_cop_files(self):
		require_doc_permission(self, "write")
		if not _cop_enabled():
			frappe.throw("COP is disabled for Phase 0 manual flow.")
		frappe.throw("COP generation is dormant in Phase 0.")

	@frappe.whitelist()
	def process_result(self):
		require_doc_permission(self, "write")
		if not _cop_enabled():
			frappe.throw("COP is disabled for Phase 0 manual flow.")
		frappe.throw("COP result processing is dormant in Phase 0.")

	@frappe.whitelist()
	def confirm_and_post(self, parsed_payload=None):
		return self.submit_repack_stock_entry()


def _cop_enabled():
	if frappe.db.exists("DocType", "Glass Factory Settings"):
		return bool(frappe.db.get_single_value("Glass Factory Settings", "enable_cop"))
	return False


@frappe.whitelist()
def make_cutting_job(source_name, target_doc=None):
	"""Create a Cutting Job draft linked to a submitted Sales Order."""
	source = frappe.get_doc("Sales Order", source_name)
	if not frappe.has_permission("Sales Order", "read", doc=source):
		frappe.throw("You do not have permission to read this Sales Order.", frappe.PermissionError)
	if source.docstatus != 1:
		frappe.throw("Sales Order must be submitted before creating a Cutting Job.")
	if not sales_order_has_glass_production_items(source):
		frappe.throw("Sales Order has no glass items.")
	assert_operating_company(source.company, context=f"Sales Order {source.name}")
	require_doctype_permission(
		"Cutting Job",
		"create",
		company=source.company,
		message="You do not have permission to create a Cutting Job.",
	)

	if target_doc:
		job = frappe.get_doc(frappe.parse_json(target_doc))
		if job.company and source.company and job.company != source.company:
			frappe.throw(
				f"Cannot add Sales Order {source.name} (company {source.company}) "
				f"to Cutting Job for company {job.company}."
			)
		job.company = job.company or source.company
	else:
		job = frappe.new_doc("Cutting Job")
		# Always inherit the authoritative Sales Order company rather than Global Defaults.
		job.company = source.company

	job.status = job.status or "Draft"

	if not any(link.sales_order == source.name for link in job.get("sales_orders") or []):
		job.append("sales_orders", {
			"sales_order": source.name,
			"customer": source.customer,
			"delivery_date": source.delivery_date,
		})

	job._populate_from_sales_orders()
	if not job.name:
		job.insert(ignore_permissions=True)

	return job


def _raw_warehouse():
	return get_raw_warehouse()


@frappe.whitelist()
def fetch_glass_pieces_for_sales_orders(
	sales_orders: str | list[str],
	cutting_job: str | None = None,
	company: str | None = None,
	existing_sales_order_items: str | list[str] | None = None,
	replace_existing: int = 1,
) -> dict:
	"""Preview/fetch glass pieces and source sheets for an unsaved or draft Cutting Job.

	Reuses the exact same ``CuttingJob._populate_from_sales_orders`` mapping logic as
	``make_cutting_job`` so there is only one authoritative mapping engine.
	"""
	if isinstance(sales_orders, str):
		so_list = json.loads(sales_orders or "[]")
	else:
		so_list = list(sales_orders or [])
	so_list = list(dict.fromkeys([s for s in so_list if s]))
	if not so_list:
		frappe.throw("Select at least one submitted Sales Order before fetching glass pieces.")

	existing_list = (
		json.loads(existing_sales_order_items or "[]")
		if isinstance(existing_sales_order_items, str)
		else list(existing_sales_order_items or [])
	)

	job = frappe.new_doc("Cutting Job")
	if cutting_job:
		job.name = cutting_job
	if company:
		job.company = company

	for so_name in so_list:
		so = frappe.get_doc("Sales Order", so_name)
		if not frappe.has_permission("Sales Order", "read", doc=so):
			frappe.throw(f"You do not have permission to read Sales Order {so_name}.", frappe.PermissionError)
		if so.docstatus != 1:
			frappe.throw(f"Sales Order {so_name} must be submitted before fetching glass pieces.")
		if not sales_order_has_glass_production_items(so):
			frappe.throw(f"Sales Order {so_name} has no glass production items.")
		assert_operating_company(so.company, context=f"Sales Order {so_name}")
		if job.company and so.company and job.company != so.company:
			frappe.throw(
				f"Cannot combine Sales Order {so_name} ({so.company}) with company {job.company}."
			)
		job.company = job.company or so.company
		job.append("sales_orders", {
			"sales_order": so.name,
			"customer": so.customer,
			"delivery_date": so.delivery_date,
		})

	if not cint(replace_existing):
		for so_item in existing_list:
			if so_item:
				job.append("pieces", {"sales_order_item": so_item})

	added = job._populate_from_sales_orders(replace_existing=bool(cint(replace_existing)))
	pieces = [
		{k: v for k, v in row.as_dict().items() if k not in ("name", "parent", "parentfield", "parenttype", "doctype", "creation", "modified", "owner", "modified_by", "idx")}
		for row in job.get("pieces") or []
		if row.get("cut_wip_item")
	]
	source_sheets = [
		{k: v for k, v in row.as_dict().items() if k not in ("name", "parent", "parentfield", "parenttype", "doctype", "creation", "modified", "owner", "modified_by", "idx")}
		for row in job.get("source_sheets") or []
		if row.get("item_code")
	]
	if added == 0:
		message = "No unassigned glass pieces remain on the selected Sales Order(s)."
	else:
		message = f"Fetched {added} glass piece row(s) and {len(source_sheets)} source sheet row(s)."
	return {
		"company": job.company,
		"pieces": pieces,
		"source_sheets": source_sheets,
		"added": added,
		"message": message,
	}

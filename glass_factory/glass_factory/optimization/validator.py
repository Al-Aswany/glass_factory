"""Independent geometric, accounting, and guillotine validation for optimization results.

Never trusts solver output blindly. Operates strictly on standardized OptimizationInput
and OptimizationResult models with zero solver or Frappe dependencies.
"""

from __future__ import annotations

from collections import Counter, defaultdict

from glass_factory.glass_factory.optimization.models import (
	CuttingTreeNode,
	GuillotineCut,
	OptimizationInput,
	OptimizationResult,
	OptimizationStatus,
	PiecePlacement,
	RemainingRectangle,
	UsedSheet,
	ValidationIssue,
	ValidationReport,
)

# Geometric comparison tolerance in mm (handles float representation of 0.1 mm scaling)
GEOM_TOL_MM = 1e-6
# Area reconciliation tolerance in m² (matches cutting_area.py: 1 cm²)
AREA_TOL_M2 = 1e-4
# Percentage reconciliation tolerance
PCT_TOL = 0.05


def _approx_eq(a: float, b: float, tol: float = GEOM_TOL_MM) -> bool:
	return abs(float(a) - float(b)) <= tol


def _rects_overlap_strict(
	x1: float, y1: float, w1: float, h1: float,
	x2: float, y2: float, w2: float, h2: float,
	tol: float = GEOM_TOL_MM,
) -> bool:
	"""True if two axis-aligned rectangles share positive interior area."""
	ox = min(x1 + w1, x2 + w2) - max(x1, x2)
	oy = min(y1 + h1, y2 + h2) - max(y1, y2)
	return ox > tol and oy > tol


def _kerf_violation(
	x1: float, y1: float, w1: float, h1: float,
	x2: float, y2: float, w2: float, h2: float,
	kerf_mm: float,
	tol: float = GEOM_TOL_MM,
) -> tuple[bool, float]:
	"""Check whether two non-overlapping rectangles respect minimum saw kerf separation.

	Returns (violated, actual_gap_mm).
	"""
	if kerf_mm <= tol:
		return False, 0.0
	ox = min(x1 + w1, x2 + w2) - max(x1, x2)
	oy = min(y1 + h1, y2 + h2) - max(y1, y2)
	if ox > tol and oy > tol:
		return True, -min(ox, oy)
	# Separated horizontally when vertical projections overlap
	if oy > tol:
		gap_x = max(x2 - (x1 + w1), x1 - (x2 + w2))
		if gap_x + tol < kerf_mm:
			return True, gap_x
	# Separated vertically when horizontal projections overlap
	if ox > tol:
		gap_y = max(y2 - (y1 + h1), y1 - (y2 + h2))
		if gap_y + tol < kerf_mm:
			return True, gap_y
	return False, kerf_mm


def validate_optimization_result(
	opt_input: OptimizationInput,
	result: OptimizationResult,
) -> ValidationReport:
	"""Independently validate an OptimizationResult against its OptimizationInput."""
	errors: list[ValidationIssue] = []
	warnings: list[ValidationIssue] = []
	checks_run: list[str] = []

	def err(code: str, message: str, **context) -> None:
		errors.append(ValidationIssue(code=code, severity="error", message=message, context=context))

	def warn(code: str, message: str, **context) -> None:
		warnings.append(ValidationIssue(code=code, severity="warning", message=message, context=context))

	# Non-solution lifecycle states short-circuit geometry checks cleanly.
	non_solution_statuses = {
		OptimizationStatus.MANUAL_REQUIRED,
		OptimizationStatus.AWAITING_EXTERNAL_RESULT,
		OptimizationStatus.PROVIDER_UNAVAILABLE,
		OptimizationStatus.EXECUTION_ERROR,
		OptimizationStatus.TIMEOUT_NO_SOLUTION,
	}
	if result.status in non_solution_statuses:
		checks_run.append("input_fingerprint")
		if result.input_fingerprint != opt_input.input_fingerprint:
			err(
				"FINGERPRINT_MISMATCH",
				f"Result fingerprint {result.input_fingerprint!r} does not match input "
				f"fingerprint {opt_input.input_fingerprint!r}.",
			)
		checks_run.append("auto_approval_guard")
		if result.approved:
			err("AUTO_APPROVED", "Optimization results must never be automatically approved.")
		return ValidationReport(
			is_valid=len(errors) == 0,
			is_complete=False,
			has_guillotine_evidence=False,
			shop_floor_ready=False,
			recommended_status=OptimizationStatus.INVALID_OUTPUT if errors else result.status,
			checks_run=checks_run,
			errors=errors,
			warnings=warnings,
			area_reconciliation_diff_m2=0.0,
		)

	# 1. Input fingerprint
	checks_run.append("input_fingerprint")
	if result.input_fingerprint != opt_input.input_fingerprint:
		err(
			"FINGERPRINT_MISMATCH",
			f"Result fingerprint {result.input_fingerprint!r} does not match input "
			f"fingerprint {opt_input.input_fingerprint!r}.",
		)

	# 2. Never auto-approved
	checks_run.append("auto_approval_guard")
	if result.approved:
		err("AUTO_APPROVED", "Optimization results must never be automatically approved.")

	# Special case: infeasible result with zero placements & zero used sheets
	if result.status == OptimizationStatus.INFEASIBLE and not result.used_sheets and not result.placements:
		checks_run.append("infeasible_accounting")
		unplaced_total = sum(int(u.missing_qty) for u in result.unplaced_pieces)
		if unplaced_total != opt_input.total_required_pieces:
			warn(
				"INFEASIBLE_UNPLACED_COUNT",
				f"Infeasible result reports {unplaced_total} unplaced piece(s) for "
				f"{opt_input.total_required_pieces} required piece(s).",
			)
		return ValidationReport(
			is_valid=len(errors) == 0,
			is_complete=False,
			has_guillotine_evidence=False,
			shop_floor_ready=False,
			recommended_status=OptimizationStatus.INVALID_OUTPUT if errors else OptimizationStatus.INFEASIBLE,
			checks_run=checks_run,
			errors=errors,
			warnings=warnings,
			area_reconciliation_diff_m2=0.0,
		)

	sheet_inputs = {s.sheet_id: s for s in opt_input.sheets}
	piece_inputs = {p.piece_id: p for p in opt_input.pieces}
	constraints = opt_input.constraints

	# 3. Sheet validation, material compatibility, stock qty limits
	checks_run.append("sheet_references_and_quantities")
	used_sheets_by_instance: dict[str, UsedSheet] = {}
	sheet_usage_counts: Counter[str] = Counter()
	for us in result.used_sheets:
		if not us.sheet_instance_id:
			err("MISSING_SHEET_INSTANCE_ID", "Used sheet is missing sheet_instance_id.")
			continue
		if us.sheet_instance_id in used_sheets_by_instance:
			err("DUPLICATE_SHEET_INSTANCE_ID", f"Duplicate sheet_instance_id {us.sheet_instance_id!r}.")
			continue
		used_sheets_by_instance[us.sheet_instance_id] = us

		src = sheet_inputs.get(us.source_sheet_id)
		if src is None:
			err(
				"UNKNOWN_SOURCE_SHEET",
				f"Used sheet {us.sheet_instance_id!r} references unknown source_sheet_id {us.source_sheet_id!r}.",
			)
			continue

		if src.material.material_key != opt_input.material.material_key:
			err(
				"INCOMPATIBLE_SHEET_MATERIAL",
				f"Sheet {src.sheet_id!r} material {src.material.material_key!r} is incompatible "
				f"with optimization group material {opt_input.material.material_key!r}.",
			)

		sheet_usage_counts[us.source_sheet_id] += 1
		# Verify exact physical identity preservation (no post-solve substitution).
		if src.item_code and us.item_code and us.item_code != src.item_code:
			err(
				"SHEET_ITEM_SUBSTITUTION",
				f"Used sheet {us.sheet_instance_id!r} item_code {us.item_code!r} "
				f"does not match source {src.item_code!r}.",
			)
		if src.batch_no and us.batch_no != src.batch_no:
			err(
				"SHEET_BATCH_SUBSTITUTION",
				f"Used sheet {us.sheet_instance_id!r} batch_no {us.batch_no!r} "
				f"does not match source {src.batch_no!r}.",
			)
		if src.warehouse and us.warehouse != src.warehouse:
			err(
				"SHEET_WAREHOUSE_SUBSTITUTION",
				f"Used sheet {us.sheet_instance_id!r} warehouse {us.warehouse!r} "
				f"does not match source {src.warehouse!r}.",
			)
		if src.source_type and us.source_type and us.source_type != src.source_type:
			err(
				"SHEET_ROLE_SUBSTITUTION",
				f"Used sheet {us.sheet_instance_id!r} source_type {us.source_type!r} "
				f"does not match source {src.source_type!r}.",
			)
		if src.sheet_instance_uid and us.sheet_instance_uid and us.sheet_instance_uid != src.sheet_instance_uid:
			err(
				"SHEET_UID_MISMATCH",
				f"Used sheet {us.sheet_instance_id!r} UID {us.sheet_instance_uid!r} "
				f"does not match source UID {src.sheet_instance_uid!r}.",
			)
		if not _approx_eq(us.original_width_mm, src.width_mm) or not _approx_eq(us.original_height_mm, src.height_mm):
			err(
				"SHEET_DIMENSION_MISMATCH",
				f"Used sheet {us.sheet_instance_id!r} dimensions ({us.original_width_mm}x{us.original_height_mm}) "
				f"do not match source {src.sheet_id!r} ({src.width_mm}x{src.height_mm}).",
			)

		tl, tr, tb, tt = src.effective_trims(constraints.edge_trim_mm)
		expected_ux, expected_uy = tl, tb
		expected_uw, expected_uh = src.width_mm - tl - tr, src.height_mm - tb - tt
		if (
			expected_uw <= 0
			or expected_uh <= 0
			or not _approx_eq(us.usable_x_mm, expected_ux)
			or not _approx_eq(us.usable_y_mm, expected_uy)
			or not _approx_eq(us.usable_width_mm, expected_uw)
			or not _approx_eq(us.usable_height_mm, expected_uh)
		):
			err(
				"SHEET_TRIM_MISMATCH",
				f"Used sheet {us.sheet_instance_id!r} usable rect "
				f"({us.usable_x_mm},{us.usable_y_mm},{us.usable_width_mm}x{us.usable_height_mm}) "
				f"does not match trimmed source ({expected_ux},{expected_uy},{expected_uw}x{expected_uh}).",
			)

	for sheet_id, used_count in sheet_usage_counts.items():
		src = sheet_inputs.get(sheet_id)
		if src is not None and used_count > src.available_qty:
			err(
				"SHEET_QTY_EXCEEDED",
				f"Source sheet {sheet_id!r} used {used_count} time(s), exceeding available_qty {src.available_qty}.",
			)

	# 4. Piece accounting, duplicates, dimensions, rotation, business refs
	checks_run.append("piece_accounting_and_dimensions")
	seen_placement_ids: set[str] = set()
	seen_piece_units: set[tuple[str, int]] = set()
	placed_counts: Counter[str] = Counter()
	placements_by_sheet: dict[str, list[PiecePlacement]] = defaultdict(list)

	for pl in result.placements:
		if not pl.placement_id:
			err("MISSING_PLACEMENT_ID", f"Placement for piece {pl.piece_id!r} is missing placement_id.")
		elif pl.placement_id in seen_placement_ids:
			err("DUPLICATE_PLACEMENT_ID", f"Duplicate placement_id {pl.placement_id!r}.")
		else:
			seen_placement_ids.add(pl.placement_id)

		unit_key = (pl.piece_id, int(pl.unit_index))
		if unit_key in seen_piece_units:
			err("DUPLICATE_PIECE_UNIT", f"Duplicate placement for piece {pl.piece_id!r} unit {pl.unit_index}.")
		else:
			seen_piece_units.add(unit_key)

		piece_def = piece_inputs.get(pl.piece_id)
		if piece_def is None:
			err("UNKNOWN_PIECE_ID", f"Placement {pl.placement_id!r} references unknown piece_id {pl.piece_id!r}.")
			continue

		if piece_def.material.material_key != opt_input.material.material_key:
			err(
				"INCOMPATIBLE_PIECE_MATERIAL",
				f"Piece {piece_def.piece_id!r} material {piece_def.material.material_key!r} does not "
				f"match group material {opt_input.material.material_key!r}.",
			)

		placed_counts[pl.piece_id] += 1

		if pl.sheet_instance_id not in used_sheets_by_instance:
			err(
				"UNKNOWN_SHEET_INSTANCE",
				f"Placement {pl.placement_id!r} references unknown sheet_instance_id {pl.sheet_instance_id!r}.",
			)
		else:
			placements_by_sheet[pl.sheet_instance_id].append(pl)
			if pl.source_sheet_id and pl.source_sheet_id != used_sheets_by_instance[pl.sheet_instance_id].source_sheet_id:
				err(
					"SOURCE_SHEET_REF_MISMATCH",
					f"Placement {pl.placement_id!r} source_sheet_id {pl.source_sheet_id!r} mismatches sheet instance.",
				)

		# Original dimensions preserved
		if not _approx_eq(pl.original_width_mm, piece_def.width_mm) or not _approx_eq(
			pl.original_height_mm, piece_def.height_mm
		):
			err(
				"ORIGINAL_DIMENSION_MISMATCH",
				f"Placement {pl.placement_id!r} original dims ({pl.original_width_mm}x{pl.original_height_mm}) "
				f"differ from required ({piece_def.width_mm}x{piece_def.height_mm}).",
			)

		# Effective dimensions and rotation rules
		matches_unrotated = _approx_eq(pl.width_mm, piece_def.width_mm) and _approx_eq(
			pl.height_mm, piece_def.height_mm
		)
		matches_rotated = _approx_eq(pl.width_mm, piece_def.height_mm) and _approx_eq(
			pl.height_mm, piece_def.width_mm
		)
		if not matches_unrotated and not matches_rotated:
			err(
				"PLACED_DIMENSION_MISMATCH",
				f"Placement {pl.placement_id!r} placed dims ({pl.width_mm}x{pl.height_mm}) do not match "
				f"required ({piece_def.width_mm}x{piece_def.height_mm}) in either orientation.",
			)
		else:
			rot_allowed = piece_def.effective_allow_rotation(constraints.allow_rotation)
			is_square = _approx_eq(piece_def.width_mm, piece_def.height_mm)
			if pl.rotated and not is_square:
				if not rot_allowed:
					err(
						"ROTATION_FORBIDDEN",
						f"Placement {pl.placement_id!r} for piece {pl.piece_id!r} is rotated, "
						"but rotation is forbidden for this piece.",
					)
				if not matches_rotated:
					err(
						"ROTATION_FLAG_MISMATCH",
						f"Placement {pl.placement_id!r} has rotated=True but dims are unrotated.",
					)
			elif not pl.rotated and not is_square and not matches_unrotated:
				err(
					"ROTATION_FLAG_MISMATCH",
					f"Placement {pl.placement_id!r} has rotated=False but dims are rotated.",
				)

		# Business reference preservation
		if piece_def.cutting_job_row_ref and pl.cutting_job_row_ref != piece_def.cutting_job_row_ref:
			err(
				"BUSINESS_REF_MISMATCH",
				f"Placement {pl.placement_id!r} lost cutting_job_row_ref {piece_def.cutting_job_row_ref!r}.",
			)
		if piece_def.sales_order and pl.sales_order != piece_def.sales_order:
			err(
				"SALES_ORDER_REF_MISMATCH",
				f"Placement {pl.placement_id!r} lost sales_order {piece_def.sales_order!r}.",
			)
		if piece_def.sales_order_item and pl.sales_order_item != piece_def.sales_order_item:
			err(
				"SALES_ORDER_ITEM_REF_MISMATCH",
				f"Placement {pl.placement_id!r} lost sales_order_item {piece_def.sales_order_item!r}.",
			)

	# Quantity accounting (exact reconciliation with unplaced_pieces)
	unplaced_by_id: dict[str, int] = {}
	for up in result.unplaced_pieces:
		if up.piece_id not in piece_inputs:
			err("UNKNOWN_UNPLACED_PIECE", f"Unplaced entry references unknown piece_id {up.piece_id!r}.")
			continue
		if up.missing_qty < 0:
			err("NEGATIVE_UNPLACED_QTY", f"Unplaced entry for {up.piece_id!r} has negative missing_qty.")
		unplaced_by_id[up.piece_id] = unplaced_by_id.get(up.piece_id, 0) + int(up.missing_qty)

	missing_pieces_total = 0
	for piece_id, piece_def in piece_inputs.items():
		placed = placed_counts.get(piece_id, 0)
		if placed > piece_def.qty:
			err(
				"PIECE_QTY_EXCEEDED",
				f"Piece {piece_id!r} placed {placed} time(s), exceeding required qty {piece_def.qty}.",
			)
		shortfall = max(0, piece_def.qty - placed)
		missing_pieces_total += shortfall
		reported_unplaced = unplaced_by_id.get(piece_id, 0)
		if shortfall != reported_unplaced:
			err(
				"UNPLACED_RECONCILIATION_MISMATCH",
				f"Piece {piece_id!r} shortfall is {shortfall} (required {piece_def.qty}, placed {placed}) "
				f"but unplaced_pieces reports {reported_unplaced}.",
			)

	# 5. Coordinate boundary, overlap, kerf, and remnant checks
	checks_run.append("boundaries_overlaps_and_kerf")
	all_have_coords = bool(result.placements) and all(
		pl.x_mm is not None and pl.y_mm is not None for pl in result.placements
	)
	remnants_by_sheet: dict[str, list[RemainingRectangle]] = defaultdict(list)
	seen_rect_ids: set[str] = set()
	for rect in result.remaining_rectangles:
		if rect.rect_id in seen_rect_ids:
			err("DUPLICATE_RECT_ID", f"Duplicate remaining rectangle rect_id {rect.rect_id!r}.")
		else:
			seen_rect_ids.add(rect.rect_id)
		if rect.sheet_instance_id not in used_sheets_by_instance:
			err(
				"UNKNOWN_REMNANT_SHEET",
				f"Remaining rectangle {rect.rect_id!r} references unknown sheet {rect.sheet_instance_id!r}.",
			)
			continue
		if rect.width_mm <= 0 or rect.height_mm <= 0:
			err(
				"INVALID_REMNANT_DIMENSIONS",
				f"Remaining rectangle {rect.rect_id!r} has non-positive dims ({rect.width_mm}x{rect.height_mm}).",
			)
		remnants_by_sheet[rect.sheet_instance_id].append(rect)

		# Remnant classification threshold verification
		expected_area = (rect.width_mm * rect.height_mm) / 1_000_000.0
		if not _approx_eq(rect.area_m2, expected_area, tol=1e-5):
			err(
				"REMNANT_AREA_MISMATCH",
				f"Remaining rectangle {rect.rect_id!r} area_m2 ({rect.area_m2}) != {expected_area:.6f}.",
			)
		if rect.classification == "reusable_remnant":
			if not rect.reusable:
				err("REMNANT_FLAG_MISMATCH", f"Reusable remnant {rect.rect_id!r} has reusable=False.")
			if (
				rect.width_mm + GEOM_TOL_MM < constraints.min_remnant_width_mm
				or rect.height_mm + GEOM_TOL_MM < constraints.min_remnant_height_mm
				or rect.area_m2 + 1e-6 < constraints.min_remnant_area_m2
			):
				# Allow rotated remnant side check? Width/height are both checked against min thresholds.
				err(
					"REMNANT_BELOW_THRESHOLD",
					f"Rectangle {rect.rect_id!r} ({rect.width_mm}x{rect.height_mm} mm, {rect.area_m2:.4f} m²) "
					"is marked reusable_remnant but fails configured minimum thresholds.",
				)
		elif rect.classification == "scrap" and rect.reusable:
			err("SCRAP_MARKED_REUSABLE", f"Scrap rectangle {rect.rect_id!r} has reusable=True.")

	for sid, us in used_sheets_by_instance.items():
		sheet_pls = placements_by_sheet.get(sid, [])
		coord_pls = [p for p in sheet_pls if p.x_mm is not None and p.y_mm is not None]
		ux, uy, uw, uh = us.usable_x_mm, us.usable_y_mm, us.usable_width_mm, us.usable_height_mm

		# Piece inside usable boundaries
		for pl in coord_pls:
			assert pl.x_mm is not None and pl.y_mm is not None
			if (
				pl.x_mm < ux - GEOM_TOL_MM
				or pl.y_mm < uy - GEOM_TOL_MM
				or pl.x_mm + pl.width_mm > ux + uw + GEOM_TOL_MM
				or pl.y_mm + pl.height_mm > uy + uh + GEOM_TOL_MM
			):
				err(
					"OUT_OF_USABLE_BOUNDS",
					f"Placement {pl.placement_id!r} [{pl.x_mm},{pl.y_mm} {pl.width_mm}x{pl.height_mm}] "
					f"exceeds usable sheet {sid!r} [{ux},{uy} {uw}x{uh}].",
				)

		# Pairwise piece overlap & kerf
		for i in range(len(coord_pls)):
			p1 = coord_pls[i]
			assert p1.x_mm is not None and p1.y_mm is not None
			for j in range(i + 1, len(coord_pls)):
				p2 = coord_pls[j]
				assert p2.x_mm is not None and p2.y_mm is not None
				if _rects_overlap_strict(p1.x_mm, p1.y_mm, p1.width_mm, p1.height_mm, p2.x_mm, p2.y_mm, p2.width_mm, p2.height_mm):
					err(
						"PIECE_OVERLAP",
						f"Placements {p1.placement_id!r} and {p2.placement_id!r} overlap on sheet {sid!r}.",
					)
				elif constraints.kerf_mm > 0:
					violated, gap = _kerf_violation(
						p1.x_mm, p1.y_mm, p1.width_mm, p1.height_mm,
						p2.x_mm, p2.y_mm, p2.width_mm, p2.height_mm,
						constraints.kerf_mm,
					)
					if violated:
						err(
							"KERF_VIOLATION",
							f"Placements {p1.placement_id!r} and {p2.placement_id!r} on sheet {sid!r} "
							f"have gap {gap:.3f} mm < kerf {constraints.kerf_mm} mm.",
						)

		# Remnant boundaries and non-overlap against pieces & other remnants
		coord_rems = [r for r in remnants_by_sheet.get(sid, []) if r.x_mm is not None and r.y_mm is not None]
		for r in coord_rems:
			assert r.x_mm is not None and r.y_mm is not None
			if r.classification in ("reusable_remnant", "scrap"):
				if (
					r.x_mm < -GEOM_TOL_MM
					or r.y_mm < -GEOM_TOL_MM
					or r.x_mm + r.width_mm > us.original_width_mm + GEOM_TOL_MM
					or r.y_mm + r.height_mm > us.original_height_mm + GEOM_TOL_MM
				):
					err(
						"REMNANT_OUT_OF_BOUNDS",
						f"Remaining rectangle {r.rect_id!r} exceeds sheet {sid!r} bounds.",
					)
			for pl in coord_pls:
				assert pl.x_mm is not None and pl.y_mm is not None
				if _rects_overlap_strict(r.x_mm, r.y_mm, r.width_mm, r.height_mm, pl.x_mm, pl.y_mm, pl.width_mm, pl.height_mm):
					err(
						"REMNANT_PIECE_OVERLAP",
						f"Remaining rectangle {r.rect_id!r} overlaps placement {pl.placement_id!r} on sheet {sid!r}.",
					)
		for i in range(len(coord_rems)):
			r1 = coord_rems[i]
			assert r1.x_mm is not None and r1.y_mm is not None
			for j in range(i + 1, len(coord_rems)):
				r2 = coord_rems[j]
				assert r2.x_mm is not None and r2.y_mm is not None
				if _rects_overlap_strict(r1.x_mm, r1.y_mm, r1.width_mm, r1.height_mm, r2.x_mm, r2.y_mm, r2.width_mm, r2.height_mm):
					err(
						"REMNANT_OVERLAP",
						f"Remaining rectangles {r1.rect_id!r} and {r2.rect_id!r} overlap on sheet {sid!r}.",
					)

	# 6. Independent guillotine cutting tree verification
	checks_run.append("guillotine_cut_tree")
	has_guillotine_evidence = False
	if used_sheets_by_instance and result.cutting_trees:
		all_trees_valid = True
		cuts_by_sheet: dict[str, list[GuillotineCut]] = defaultdict(list)
		for cut in result.cutting_instructions:
			cuts_by_sheet[cut.sheet_instance_id].append(cut)
		for sid, us in used_sheets_by_instance.items():
			nodes = result.cutting_trees.get(sid)
			if not nodes:
				all_trees_valid = False
				warn("MISSING_CUT_TREE", f"Sheet {sid!r} has no guillotine cutting tree.")
				continue
			tree_errors = _validate_sheet_cut_tree(
				sheet=us,
				nodes=nodes,
				placements=placements_by_sheet.get(sid, []),
				cuts=cuts_by_sheet.get(sid, []),
				kerf_mm=constraints.kerf_mm,
				max_stages=constraints.guillotine_stages,
				cut_type=constraints.cut_type,
			)
			if tree_errors:
				all_trees_valid = False
				for code, msg in tree_errors:
					err(code, msg, sheet_instance_id=sid)
		has_guillotine_evidence = all_trees_valid and all_have_coords
	elif used_sheets_by_instance:
		warn(
			"NO_GUILLOTINE_EVIDENCE",
			"Result has no guillotine cutting tree; it cannot be marked shop_floor_ready.",
		)

	# 7. Area reconciliation per sheet & globally
	checks_run.append("area_reconciliation")
	total_source = 0.0
	total_usable = 0.0
	total_pieces_area = 0.0
	total_remnant = 0.0
	total_scrap = 0.0
	total_kerf = 0.0
	total_trim = 0.0
	total_other = 0.0

	for sid, us in used_sheets_by_instance.items():
		expected_src_area = (us.original_width_mm * us.original_height_mm) / 1_000_000.0
		expected_usable_area = (us.usable_width_mm * us.usable_height_mm) / 1_000_000.0
		if not _approx_eq(us.original_area_m2, expected_src_area, tol=AREA_TOL_M2):
			err(
				"SHEET_SOURCE_AREA_MISMATCH",
				f"Sheet {sid!r} original_area_m2 ({us.original_area_m2}) != {expected_src_area:.6f}.",
			)
		if not _approx_eq(us.usable_area_m2, expected_usable_area, tol=AREA_TOL_M2):
			err(
				"SHEET_USABLE_AREA_MISMATCH",
				f"Sheet {sid!r} usable_area_m2 ({us.usable_area_m2}) != {expected_usable_area:.6f}.",
			)
		for field_name in (
			"used_piece_area_m2",
			"reusable_remnant_area_m2",
			"scrap_area_m2",
			"kerf_loss_area_m2",
			"trim_loss_area_m2",
			"other_unusable_area_m2",
		):
			if getattr(us, field_name) < -AREA_TOL_M2:
				err("NEGATIVE_SHEET_AREA", f"Sheet {sid!r} {field_name} is negative ({getattr(us, field_name)}).")

		sheet_accounted = (
			us.used_piece_area_m2
			+ us.reusable_remnant_area_m2
			+ us.scrap_area_m2
			+ us.kerf_loss_area_m2
			+ us.trim_loss_area_m2
			+ us.other_unusable_area_m2
		)
		sheet_diff = us.original_area_m2 - sheet_accounted
		if abs(sheet_diff) > AREA_TOL_M2:
			err(
				"SHEET_AREA_RECONCILIATION_ERROR",
				f"Sheet {sid!r} area mismatch: source={us.original_area_m2:.6f} vs "
				f"accounted={sheet_accounted:.6f} (diff={sheet_diff:.6f} m²).",
			)

		actual_sheet_piece_area = sum(
			(p.original_width_mm * p.original_height_mm) / 1_000_000.0 for p in placements_by_sheet.get(sid, [])
		)
		if abs(us.used_piece_area_m2 - actual_sheet_piece_area) > AREA_TOL_M2:
			err(
				"SHEET_PIECE_AREA_MISMATCH",
				f"Sheet {sid!r} used_piece_area_m2 ({us.used_piece_area_m2:.6f}) != "
				f"sum of placements ({actual_sheet_piece_area:.6f}).",
			)

		total_source += us.original_area_m2
		total_usable += us.usable_area_m2
		total_pieces_area += us.used_piece_area_m2
		total_remnant += us.reusable_remnant_area_m2
		total_scrap += us.scrap_area_m2
		total_kerf += us.kerf_loss_area_m2
		total_trim += us.trim_loss_area_m2
		total_other += us.other_unusable_area_m2

	s = result.summary
	global_accounted = (
		s.total_useful_piece_area_m2
		+ s.total_reusable_remnant_area_m2
		+ s.total_scrap_area_m2
		+ s.total_kerf_loss_area_m2
		+ s.total_trim_loss_area_m2
		+ s.total_other_unusable_area_m2
	)
	area_diff = s.total_source_area_m2 - global_accounted
	if abs(area_diff) > AREA_TOL_M2:
		err(
			"GLOBAL_AREA_RECONCILIATION_ERROR",
			f"Summary area mismatch: source={s.total_source_area_m2:.6f} vs "
			f"accounted={global_accounted:.6f} (diff={area_diff:.6f} m²).",
		)
	if abs(s.total_source_area_m2 - total_source) > AREA_TOL_M2:
		err(
			"SUMMARY_SOURCE_MISMATCH",
			f"Summary total_source_area_m2 ({s.total_source_area_m2:.6f}) != sum of sheets ({total_source:.6f}).",
		)
	if abs(s.total_useful_piece_area_m2 - total_pieces_area) > AREA_TOL_M2:
		err(
			"SUMMARY_PIECE_AREA_MISMATCH",
			f"Summary total_useful_piece_area_m2 ({s.total_useful_piece_area_m2:.6f}) != "
			f"sum of sheets ({total_pieces_area:.6f}).",
		)
	if s.total_source_area_m2 > 0:
		if abs((s.material_utilization_percent + s.waste_percent) - 100.0) > PCT_TOL:
			err(
				"SUMMARY_PERCENT_MISMATCH",
				f"Utilization ({s.material_utilization_percent:.2f}%) + Waste ({s.waste_percent:.2f}%) != 100%.",
			)

	if s.total_required_pieces != opt_input.total_required_pieces:
		err(
			"SUMMARY_REQUIRED_COUNT_MISMATCH",
			f"Summary total_required_pieces ({s.total_required_pieces}) != input ({opt_input.total_required_pieces}).",
		)
	if s.total_placed_pieces != len(result.placements):
		err(
			"SUMMARY_PLACED_COUNT_MISMATCH",
			f"Summary total_placed_pieces ({s.total_placed_pieces}) != placements len ({len(result.placements)}).",
		)

	is_valid = len(errors) == 0
	is_complete = is_valid and missing_pieces_total == 0 and len(result.placements) == opt_input.total_required_pieces
	shop_floor_ready = is_valid and is_complete and has_guillotine_evidence

	if not is_valid:
		recommended = OptimizationStatus.INVALID_OUTPUT
	elif result.status == OptimizationStatus.TIMEOUT_WITH_INCUMBENT:
		recommended = OptimizationStatus.TIMEOUT_WITH_INCUMBENT
	elif is_complete:
		recommended = OptimizationStatus.VALID_COMPLETE
	elif len(result.placements) > 0:
		recommended = OptimizationStatus.VALID_PARTIAL
	else:
		recommended = OptimizationStatus.INFEASIBLE

	return ValidationReport(
		is_valid=is_valid,
		is_complete=is_complete,
		has_guillotine_evidence=has_guillotine_evidence,
		shop_floor_ready=shop_floor_ready,
		recommended_status=recommended,
		checks_run=checks_run,
		errors=errors,
		warnings=warnings,
		area_reconciliation_diff_m2=round(area_diff, 6),
	)


def _validate_sheet_cut_tree(
	*,
	sheet: UsedSheet,
	nodes: list[CuttingTreeNode],
	placements: list[PiecePlacement],
	cuts: list[GuillotineCut],
	kerf_mm: float,
	max_stages: int | None,
	cut_type: str = "Exact",
) -> list[tuple[str, str]]:
	"""Independently verify guillotine cut tree geometry, kerf gaps, stages, and piece linkage."""
	issues: list[tuple[str, str]] = []
	node_by_id: dict[int, CuttingTreeNode] = {}
	for n in nodes:
		if n.node_id in node_by_id:
			issues.append(("CUT_TREE_DUPLICATE_NODE", f"Duplicate node_id {n.node_id} on sheet {sheet.sheet_instance_id}."))
			return issues
		node_by_id[n.node_id] = n

	roots = [n for n in nodes if n.parent_node_id is None]
	if len(roots) != 1:
		issues.append(("CUT_TREE_ROOT_ERROR", f"Expected exactly 1 root node, found {len(roots)}."))
		return issues
	root = roots[0]
	if not (
		_approx_eq(root.x_mm, 0.0)
		and _approx_eq(root.y_mm, 0.0)
		and _approx_eq(root.width_mm, sheet.original_width_mm)
		and _approx_eq(root.height_mm, sheet.original_height_mm)
	):
		issues.append((
			"CUT_TREE_ROOT_BOUNDS",
			f"Root node bounds ({root.x_mm},{root.y_mm},{root.width_mm}x{root.height_mm}) "
			f"do not match sheet ({sheet.original_width_mm}x{sheet.original_height_mm}).",
		))
		return issues

	# Locate usable plate node: either a 'usable' child of root (when trims exist) or root itself.
	usable_nodes = [n for n in nodes if n.node_kind == "usable"]
	usable_root = usable_nodes[0] if usable_nodes else root
	if not (
		_approx_eq(usable_root.x_mm, sheet.usable_x_mm)
		and _approx_eq(usable_root.y_mm, sheet.usable_y_mm)
		and _approx_eq(usable_root.width_mm, sheet.usable_width_mm)
		and _approx_eq(usable_root.height_mm, sheet.usable_height_mm)
	):
		issues.append((
			"CUT_TREE_USABLE_BOUNDS",
			"Usable tree node bounds do not match sheet usable area.",
		))
		return issues

	# Verify every parent-child relationship inside the usable subtree is a valid guillotine partition.
	first_orient = (sheet.first_cut_orientation or "").lower()
	if first_orient not in ("vertical", "horizontal"):
		# Infer from usable root children if not explicitly set
		if len(usable_root.child_node_ids) >= 2:
			c0 = node_by_id.get(usable_root.child_node_ids[0])
			c1 = node_by_id.get(usable_root.child_node_ids[1])
			if c0 and c1:
				first_orient = "vertical" if c1.x_mm >= c0.x_mm + c0.width_mm - GEOM_TOL_MM else "horizontal"
			else:
				first_orient = "vertical"
		else:
			first_orient = "vertical"

	# Validate trim nodes (if present) lie strictly outside usable interior
	for tn in nodes:
		if tn.node_kind == "trim":
			if _rects_overlap_strict(
				tn.x_mm, tn.y_mm, tn.width_mm, tn.height_mm,
				usable_root.x_mm, usable_root.y_mm, usable_root.width_mm, usable_root.height_mm,
			):
				issues.append(("CUT_TREE_TRIM_OVERLAP", f"Trim node {tn.node_id} overlaps usable interior."))

	piece_nodes: list[CuttingTreeNode] = []
	stack = [usable_root]
	visited: set[int] = set()
	max_cut_stage = 0
	cut_nodes_with_children: set[int] = set()

	while stack:
		node = stack.pop()
		if node.node_id in visited:
			issues.append(("CUT_TREE_CYCLE", f"Cycle detected at node {node.node_id}."))
			return issues
		visited.add(node.node_id)

		if node.width_mm <= GEOM_TOL_MM or node.height_mm <= GEOM_TOL_MM:
			issues.append(("CUT_TREE_DEGENERATE_NODE", f"Node {node.node_id} has non-positive dimensions."))
			continue

		if not node.child_node_ids:
			if node.node_kind == "piece":
				piece_nodes.append(node)
			continue

		cut_nodes_with_children.add(node.node_id)
		children: list[CuttingTreeNode] = []
		for cid in node.child_node_ids:
			child = node_by_id.get(cid)
			if child is None:
				issues.append(("CUT_TREE_MISSING_CHILD", f"Node {node.node_id} references missing child {cid}."))
				continue
			if child.parent_node_id != node.node_id:
				issues.append(("CUT_TREE_PARENT_MISMATCH", f"Child {cid} parent_node_id != {node.node_id}."))
			children.append(child)
			max_cut_stage = max(max_cut_stage, child.stage)
			stack.append(child)

		if not children:
			continue

		child_stage = children[0].stage
		# Alternating orientation: odd stages use first_orient, even stages use orthogonal
		is_vertical = (first_orient == "vertical") == (child_stage % 2 == 1)

		if is_vertical:
			ordered = sorted(children, key=lambda c: c.x_mm)
			for idx, ch in enumerate(ordered):
				if not (_approx_eq(ch.y_mm, node.y_mm) and _approx_eq(ch.height_mm, node.height_mm)):
					issues.append((
						"GUILLOTINE_NON_EDGE_TO_EDGE",
						f"Vertical cut child {ch.node_id} does not span parent {node.node_id} full height.",
					))
				if ch.x_mm < node.x_mm - GEOM_TOL_MM or ch.x_mm + ch.width_mm > node.x_mm + node.width_mm + GEOM_TOL_MM:
					issues.append((
						"GUILLOTINE_CHILD_OUT_OF_PARENT",
						f"Child {ch.node_id} extends outside parent {node.node_id} horizontally.",
					))
				if idx > 0:
					prev = ordered[idx - 1]
					gap = ch.x_mm - (prev.x_mm + prev.width_mm)
					if gap < -GEOM_TOL_MM:
						issues.append((
							"GUILLOTINE_CHILD_OVERLAP",
							f"Sibling children {prev.node_id} and {ch.node_id} overlap horizontally.",
						))
					elif kerf_mm > 0 and gap + GEOM_TOL_MM < kerf_mm:
						issues.append((
							"GUILLOTINE_KERF_GAP",
							f"Gap ({gap:.3f} mm) between siblings {prev.node_id} and {ch.node_id} < kerf {kerf_mm} mm.",
						))
		else:
			ordered = sorted(children, key=lambda c: c.y_mm)
			for idx, ch in enumerate(ordered):
				if not (_approx_eq(ch.x_mm, node.x_mm) and _approx_eq(ch.width_mm, node.width_mm)):
					issues.append((
						"GUILLOTINE_NON_EDGE_TO_EDGE",
						f"Horizontal cut child {ch.node_id} does not span parent {node.node_id} full width.",
					))
				if ch.y_mm < node.y_mm - GEOM_TOL_MM or ch.y_mm + ch.height_mm > node.y_mm + node.height_mm + GEOM_TOL_MM:
					issues.append((
						"GUILLOTINE_CHILD_OUT_OF_PARENT",
						f"Child {ch.node_id} extends outside parent {node.node_id} vertically.",
					))
				if idx > 0:
					prev = ordered[idx - 1]
					gap = ch.y_mm - (prev.y_mm + prev.height_mm)
					if gap < -GEOM_TOL_MM:
						issues.append((
							"GUILLOTINE_CHILD_OVERLAP",
							f"Sibling children {prev.node_id} and {ch.node_id} overlap vertically.",
						))
					elif kerf_mm > 0 and gap + GEOM_TOL_MM < kerf_mm:
						issues.append((
							"GUILLOTINE_KERF_GAP",
							f"Gap ({gap:.3f} mm) between siblings {prev.node_id} and {ch.node_id} < kerf {kerf_mm} mm.",
						))

	# Check stage depth limit strictly under CutType.Exact; allow +1 trailing trim only under NonExact.
	if max_stages is not None:
		allowed_depth = max_stages if cut_type == "Exact" else max_stages + 1
		if sheet.guillotine_stages_used > allowed_depth:
			issues.append((
				"GUILLOTINE_STAGE_EXCEEDED",
				f"Sheet {sheet.sheet_instance_id} used {sheet.guillotine_stages_used} stages > "
				f"allowed {max_stages} (cut_type={cut_type}).",
			))
		if max_cut_stage > allowed_depth:
			issues.append((
				"GUILLOTINE_TREE_DEPTH_EXCEEDED",
				f"Sheet {sheet.sheet_instance_id} cut tree depth {max_cut_stage} > "
				f"allowed {max_stages} (cut_type={cut_type}).",
			))

	# Verify every placement corresponds to exactly one piece leaf node in the tree
	if len(piece_nodes) != len(placements):
		issues.append((
			"CUT_TREE_PIECE_COUNT_MISMATCH",
			f"Cut tree has {len(piece_nodes)} piece leaf node(s) vs {len(placements)} placement(s).",
		))
	else:
		matched_nodes: set[int] = set()
		for pl in placements:
			if pl.x_mm is None or pl.y_mm is None:
				issues.append(("CUT_TREE_MISSING_COORDS", f"Placement {pl.placement_id} lacks coordinates."))
				continue
			found = None
			for pn in piece_nodes:
				if pn.node_id in matched_nodes:
					continue
				if (
					_approx_eq(pn.x_mm, pl.x_mm)
					and _approx_eq(pn.y_mm, pl.y_mm)
					and _approx_eq(pn.width_mm, pl.width_mm)
					and _approx_eq(pn.height_mm, pl.height_mm)
				):
					found = pn
					break
			if found is None:
				issues.append((
					"CUT_TREE_PLACEMENT_MISMATCH",
					f"Placement {pl.placement_id} does not match any piece leaf node in the cut tree.",
				))
			else:
				matched_nodes.add(found.node_id)

	# Verify cutting instructions reference valid parent nodes and match geometry
	for cut in cuts:
		if cut.parent_node_id not in node_by_id:
			issues.append((
				"CUT_INSTRUCTION_INVALID_PARENT",
				f"Cut seq {cut.sequence} references missing parent node {cut.parent_node_id}.",
			))
			continue
		if cut.parent_node_id not in cut_nodes_with_children:
			issues.append((
				"CUT_INSTRUCTION_LEAF_PARENT",
				f"Cut seq {cut.sequence} references leaf node {cut.parent_node_id} with no children.",
			))
			continue
		pnode = node_by_id[cut.parent_node_id]
		if (
			not _approx_eq(cut.parent_rect.x_mm, pnode.x_mm)
			or not _approx_eq(cut.parent_rect.y_mm, pnode.y_mm)
			or not _approx_eq(cut.parent_rect.width_mm, pnode.width_mm)
			or not _approx_eq(cut.parent_rect.height_mm, pnode.height_mm)
		):
			issues.append((
				"CUT_INSTRUCTION_PARENT_RECT_MISMATCH",
				f"Cut seq {cut.sequence} parent_rect does not match tree node {cut.parent_node_id}.",
			))
		if cut.orientation == "vertical":
			if cut.position_mm < pnode.x_mm - GEOM_TOL_MM or cut.position_mm > pnode.x_mm + pnode.width_mm + GEOM_TOL_MM:
				issues.append((
					"CUT_INSTRUCTION_OUT_OF_PARENT",
					f"Vertical cut seq {cut.sequence} at {cut.position_mm} mm lies outside parent node {pnode.node_id}.",
				))
		elif cut.orientation == "horizontal":
			if cut.position_mm < pnode.y_mm - GEOM_TOL_MM or cut.position_mm > pnode.y_mm + pnode.height_mm + GEOM_TOL_MM:
				issues.append((
					"CUT_INSTRUCTION_OUT_OF_PARENT",
					f"Horizontal cut seq {cut.sequence} at {cut.position_mm} mm lies outside parent node {pnode.node_id}.",
				))
		else:
			issues.append((
				"CUT_INSTRUCTION_INVALID_ORIENTATION",
				f"Cut seq {cut.sequence} has invalid orientation {cut.orientation!r}.",
			))

	return issues


def validate_multi_group_results(
	opt_inputs: list[OptimizationInput],
	results: list[OptimizationResult],
) -> dict[str, object]:
	"""Validate all material groups together; any failed/incomplete group blocks the whole plan."""
	if len(opt_inputs) != len(results):
		return {
			"is_valid": False,
			"is_complete": False,
			"shop_floor_ready": False,
			"status": OptimizationStatus.INVALID_OUTPUT.value,
			"reports": [],
			"blocking_groups": ["Group count mismatch between inputs and results."],
		}
	reports: list[ValidationReport] = []
	blocking: list[str] = []
	all_valid = True
	all_complete = True
	all_sf_ready = True
	for inp, res in zip(opt_inputs, results, strict=True):
		rep = validate_optimization_result(inp, res)
		res.validation_report = rep
		reports.append(rep)
		if not rep.is_valid:
			all_valid = False
			blocking.append(f"{inp.material.material_key}: invalid ({res.status.value})")
		if not rep.is_complete:
			all_complete = False
			blocking.append(f"{inp.material.material_key}: incomplete ({res.status.value})")
		if not rep.shop_floor_ready:
			all_sf_ready = False
			if rep.is_valid and rep.is_complete:
				blocking.append(f"{inp.material.material_key}: not shop-floor ready")
	if not all_valid:
		overall = OptimizationStatus.INVALID_OUTPUT.value
	elif not all_complete:
		if any(r.status == OptimizationStatus.PROVIDER_UNAVAILABLE for r in results):
			overall = OptimizationStatus.PROVIDER_UNAVAILABLE.value
		elif any(r.status == OptimizationStatus.EXECUTION_ERROR for r in results):
			overall = OptimizationStatus.EXECUTION_ERROR.value
		elif any(r.status == OptimizationStatus.INFEASIBLE for r in results):
			overall = OptimizationStatus.INFEASIBLE.value
		elif any(r.status == OptimizationStatus.TIMEOUT_NO_SOLUTION for r in results):
			overall = OptimizationStatus.TIMEOUT_NO_SOLUTION.value
		else:
			overall = OptimizationStatus.VALID_PARTIAL.value
	elif any(r.status == OptimizationStatus.TIMEOUT_WITH_INCUMBENT for r in results):
		overall = OptimizationStatus.TIMEOUT_WITH_INCUMBENT.value
	else:
		overall = OptimizationStatus.VALID_COMPLETE.value
	return {
		"is_valid": all_valid,
		"is_complete": all_complete,
		"shop_floor_ready": all_sf_ready and all_valid and all_complete,
		"status": overall,
		"reports": reports,
		"blocking_groups": blocking,
	}

"""Layout Visualizer report for Cutting Job layout & plan visualization.

Rendering modes:
1. COP Tabular Files attached: renders exact coordinate SVG cards and coordinate table.
2. Imported GlassOptimizer Result: renders optimizer sheet-to-piece assignments without
   inventing synthetic coordinates.
3. Manual Cutting Job (no coordinate files / no optimizer result): renders a clear,
   non-fictional cutting plan summary of source sheets and piece quantities (Required,
   Assigned, Cut) without generating fictional cutting coordinates.
"""
from __future__ import annotations

import re
from collections import defaultdict

import frappe
from frappe.utils import flt

PALETTE = [
	"#5B8FF9", "#5AD8A6", "#F6BD16", "#E86452", "#6DC8EC",
	"#945FB9", "#FF9845", "#1E9493", "#FF99C3", "#7666F9",
]

COMPLETED_CUTTING_STATUSES = frozenset({"Cut Stock Posted", "Processing Started", "Completed"})


def execute(filters=None):
	"""Generate layout visualization or manual cutting plan view for a Cutting Job."""
	if not filters or not filters.get("cutting_job"):
		return _empty_state("Select a Cutting Job to render its layout.")

	job_name = filters.get("cutting_job")
	if not frappe.db.exists("Cutting Job", job_name):
		return _empty_state(f"Cutting Job <b>{frappe.utils.escape_html(job_name)}</b> not found.")

	job = frappe.get_doc("Cutting Job", job_name)

	# 0. OPT-2 Glass Cutting Plan (explicit filter or active/applied plan on Cutting Job)
	plan_name = (filters.get("cutting_plan") or "").strip() if filters else ""
	if not plan_name:
		plan_name = job.get("applied_cutting_plan") or job.get("active_cutting_plan") or ""
	if plan_name and frappe.db.exists("DocType", "Glass Cutting Plan") and frappe.db.exists("Glass Cutting Plan", plan_name):
		return _render_opt2_plan(job, plan_name)

	# 1. Authoritative COP coordinate layout
	sheets_data = _load_all_sheets(job) if _tabular_cop_files(job) else {}
	if sheets_data and any(sheets_data.values()):
		color_map = _build_color_map(sheets_data)
		html_blocks = [_styles(), _header(job, "cop")]
		for sheet_idx in sorted(sheets_data.keys()):
			pieces = sheets_data[sheet_idx]
			sheet_meta = _sheet_meta(job, sheet_idx)
			html_blocks.append(_render_sheet_card(sheet_idx, pieces, sheet_meta, color_map))
		html_blocks.append(_render_legend(color_map))
		columns, data = _build_cop_table(sheets_data)
		report_summary = _build_cop_summary(job, sheets_data)
		return columns, data, "\n".join(html_blocks), None, report_summary

	# 2. Imported GlassOptimizer result (sheet assignments without synthetic coordinates)
	if job.get("optimization_status") == "Imported" and (job.get("optimization_placed_pieces") or []):
		return _render_optimizer_plan(job)

	# 3. Manual Cutting Job fallback (no fictional cutting coordinates)
	if not (job.get("pieces") or job.get("source_sheets")):
		return _empty_state(
			"This Cutting Job has no pieces, source sheets, or layout files yet. "
			"Add pieces and source sheets, or attach COP Tabular outputs."
		)

	return _render_manual_plan(job)


def _empty_state(msg: str):
	html = f'<div class="lv-empty">{msg}</div>{_styles()}'
	return [], [], html, None, None


# ---------------------------------------------------------------------------
# Lifecycle-aware piece quantities (never masks a legitimate 0)
# ---------------------------------------------------------------------------

def _piece_quantities(piece, job) -> dict[str, float]:
	"""Return (qty_required, qty_assigned, qty_cut, active_qty) preserving explicit zeros."""
	raw_req = piece.get("qty_required")
	raw_assigned = piece.get("qty_assigned")
	raw_cut = piece.get("qty_cut")

	qty_required = flt(raw_req) if raw_req is not None else 0.0
	qty_assigned = flt(raw_assigned) if raw_assigned is not None else qty_required
	qty_cut = flt(raw_cut) if raw_cut is not None else 0.0

	if job.get("status") in COMPLETED_CUTTING_STATUSES:
		active_qty = qty_cut
	elif job.get("docstatus") == 1:
		active_qty = qty_cut if raw_cut is not None else qty_assigned
	else:
		active_qty = qty_assigned

	return {
		"qty_required": qty_required,
		"qty_assigned": qty_assigned,
		"qty_cut": qty_cut,
		"active_qty": active_qty,
	}


def _piece_label(piece) -> str:
	return (
		piece.get("final_item")
		or piece.get("cut_wip_item")
		or piece.get("raw_sheet_item")
		or piece.get("technical_summary")
		or "Piece"
	)


# ---------------------------------------------------------------------------
# OPT-2 Glass Cutting Plan interactive SVG visualizer (zero cost exposure)
# ---------------------------------------------------------------------------


def _render_opt2_plan(job, plan_name: str):
	import json

	from glass_factory.glass_factory.authorization import require_doc_permission
	from glass_factory.glass_factory.optimization.svg_renderer import render_plan_sheets_html

	require_doc_permission(job, "read")
	plan = frappe.get_doc("Glass Cutting Plan", plan_name)
	if plan.cutting_job != job.name:
		return _empty_state(
			f"Glass Cutting Plan <b>{frappe.utils.escape_html(plan_name)}</b> "
			f"does not belong to Cutting Job <b>{frappe.utils.escape_html(job.name)}</b>."
		)
	payload = json.loads(plan.plan_payload_json or "{}")
	html_body, callout_rows = render_plan_sheets_html(
		payload,
		title=f"{job.name} — {plan.name}",
		revision_number=int(plan.revision_number or 0),
		plan_status=str(plan.plan_status or ""),
		include_customer=True,
	)

	columns = [
		{"fieldname": "sheet", "label": "Sheet", "fieldtype": "Data", "width": 120},
		{"fieldname": "callout", "label": "#", "fieldtype": "Int", "width": 50},
		{"fieldname": "placement_id", "label": "Piece ID", "fieldtype": "Data", "width": 110},
		{"fieldname": "deterministic_piece_uid", "label": "Trace UID", "fieldtype": "Data", "width": 200},
		{"fieldname": "material", "label": "Material", "fieldtype": "Data", "width": 120},
		{"fieldname": "item_code", "label": "Item Code", "fieldtype": "Data", "width": 210},
		{"fieldname": "width_mm", "label": "Placed W (mm)", "fieldtype": "Float", "width": 100},
		{"fieldname": "height_mm", "label": "Placed H (mm)", "fieldtype": "Float", "width": 100},
		{"fieldname": "x_mm", "label": "X (mm)", "fieldtype": "Float", "width": 80},
		{"fieldname": "y_mm", "label": "Y (mm)", "fieldtype": "Float", "width": 80},
		{"fieldname": "rotated", "label": "Rotated", "fieldtype": "Check", "width": 75},
		{"fieldname": "sales_order", "label": "Sales Order", "fieldtype": "Link", "options": "Sales Order", "width": 130},
		{"fieldname": "customer", "label": "Customer", "fieldtype": "Data", "width": 150},
	]
	data = [
		{
			"sheet": r["sheet"],
			"callout": r["callout"],
			"placement_id": r["placement_id"],
			"deterministic_piece_uid": r.get("deterministic_piece_uid") or "",
			"material": r["material"],
			"item_code": r["item_code"],
			"width_mm": r["width_mm"],
			"height_mm": r["height_mm"],
			"x_mm": r["x_mm"],
			"y_mm": r["y_mm"],
			"rotated": 1 if r["rotated"] else 0,
			"sales_order": r["sales_order"],
			"customer": r["customer"],
		}
		for r in callout_rows
	]
	summary_d = payload.get("summary") or {}
	src_area = flt(summary_d.get("total_source_area_m2"))
	piece_area = flt(summary_d.get("total_useful_piece_area_m2"))
	rem_area = flt(summary_d.get("total_reusable_remnant_area_m2"))
	waste_area = (
		flt(summary_d.get("total_scrap_area_m2"))
		+ flt(summary_d.get("total_kerf_loss_area_m2"))
		+ flt(summary_d.get("total_trim_loss_area_m2"))
	)
	yield_pct = (piece_area / src_area * 100.0) if src_area > 0 else 0.0
	util_pct = ((piece_area + rem_area) / src_area * 100.0) if src_area > 0 else 0.0
	report_summary = [
		{"label": "Sheets Used", "value": int(summary_d.get("sheets_consumed") or 0), "indicator": "Blue", "datatype": "Int"},
		{"label": "Placed Pieces", "value": f"{int(summary_d.get('total_placed_pieces') or 0)}/{int(summary_d.get('total_required_pieces') or 0)}", "indicator": "Green", "datatype": "Data"},
		{"label": "Piece Yield %", "value": f"{yield_pct:.2f}%", "indicator": "Green", "datatype": "Data"},
		{"label": "Utilization % (w/ Rem)", "value": f"{util_pct:.2f}%", "indicator": "Blue", "datatype": "Data"},
		{"label": "Waste (m²)", "value": f"{waste_area:.4f}", "indicator": "Red", "datatype": "Data"},
		{"label": "Duration (s)", "value": f"{flt(plan.duration_sec):.2f}", "indicator": "Grey", "datatype": "Data"},
	]
	return columns, data, f"{_styles()}\n{html_body}", None, report_summary


# ---------------------------------------------------------------------------
# Manual Cutting Job fallback (no fictional coordinates)
# ---------------------------------------------------------------------------

def _render_manual_plan(job):
	source_sheets = list(job.get("source_sheets") or [])
	pieces = list(job.get("pieces") or [])

	columns = [
		{"fieldname": "piece", "label": "Piece / Final Item", "fieldtype": "Data", "width": 240},
		{"fieldname": "sales_order", "label": "Sales Order", "fieldtype": "Link", "options": "Sales Order", "width": 140},
		{"fieldname": "length_mm", "label": "Length (mm)", "fieldtype": "Float", "width": 100},
		{"fieldname": "width_mm", "label": "Width (mm)", "fieldtype": "Float", "width": 100},
		{"fieldname": "area_m2", "label": "Area / Piece (m²)", "fieldtype": "Float", "precision": 4, "width": 120},
		{"fieldname": "qty_required", "label": "Qty Required", "fieldtype": "Float", "width": 100},
		{"fieldname": "qty_assigned", "label": "Qty Assigned", "fieldtype": "Float", "width": 100},
		{"fieldname": "qty_cut", "label": "Qty Cut", "fieldtype": "Float", "width": 90},
		{"fieldname": "active_qty", "label": "Active Qty", "fieldtype": "Float", "width": 95},
		{"fieldname": "customer", "label": "Customer", "fieldtype": "Data", "width": 160},
	]

	data: list[dict] = []
	total_active_pieces = 0.0
	total_piece_area = 0.0
	for p in pieces:
		qtys = _piece_quantities(p, job)
		length = flt(p.get("length_mm"))
		width = flt(p.get("width_mm"))
		unit_area = flt((length * width) / 1_000_000, 6) if length > 0 and width > 0 else flt(p.get("area_m2"))
		total_active_pieces += qtys["active_qty"]
		total_piece_area += unit_area * qtys["active_qty"]
		data.append({
			"piece": _piece_label(p),
			"sales_order": p.get("sales_order") or "",
			"length_mm": length,
			"width_mm": width,
			"area_m2": flt(unit_area, 4),
			"qty_required": qtys["qty_required"],
			"qty_assigned": qtys["qty_assigned"],
			"qty_cut": qtys["qty_cut"],
			"active_qty": qtys["active_qty"],
			"customer": p.get("customer_name") or p.get("customer") or "",
		})

	total_sheets = 0.0
	total_sheet_area = 0.0
	total_remnant_area = 0.0
	sheet_cards_html: list[str] = []
	for idx, src in enumerate(source_sheets, start=1):
		s_len = flt(src.get("length_mm"))
		s_wid = flt(src.get("width_mm"))
		s_qty = flt(src.get("qty_consumed")) if src.get("qty_consumed") is not None else 0.0
		s_area = flt((s_len * s_wid) / 1_000_000, 5) * s_qty if s_len > 0 and s_wid > 0 else 0.0
		total_sheets += s_qty
		total_sheet_area += s_area

		rem_qty = flt(src.get("remnant_qty"))
		rem_len = flt(src.get("remnant_length_mm"))
		rem_wid = flt(src.get("remnant_width_mm"))
		rem_area = flt((rem_len * rem_wid) / 1_000_000, 5) * rem_qty if rem_qty > 0 and rem_len > 0 and rem_wid > 0 else 0.0
		total_remnant_area += rem_area

		batch_note = f" • Batch {frappe.utils.escape_html(src.get('batch_no'))}" if src.get("batch_no") else ""
		rem_note = (
			f" • Planned Remnant: {int(rem_len)}×{int(rem_wid)} mm ({rem_area:.4f} m²)"  # noqa: RUF001
			if rem_area > 0
			else ""
		)
		sheet_cards_html.append(
			f'<div class="lv-card"><div class="lv-card-head">'
			f'<div><span class="lv-sheet-tag">Source Sheet {idx}</span>'
			f'<span class="lv-sheet-dim">{frappe.utils.escape_html(src.get("item_code") or "")} '
			f'({int(s_len)} × {int(s_wid)} mm){batch_note}{rem_note}</span></div>'  # noqa: RUF001
			f'<div class="lv-metrics">'
			f'<span class="lv-metric"><b>{s_qty:g}</b> sheet(s)</span>'
			f'<span class="lv-metric"><b>{s_area:.4f}</b> m² input</span>'
			f'</div></div></div>'
		)

	if not sheet_cards_html:
		sheet_cards_html.append(
			'<div class="lv-empty">No source sheets have been assigned to this Cutting Job yet.</div>'
		)

	utilization = ((total_piece_area + total_remnant_area) / total_sheet_area * 100) if total_sheet_area > 0 else 0.0
	waste_area = (total_sheet_area - total_piece_area - total_remnant_area) if total_sheet_area > 0 else 0.0

	html = "\n".join([_styles(), _header(job, "manual"), *sheet_cards_html])
	summary = [
		{"label": "Source Sheets", "value": flt(total_sheets, 2), "indicator": "Blue", "datatype": "Float"},
		{"label": "Active Pieces", "value": flt(total_active_pieces, 2), "indicator": "Green", "datatype": "Float"},
		{"label": "Produced Piece Area (m²)", "value": f"{total_piece_area:.4f}", "indicator": "Green", "datatype": "Data"},
		{"label": "Reusable Remnant Area (m²)", "value": f"{total_remnant_area:.4f}", "indicator": "Blue", "datatype": "Data"},
		{"label": "Material Utilization %", "value": f"{utilization:.2f}%", "indicator": "Orange", "datatype": "Data"},
		{"label": "Est. Waste / Kerf (m²)", "value": f"{waste_area:.4f}", "indicator": "Red", "datatype": "Data"},
	]
	return columns, data, html, None, summary


# ---------------------------------------------------------------------------
# Optimizer plan fallback (uses real imported sheet assignments, no fake coords)
# ---------------------------------------------------------------------------

def _render_optimizer_plan(job):
	used_sheets = list(job.get("optimization_used_sheets") or [])
	placed = list(job.get("optimization_placed_pieces") or [])
	remnants = list(job.get("optimization_remnants") or [])
	source_sheets = list(job.get("source_sheets") or [])

	sheet_dims_by_id: dict[str, tuple[float, float, str]] = {}
	for idx, src in enumerate(source_sheets, start=1):
		sheet_dims_by_id[f"SHEET-{idx:03d}"] = (
			flt(src.get("length_mm")),
			flt(src.get("width_mm")),
			src.get("item_code") or "",
		)

	columns = [
		{"fieldname": "source_sheet_id", "label": "Sheet ID", "fieldtype": "Data", "width": 110},
		{"fieldname": "piece_id", "label": "Piece ID", "fieldtype": "Data", "width": 95},
		{"fieldname": "piece", "label": "Item Code", "fieldtype": "Data", "width": 230},
		{"fieldname": "length_mm", "label": "Length (mm)", "fieldtype": "Float", "width": 100},
		{"fieldname": "width_mm", "label": "Width (mm)", "fieldtype": "Float", "width": 100},
		{"fieldname": "qty", "label": "Placed Qty", "fieldtype": "Float", "width": 95},
		{"fieldname": "area_m2", "label": "Total Area (m²)", "fieldtype": "Float", "precision": 4, "width": 120},
	]

	data: list[dict] = []
	total_pieces = 0.0
	total_piece_area = 0.0
	by_sheet: dict[str, list[dict]] = defaultdict(list)
	for row in placed:
		qty = flt(row.get("qty"))
		area = flt(flt(row.get("length_mm")) * flt(row.get("width_mm")) / 1_000_000, 6) * qty
		total_pieces += qty
		total_piece_area += area
		rec = {
			"source_sheet_id": row.get("source_sheet_id") or "",
			"piece_id": row.get("piece_id") or "",
			"piece": row.get("item_code") or "",
			"length_mm": flt(row.get("length_mm")),
			"width_mm": flt(row.get("width_mm")),
			"qty": qty,
			"area_m2": flt(area, 4),
		}
		data.append(rec)
		by_sheet[rec["source_sheet_id"]].append(rec)

	total_sheet_area = 0.0
	total_sheets = 0.0
	cards: list[str] = []
	for us in used_sheets:
		sid = us.get("sheet_id") or ""
		uqty = flt(us.get("used_qty"))
		total_sheets += uqty
		s_len, s_wid, item_code = sheet_dims_by_id.get(sid, (0.0, 0.0, ""))
		s_area = flt(s_len * s_wid / 1_000_000, 5) * uqty
		total_sheet_area += s_area
		p_count = sum(flt(r["qty"]) for r in by_sheet.get(sid, []))
		cards.append(
			f'<div class="lv-card"><div class="lv-card-head">'
			f'<div><span class="lv-sheet-tag">{frappe.utils.escape_html(sid)}</span>'
			f'<span class="lv-sheet-dim">{frappe.utils.escape_html(item_code)} ({int(s_len)} × {int(s_wid)} mm)</span></div>'  # noqa: RUF001
			f'<div class="lv-metrics">'
			f'<span class="lv-metric"><b>{uqty:g}</b> used</span>'
			f'<span class="lv-metric"><b>{p_count:g}</b> placed piece(s)</span>'
			f'</div></div></div>'
		)

	total_remnant_area = sum(
		flt(flt(r.get("length_mm")) * flt(r.get("width_mm")) / 1_000_000, 6) * flt(r.get("qty"))
		for r in remnants
	)
	waste_area = flt(job.get("optimization_waste_area_m2"))
	utilization = ((total_piece_area + total_remnant_area) / total_sheet_area * 100) if total_sheet_area > 0 else 0.0

	html = "\n".join([_styles(), _header(job, "optimizer"), *cards])
	summary = [
		{"label": "Sheets Used", "value": flt(total_sheets, 2), "indicator": "Blue", "datatype": "Float"},
		{"label": "Placed Pieces", "value": flt(total_pieces, 2), "indicator": "Green", "datatype": "Float"},
		{"label": "Material Utilization %", "value": f"{utilization:.2f}%", "indicator": "Orange", "datatype": "Data"},
		{"label": "Remnants", "value": len(remnants), "indicator": "Grey", "datatype": "Int"},
		{"label": "Waste (m²)", "value": f"{waste_area:.4f}", "indicator": "Red", "datatype": "Data"},
	]
	return columns, data, html, None, summary


# ---------------------------------------------------------------------------
# COP coordinate data loading & SVG rendering (preserved)
# ---------------------------------------------------------------------------

def _tabular_cop_files(job):
	"""Return COP tabular files attached to the Cutting Job."""
	files = list(job.get("cop_files") or [])
	return [
		row
		for row in files
		if row.get("attached_file")
		and (not getattr(row, "file_type", None) or str(row.file_type).lower() == "tabular")
	]


def _load_all_sheets(job) -> dict[int, list[dict]]:
	"""Load every tabular file and group rows by sheet index."""
	sheets_data: dict[int, list[dict]] = defaultdict(list)
	for tf in _tabular_cop_files(job):
		try:
			rows = _load_excel_rows(tf.attached_file)
		except Exception as e:
			frappe.log_error(f"Layout Visualizer: failed to load {tf.attached_file}: {e}")
			rows = []
		sheets_data[int(tf.sheet_index or 0)].extend(rows)
	return sheets_data


def _load_excel_rows(file_url: str) -> list[dict]:
	from openpyxl import load_workbook

	file_name = file_url.split("/")[-1]
	file_path = frappe.get_site_path("private", "files", file_name)

	wb = load_workbook(file_path, data_only=True)
	ws = wb.active

	rows: list[dict] = []
	headers = None
	for row_idx, row in enumerate(ws.iter_rows(values_only=True)):
		if row_idx == 0:
			headers = [str(h or "").strip() for h in row]
			continue
		if not any(c is not None and c != "" for c in row):
			break
		rows.append(dict(zip(headers, row, strict=False)))
	return rows


def _sheet_meta(job, sheet_idx: int) -> dict:
	"""Return source-sheet metadata for a given sheet index (1-based)."""
	source_sheets = list(job.get("source_sheets") or [])
	if not source_sheets:
		return {"length_mm": 0, "width_mm": 0, "item_code": "", "batch_no": ""}

	idx = max(1, min(sheet_idx, len(source_sheets))) - 1
	src = source_sheets[idx]
	return {
		"length_mm": float(src.length_mm or 0),
		"width_mm": float(src.width_mm or 0),
		"item_code": src.item_code or "",
		"batch_no": src.batch_no or "",
	}


def _piece_key(label: str) -> str:
	"""Group identical piece types into the same color (strip SO suffix)."""
	if not label:
		return "?"
	return re.split(r"\s*\|\s*", str(label))[0].strip()


def _build_color_map(sheets_data: dict[int, list[dict]]) -> dict[str, str]:
	keys = []
	seen = set()
	for pieces in sheets_data.values():
		for p in pieces:
			k = _piece_key(p.get("Label", ""))
			if k not in seen:
				seen.add(k)
				keys.append(k)
	return {k: PALETTE[i % len(PALETTE)] for i, k in enumerate(keys)}


def _header(job, layout_source: str = "cop") -> str:
	status = frappe.utils.escape_html(job.get("status") or "")
	source_note = ""
	if layout_source == "manual":
		source_note = (
			'<div class="lv-estimated">Manual Cutting Job — No Coordinate Layout Attached '
			"(showing actual source sheets and piece quantities without synthetic positions)</div>"
		)
	elif layout_source == "optimizer":
		source_note = (
			'<div class="lv-estimated">GlassOptimizer Result — Sheet Assignments '
			"(no x/y coordinate map attached)</div>"
		)
	return f"""
	<div class="lv-header">
		<div class="lv-title">
			<div class="lv-job">{frappe.utils.escape_html(job.get("name") or "")}</div>
			<div class="lv-sub">Cutting Layout Visualization</div>
			{source_note}
		</div>
		<div class="lv-status lv-status-{status.lower().replace(' ', '-')}">{status}</div>
	</div>
	"""


def _render_sheet_card(sheet_idx: int, pieces: list[dict], meta: dict, color_map: dict[str, str]) -> str:
	if not pieces:
		return f'<div class="lv-card"><div class="lv-card-head">Sheet {sheet_idx}</div>' \
			'<div class="lv-empty">No pieces placed on this sheet.</div></div>'

	sheet_w = meta["length_mm"] or _infer_sheet_extent(pieces, "x")
	sheet_h = meta["width_mm"] or _infer_sheet_extent(pieces, "y")

	max_w = 1100.0
	scale = max_w / sheet_w if sheet_w else 0.2
	pad = 24

	view_w = int(sheet_w * scale + 2 * pad)
	view_h = int(sheet_h * scale + 2 * pad)

	used_area = sum(float(p.get("Length", 0)) * float(p.get("Width", 0)) for p in pieces)
	sheet_area = sheet_w * sheet_h if sheet_w and sheet_h else 1
	utilization = (used_area / sheet_area) * 100 if sheet_area else 0

	svg_parts = [
		f'<svg viewBox="0 0 {view_w} {view_h}" class="lv-svg" xmlns="http://www.w3.org/2000/svg">',
		'<defs>',
		'  <pattern id="lv-grid" width="20" height="20" patternUnits="userSpaceOnUse">',
		'    <path d="M 20 0 L 0 0 0 20" fill="none" stroke="rgba(0,0,0,0.06)" stroke-width="1"/>',
		'  </pattern>',
		'  <filter id="lv-shadow" x="-10%" y="-10%" width="120%" height="120%">',
		'    <feDropShadow dx="0" dy="1" stdDeviation="1.2" flood-opacity="0.18"/>',
		'  </filter>',
		'</defs>',
		f'<rect x="{pad}" y="{pad}" width="{sheet_w * scale:.1f}" height="{sheet_h * scale:.1f}" '
		'fill="url(#lv-grid)" stroke="#2c3e50" stroke-width="2" rx="2"/>',
	]

	for p in pieces:
		length = float(p.get("Length", 0))
		width = float(p.get("Width", 0))
		left = float(p.get("Left", 0))
		top = float(p.get("Top", 0))
		rotated = bool(p.get("Rotated", 0))
		label = str(p.get("Label", "") or "")
		key = _piece_key(label)
		color = color_map.get(key, "#888")

		x = pad + left * scale
		y = pad + top * scale
		w = length * scale
		h = width * scale

		short_label = key
		dim_label = f"{int(length)} × {int(width)}"  # noqa: RUF001
		tooltip = frappe.utils.escape_html(f"{label}  •  {dim_label} mm  •  ({int(left)},{int(top)})")

		svg_parts.append(
			f'<g class="lv-piece"><title>{tooltip}</title>'
			f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" '
			f'fill="{color}" fill-opacity="0.78" stroke="#1f2d3d" stroke-width="1" '
			'filter="url(#lv-shadow)" rx="2"/>'
		)

		if w > 60 and h > 30:
			cx = x + w / 2
			cy = y + h / 2
			svg_parts.append(
				f'<text x="{cx:.1f}" y="{cy - 4:.1f}" text-anchor="middle" '
				f'class="lv-piece-label">{frappe.utils.escape_html(short_label)}</text>'
			)
			svg_parts.append(
				f'<text x="{cx:.1f}" y="{cy + 10:.1f}" text-anchor="middle" '
				f'class="lv-piece-dim">{dim_label}</text>'
			)
			if rotated:
				svg_parts.append(
					f'<text x="{x + w - 6:.1f}" y="{y + 12:.1f}" text-anchor="end" '
					'class="lv-piece-rot">↻</text>'
				)
		elif w > 30 and h > 14:
			svg_parts.append(
				f'<text x="{x + w/2:.1f}" y="{y + h/2 + 3:.1f}" text-anchor="middle" '
				f'class="lv-piece-dim">{frappe.utils.escape_html(short_label)}</text>'
			)

		svg_parts.append('</g>')

	svg_parts.append('</svg>')

	source_label = ""
	if meta["item_code"]:
		source_label = f' • {frappe.utils.escape_html(meta["item_code"])}'
		if meta["batch_no"]:
			source_label += f' #{frappe.utils.escape_html(meta["batch_no"])}'

	return f"""
	<div class="lv-card">
		<div class="lv-card-head">
			<div>
				<span class="lv-sheet-tag">Sheet {sheet_idx}</span>
				<span class="lv-sheet-dim">{int(sheet_w)} &times; {int(sheet_h)} mm{source_label}</span>
			</div>
			<div class="lv-metrics">
				<span class="lv-metric"><b>{len(pieces)}</b> pieces</span>
				<span class="lv-metric lv-util"><b>{utilization:.1f}%</b> utilization</span>
			</div>
		</div>
		<div class="lv-svg-wrap">{"".join(svg_parts)}</div>
	</div>
	"""


def _infer_sheet_extent(pieces: list[dict], axis: str) -> float:
	if axis == "x":
		return max((float(p.get("Left", 0)) + float(p.get("Length", 0))) for p in pieces) or 1
	return max((float(p.get("Top", 0)) + float(p.get("Width", 0))) for p in pieces) or 1


def _render_legend(color_map: dict[str, str]) -> str:
	if not color_map:
		return ""
	chips = "".join(
		f'<span class="lv-chip"><i style="background:{color}"></i>'
		f'{frappe.utils.escape_html(key)}</span>'
		for key, color in color_map.items()
	)
	return f'<div class="lv-legend"><span class="lv-legend-title">Legend</span>{chips}</div>'


def _build_cop_table(sheets_data: dict[int, list[dict]]) -> tuple[list[dict], list[dict]]:
	columns = [
		{"fieldname": "sheet", "label": "Sheet", "fieldtype": "Int", "width": 80},
		{"fieldname": "piece", "label": "Piece", "fieldtype": "Data", "width": 220},
		{"fieldname": "length_mm", "label": "Length (mm)", "fieldtype": "Int", "width": 110},
		{"fieldname": "width_mm", "label": "Width (mm)", "fieldtype": "Int", "width": 110},
		{"fieldname": "left_mm", "label": "Left", "fieldtype": "Int", "width": 90},
		{"fieldname": "top_mm", "label": "Top", "fieldtype": "Int", "width": 90},
		{"fieldname": "rotated", "label": "Rotated", "fieldtype": "Check", "width": 80},
		{"fieldname": "customer", "label": "Customer", "fieldtype": "Data", "width": 200},
	]

	data = []
	for sheet_idx in sorted(sheets_data.keys()):
		for p in sheets_data[sheet_idx]:
			data.append({
				"sheet": sheet_idx,
				"piece": p.get("Label") or "",
				"length_mm": int(float(p.get("Length", 0) or 0)),
				"width_mm": int(float(p.get("Width", 0) or 0)),
				"left_mm": int(float(p.get("Left", 0) or 0)),
				"top_mm": int(float(p.get("Top", 0) or 0)),
				"rotated": 1 if p.get("Rotated") else 0,
				"customer": p.get("Customer name") or "",
			})
	return columns, data


def _build_cop_summary(job, sheets_data: dict[int, list[dict]]) -> list[dict]:
	total_pieces = sum(len(v) for v in sheets_data.values())
	used_area = sum(
		flt(p.get("Length")) * flt(p.get("Width")) / 1_000_000
		for pieces in sheets_data.values()
		for p in pieces
	)
	sheet_area = 0.0
	for sheet_idx in sheets_data:
		meta = _sheet_meta(job, sheet_idx)
		sheet_area += flt(meta["length_mm"]) * flt(meta["width_mm"]) / 1_000_000
	utilization = (used_area / sheet_area * 100) if sheet_area > 0 else 0.0
	waste = flt(job.get("optimization_waste_area_m2")) or max(sheet_area - used_area, 0.0)
	return [
		{"label": "Sheets Consumed", "value": len(sheets_data), "indicator": "Blue", "datatype": "Int"},
		{"label": "Pieces Placed", "value": total_pieces, "indicator": "Green", "datatype": "Int"},
		{"label": "Utilization", "value": f"{utilization:.2f}%", "indicator": "Orange", "datatype": "Data"},
		{"label": "Waste (m²)", "value": f"{waste:.3f}", "indicator": "Red", "datatype": "Data"},
	]


def _styles() -> str:
	return """
<style>
.lv-empty {
	padding: 28px; text-align: center; color: var(--text-muted);
	background: var(--bg-color); border: 1px dashed var(--border-color);
	border-radius: 8px; margin: 16px 0;
}
.lv-header {
	display:flex; justify-content:space-between; align-items:center;
	padding: 16px 20px; margin-bottom: 16px;
	background: linear-gradient(135deg, var(--bg-color) 0%, var(--fg-color) 100%);
	border: 1px solid var(--border-color); border-radius: 10px;
}
.lv-title .lv-job { font-size: 18px; font-weight: 700; color: var(--text-color); }
.lv-title .lv-sub { font-size: 12px; color: var(--text-muted); margin-top: 2px; }
.lv-estimated {
	margin-top: 6px; font-size: 12px; color: #d68910;
	background: rgba(246, 189, 22, 0.12); display: inline-block;
	padding: 4px 10px; border-radius: 6px;
}
.lv-status {
	padding: 6px 14px; border-radius: 999px; font-size: 12px; font-weight: 600;
	text-transform: uppercase; letter-spacing: 0.4px;
	background: rgba(46, 204, 113, 0.15); color: #2ecc71;
}
.lv-status-draft { background: rgba(149,165,166,0.15); color: #95a5a6; }
.lv-status-completed { background: rgba(46,204,113,0.15); color: #2ecc71; }
.lv-card {
	background: var(--fg-color);
	border: 1px solid var(--border-color);
	border-radius: 10px;
	padding: 14px 16px 16px;
	margin-bottom: 18px;
	box-shadow: 0 1px 2px rgba(0,0,0,0.04);
}
.lv-card-head {
	display:flex; justify-content:space-between; align-items:center;
	flex-wrap: wrap; gap: 10px; margin-bottom: 10px;
}
.lv-sheet-tag {
	display:inline-block; background: var(--primary); color:#fff;
	padding: 4px 10px; border-radius: 6px; font-weight: 600; font-size: 13px;
	margin-right: 10px;
}
.lv-sheet-dim { color: var(--text-muted); font-size: 13px; }
.lv-metrics { display:flex; gap: 14px; }
.lv-metric { font-size: 12px; color: var(--text-muted); }
.lv-metric b { color: var(--text-color); font-size: 14px; margin-right: 3px; }
.lv-util b { color: #2ecc71; }
.lv-svg-wrap { width: 100%; overflow-x: auto; background:
	repeating-linear-gradient(45deg, transparent, transparent 6px,
	rgba(127,127,127,0.04) 6px, rgba(127,127,127,0.04) 12px);
	padding: 10px; border-radius: 6px;
}
.lv-svg { width: 100%; height: auto; display: block; }
.lv-piece { transition: opacity 0.15s ease; cursor: pointer; }
.lv-piece:hover { opacity: 0.85; }
.lv-piece-label { font: 600 11px/1 Inter, system-ui, sans-serif; fill: #1f2d3d; pointer-events: none; }
.lv-piece-dim { font: 500 10px/1 Inter, system-ui, sans-serif; fill: #1f2d3d; opacity: 0.78; pointer-events: none; }
.lv-piece-rot { font: 700 12px/1 system-ui, sans-serif; fill: #c0392b; pointer-events: none; }
.lv-legend {
	display:flex; flex-wrap: wrap; gap: 10px; align-items:center;
	padding: 12px 14px; background: var(--fg-color);
	border: 1px solid var(--border-color); border-radius: 8px; margin: 4px 0 16px;
}
.lv-legend-title { font-weight: 600; font-size: 12px; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.5px; margin-right: 6px; }
.lv-chip { display:inline-flex; align-items:center; gap: 6px; padding: 4px 10px; background: var(--bg-color); border: 1px solid var(--border-color); border-radius: 999px; font-size: 12px; color: var(--text-color); }
.lv-chip i { width: 10px; height: 10px; border-radius: 2px; display:inline-block; }
.gf-lv-toolbar { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:12px; }
.gf-lv-tabs { display:flex; flex-wrap:wrap; gap:6px; }
.gf-lv-tab { padding:5px 10px; border:1px solid var(--border-color); background:var(--fg-color); border-radius:6px; font-size:12px; cursor:pointer; }
.gf-lv-tab.is-active { background:var(--primary); color:#fff; border-color:var(--primary); }
.gf-lv-zoom { display:inline-flex; align-items:center; gap:4px; }
.gf-lv-zoom button { padding:4px 9px; border:1px solid var(--border-color); background:var(--fg-color); border-radius:4px; font-size:12px; cursor:pointer; }
.gf-lv-zoom button:disabled { opacity:0.45; cursor:not-allowed; }
.gf-lv-zoom-label { min-width:44px; text-align:center; font-size:12px; font-weight:600; color:var(--text-color); font-variant-numeric:tabular-nums; }
.gf-lv-viewport { overflow:auto; max-height:600px; min-height:240px; border:1px solid var(--border-color); border-radius:6px; padding:12px; background:#f8fafc; cursor:grab; }
.gf-lv-viewport.is-panning { cursor:grabbing; user-select:none; }
.gf-lv-canvas-stage { display:flex; justify-content:center; align-items:flex-start; min-width:100%; width:fit-content; margin:0 auto; }
.gf-sheet-svg { display:block; max-width:none; height:auto; background:#ffffff; border-radius:4px; box-shadow:0 1px 3px rgba(15,23,42,0.08); }
.gf-piece { cursor:pointer; }
.gf-cut { cursor:pointer; }
.gf-cut.is-highlighted line { stroke-width:3.2; stroke-opacity:1; }
.gf-cut.is-highlighted .gf-cut-parent-highlight { display:inline !important; }
.gf-cut-table-wrap { margin-top:12px; overflow-x:auto; }
.gf-cut-table-title { font-size:12px; font-weight:600; color:var(--text-muted); margin-bottom:4px; }
.gf-cut-table { font-size:11.5px; margin-bottom:0; }
.gf-cut-table tr.gf-cut-row { cursor:pointer; }
.gf-cut-table tr.gf-cut-row:hover { background:rgba(245,158,11,0.1); }
.gf-cut-table tr.gf-cut-row.is-selected { background:rgba(245,158,11,0.22); }
</style>
"""

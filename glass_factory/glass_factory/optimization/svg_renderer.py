"""Development SVG cutting layout renderer using exact solver coordinates."""

from __future__ import annotations

from collections import defaultdict
from html import escape

from glass_factory.glass_factory.optimization.models import (
	GuillotineCut,
	OptimizationResult,
	PiecePlacement,
	RemainingRectangle,
)

PALETTE = (
	"#4E79A7",
	"#59A14F",
	"#F28E2B",
	"#E15759",
	"#76B7B2",
	"#EDC948",
	"#B07AA1",
	"#FF9DA7",
	"#9C755F",
	"#6B9AC4",
)


def render_result_svg(
	result: OptimizationResult,
	*,
	title: str = "",
	max_sheet_px_width: float = 960.0,
) -> str:
	"""Render a standalone SVG containing stacked sheet layouts with real coordinates.

	Shows sheet outer border, edge trim band, usable area boundary, placed pieces
	(ref, dimensions, rotation symbol), reusable remnants, scrap rectangles, and
	guillotine cut lines.
	"""
	if not result.used_sheets:
		heading = escape(title or f"Optimization {result.request_id} ({result.status.value})")
		return (
			'<svg xmlns="http://www.w3.org/2000/svg" width="760" height="120" viewBox="0 0 760 120">'
			'<rect width="760" height="120" fill="#f8fafc" stroke="#cbd5e1"/>'
			f'<text x="24" y="48" font-family="Inter, Arial, sans-serif" font-size="16" '
			f'font-weight="700" fill="#0f172a">{heading}</text>'
			f'<text x="24" y="78" font-family="Inter, Arial, sans-serif" font-size="13" fill="#64748b">'
			f'No sheets placed (status: {escape(result.status.value)}, '
			f'unplaced pieces: {result.summary.total_unplaced_pieces}).</text></svg>'
		)

	placements_by_sheet: dict[str, list[PiecePlacement]] = defaultdict(list)
	for pl in result.placements:
		placements_by_sheet[pl.sheet_instance_id].append(pl)

	rects_by_sheet: dict[str, list[RemainingRectangle]] = defaultdict(list)
	for rr in result.remaining_rectangles:
		rects_by_sheet[rr.sheet_instance_id].append(rr)

	cuts_by_sheet: dict[str, list[GuillotineCut]] = defaultdict(list)
	for cut in result.cutting_instructions:
		cuts_by_sheet[cut.sheet_instance_id].append(cut)

	# Assign deterministic color per piece_id
	unique_pids = sorted({p.piece_id for p in result.placements})
	color_map = {pid: PALETTE[i % len(PALETTE)] for i, pid in enumerate(unique_pids)}

	margin_x = 32.0
	card_gap = 28.0
	header_h = 56.0
	sheet_header_h = 34.0
	sheet_pad = 16.0
	canvas_w = max_sheet_px_width + margin_x * 2

	cards_svg: list[str] = []
	cursor_y = header_h + 12.0

	for us in result.used_sheets:
		scale = min(
			(max_sheet_px_width - sheet_pad * 2) / max(us.original_width_mm, 1.0),
			420.0 / max(us.original_height_mm, 1.0),
		)
		draw_w = us.original_width_mm * scale
		draw_h = us.original_height_mm * scale
		card_h = sheet_header_h + draw_h + sheet_pad * 2
		ox = margin_x + (max_sheet_px_width - draw_w) / 2.0
		oy = cursor_y + sheet_header_h + sheet_pad

		util_pct = (
			((us.used_piece_area_m2 + us.reusable_remnant_area_m2) / us.original_area_m2) * 100.0
			if us.original_area_m2 > 0
			else 0.0
		)
		yield_pct = (
			(us.used_piece_area_m2 / us.original_area_m2) * 100.0 if us.original_area_m2 > 0 else 0.0
		)
		sheet_title = (
			f"{us.sheet_instance_id}  [{us.source_type}]  "
			f"{us.original_width_mm:g}×{us.original_height_mm:g} mm"  # noqa: RUF001
		)
		sheet_stats = (
			f"Pieces: {len(placements_by_sheet[us.sheet_instance_id])}  |  "
			f"Yield: {yield_pct:.1f}%  |  Util (w/ rem): {util_pct:.1f}%  |  "
			f"Stages: {us.guillotine_stages_used}  |  First cut: {us.first_cut_orientation or '—'}"
		)

		parts = [
			f'<g class="sheet-card" data-sheet="{escape(us.sheet_instance_id)}">',
			f'<rect x="{margin_x:.1f}" y="{cursor_y:.1f}" width="{max_sheet_px_width:.1f}" '
			f'height="{card_h:.1f}" rx="8" fill="#ffffff" stroke="#cbd5e1" stroke-width="1"/>',
			f'<text x="{margin_x + 14:.1f}" y="{cursor_y + 22:.1f}" '
			'font-family="Inter, Arial, sans-serif" font-size="13" font-weight="700" fill="#0f172a">'
			f'{escape(sheet_title)}</text>',
			f'<text x="{margin_x + max_sheet_px_width - 14:.1f}" y="{cursor_y + 22:.1f}" '
			'text-anchor="end" font-family="Inter, Arial, sans-serif" font-size="11.5" fill="#475569">'
			f'{escape(sheet_stats)}</text>',
			# Outer sheet background (shows edge trim region in light amber/gray)
			f'<rect x="{ox:.2f}" y="{oy:.2f}" width="{draw_w:.2f}" height="{draw_h:.2f}" '
			'fill="#fde68a" fill-opacity="0.35" stroke="#1e293b" stroke-width="2"/>',
			# Usable interior region
			f'<rect x="{ox + us.usable_x_mm * scale:.2f}" y="{oy + us.usable_y_mm * scale:.2f}" '
			f'width="{us.usable_width_mm * scale:.2f}" height="{us.usable_height_mm * scale:.2f}" '
			'fill="#f8fafc" stroke="#64748b" stroke-width="0.9" stroke-dasharray="4,2"/>',
		]

		# Helper: Cartesian (y from bottom) -> SVG (y from top)
		def to_svg_y(y_mm: float, h_mm: float) -> float:
			return oy + (us.original_height_mm - (y_mm + h_mm)) * scale

		# Remaining rectangles (reusable remnants & scrap)
		for rr in rects_by_sheet[us.sheet_instance_id]:
			if rr.x_mm is None or rr.y_mm is None:
				continue
			rx = ox + rr.x_mm * scale
			ry = to_svg_y(rr.y_mm, rr.height_mm)
			rw = rr.width_mm * scale
			rh = rr.height_mm * scale
			if rr.reusable:
				parts.append(
					f'<g class="remnant"><title>{escape(rr.rect_id)}: '
					f'{rr.width_mm:g}×{rr.height_mm:g} mm ({rr.area_m2:.4f} m²)</title>'  # noqa: RUF001
					f'<rect x="{rx:.2f}" y="{ry:.2f}" width="{rw:.2f}" height="{rh:.2f}" '
					'fill="#dcfce7" fill-opacity="0.85" stroke="#15803d" stroke-width="1.2" '
					'stroke-dasharray="5,3"/>'
				)
				if rw > 42 and rh > 20:
					parts.append(
						f'<text x="{rx + rw / 2:.2f}" y="{ry + rh / 2 + 3:.2f}" text-anchor="middle" '
						'font-family="Inter, Arial, sans-serif" font-size="9" fill="#166534">'
						f'REM {rr.width_mm:g}×{rr.height_mm:g}</text>'  # noqa: RUF001
					)
				parts.append("</g>")
			else:
				parts.append(
					f'<g class="scrap"><title>{escape(rr.rect_id)}: '
					f'{rr.width_mm:g}×{rr.height_mm:g} mm ({rr.area_m2:.4f} m²)</title>'  # noqa: RUF001
					f'<rect x="{rx:.2f}" y="{ry:.2f}" width="{rw:.2f}" height="{rh:.2f}" '
					'fill="url(#scrap-hatch)" stroke="#94a3b8" stroke-width="0.6"/></g>'
				)

		# Placed pieces
		for pl in placements_by_sheet[us.sheet_instance_id]:
			if pl.x_mm is None or pl.y_mm is None:
				continue
			px = ox + pl.x_mm * scale
			py = to_svg_y(pl.y_mm, pl.height_mm)
			pw = pl.width_mm * scale
			ph = pl.height_mm * scale
			fill = color_map.get(pl.piece_id, "#4E79A7")
			rot_tag = " ↻" if pl.rotated else ""
			tooltip = (
				f"{pl.placement_id} | {pl.width_mm:g}×{pl.height_mm:g} mm | "  # noqa: RUF001
				f"pos ({pl.x_mm:g}, {pl.y_mm:g}){' [rotated]' if pl.rotated else ''}"
			)
			parts.append(
				f'<g class="piece"><title>{escape(tooltip)}</title>'
				f'<rect x="{px:.2f}" y="{py:.2f}" width="{pw:.2f}" height="{ph:.2f}" '
				f'fill="{fill}" fill-opacity="0.82" stroke="#0f172a" stroke-width="1"/>'
			)
			if pw > 48 and ph > 28:
				parts.append(
					f'<text x="{px + pw / 2:.2f}" y="{py + ph / 2 - 2:.2f}" text-anchor="middle" '
					'font-family="Inter, Arial, sans-serif" font-size="10.5" font-weight="700" fill="#ffffff">'
					f'{escape(pl.piece_id)}{rot_tag}</text>'
					f'<text x="{px + pw / 2:.2f}" y="{py + ph / 2 + 10:.2f}" text-anchor="middle" '
					'font-family="Inter, Arial, sans-serif" font-size="9" fill="#f1f5f9">'
					f'{pl.width_mm:g}×{pl.height_mm:g}</text>'  # noqa: RUF001
				)
			elif pw > 24 and ph > 13:
				parts.append(
					f'<text x="{px + pw / 2:.2f}" y="{py + ph / 2 + 3:.2f}" text-anchor="middle" '
					'font-family="Inter, Arial, sans-serif" font-size="8" font-weight="600" fill="#ffffff">'
					f'{escape(pl.piece_id)}</text>'
				)
			parts.append("</g>")

		# Guillotine cut lines
		for cut in cuts_by_sheet[us.sheet_instance_id]:
			pr = cut.parent_rect
			stroke_color = "#dc2626" if cut.stage == 1 else ("#2563eb" if cut.stage == 2 else "#7c3aed")
			dash = "none" if cut.stage == 1 else "4,2"
			if cut.orientation == "vertical":
				cx = ox + cut.position_mm * scale
				y1 = to_svg_y(pr.y_mm, 0)
				y2 = to_svg_y(pr.y_mm, pr.height_mm)
				parts.append(
					f'<line x1="{cx:.2f}" y1="{y1:.2f}" x2="{cx:.2f}" y2="{y2:.2f}" '
					f'stroke="{stroke_color}" stroke-width="1.1" stroke-dasharray="{dash}" '
					'stroke-opacity="0.75"/>'
				)
			else:
				cy = to_svg_y(cut.position_mm, 0)
				x1 = ox + pr.x_mm * scale
				x2 = ox + (pr.x_mm + pr.width_mm) * scale
				parts.append(
					f'<line x1="{x1:.2f}" y1="{cy:.2f}" x2="{x2:.2f}" y2="{cy:.2f}" '
					f'stroke="{stroke_color}" stroke-width="1.1" stroke-dasharray="{dash}" '
					'stroke-opacity="0.75"/>'
				)

		parts.append("</g>")
		cards_svg.append("".join(parts))
		cursor_y += card_h + card_gap

	canvas_h = cursor_y + 12.0
	heading = escape(title or f"{result.request_id} — {result.provider} ({result.status.value})")
	s = result.summary
	subtitle = (
		f"Sheets: {s.sheets_consumed}  |  Pieces: {s.total_placed_pieces}/{s.total_required_pieces}  |  "
		f"Yield: {s.production_yield_percent:.2f}%  |  Util (w/ Remnants): {s.material_utilization_percent:.2f}%  |  "
		f"Waste: {s.waste_percent:.2f}%  |  Kerf: {s.total_kerf_loss_area_m2:.4f} m²  |  "
		f"Trim: {s.total_trim_loss_area_m2:.4f} m²  |  Status: {result.optimality_status.value}"
	)

	return (
		f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas_w:.0f}" height="{canvas_h:.0f}" '
		f'viewBox="0 0 {canvas_w:.0f} {canvas_h:.0f}" style="background:#f1f5f9">'
		"<defs>"
		'<pattern id="scrap-hatch" width="8" height="8" patternUnits="userSpaceOnUse" '
		'patternTransform="rotate(45)">'
		'<rect width="8" height="8" fill="#e2e8f0"/>'
		'<line x1="0" y1="0" x2="0" y2="8" stroke="#94a3b8" stroke-width="1.5"/>'
		"</pattern>"
		"</defs>"
		f'<text x="{margin_x:.1f}" y="26" font-family="Inter, Arial, sans-serif" '
		f'font-size="16" font-weight="700" fill="#0f172a">{heading}</text>'
		f'<text x="{margin_x:.1f}" y="45" font-family="Inter, Arial, sans-serif" '
		f'font-size="11.5" fill="#475569">{escape(subtitle)}</text>'
		f'{"".join(cards_svg)}'
		"</svg>"
	)


# ---------------------------------------------------------------------------
# OPT-2 Interactive & Print-Safe Multi-Sheet SVG Rendering
# ---------------------------------------------------------------------------


def _esc(val: object) -> str:
	return escape("" if val is None else str(val), quote=True)


def _safe_pct(num: float, den: float) -> float:
	return round((num / den) * 100.0, 2) if den > 0 else 0.0


def format_cut_instruction_row(cut: dict) -> dict:
	"""Format a guillotine cut instruction with unambiguous parent section and subpanels."""
	seq = int(cut.get("sequence") or 0)
	stage = int(cut.get("stage") or 0)
	orient = str(cut.get("orientation") or "")
	pos = float(cut.get("position_mm") or 0.0)
	kerf = float(cut.get("kerf_mm") or 0.0)
	is_trim = bool(cut.get("is_trailing_trim"))
	pr = cut.get("parent_rect") or {}
	pr_x = float(pr.get("x_mm") or 0.0)
	pr_y = float(pr.get("y_mm") or 0.0)
	pr_w = float(pr.get("width_mm") or 0.0)
	pr_h = float(pr.get("height_mm") or 0.0)
	parent_rect_label = (
		f"{pr_w:g} × {pr_h:g} mm @ ({pr_x:g}, {pr_y:g})"  # noqa: RUF001
		if pr_w > 0 and pr_h > 0
		else "—"
	)
	child_rects = cut.get("child_rects") or []
	subpanels_label = (
		", ".join(
			f"{float(r.get('width_mm') or 0):g} × {float(r.get('height_mm') or 0):g}"  # noqa: RUF001
			for r in child_rects
			if float(r.get("width_mm") or 0) > 0 and float(r.get("height_mm") or 0) > 0
		)
		or "—"
	)
	return {
		"cut_id": f"C{seq}" if seq else "—",
		"sequence": seq,
		"stage": stage,
		"orientation": orient,
		"orientation_label": f"{orient}{' (trim)' if is_trim else ''}",
		"position_mm": pos,
		"kerf_mm": kerf,
		"parent_node_id": cut.get("parent_node_id"),
		"parent_rect_label": parent_rect_label,
		"subpanels_label": subpanels_label,
		"is_trailing_trim": is_trim,
	}


def render_interactive_sheet_svg(
	*,
	sheet: dict,
	placements: list[dict],
	remaining_rectangles: list[dict],
	cuts: list[dict],
	max_px_width: float = 960.0,
	max_px_height: float = 480.0,
	include_customer: bool = False,
	print_mode: bool = False,
) -> tuple[str, list[dict]]:
	"""Render one physical sheet SVG with verified guillotine cuts and callouts.

	Uses strict XML/HTML escaping and emits zero active scripts or inline event handlers.
	Never invents cuts from placement order. Returns ``(svg_markup, callout_rows)``.
	"""
	orig_w = max(float(sheet.get("original_width_mm") or 1.0), 1.0)
	orig_h = max(float(sheet.get("original_height_mm") or 1.0), 1.0)
	ux = float(sheet.get("usable_x_mm") or 0.0)
	uy = float(sheet.get("usable_y_mm") or 0.0)
	uw = max(float(sheet.get("usable_width_mm") or orig_w), 0.0)
	uh = max(float(sheet.get("usable_height_mm") or orig_h), 0.0)

	pad_left = 44.0
	pad_right = 24.0
	pad_top = 24.0
	pad_bottom = 38.0
	scale = min(
		max(max_px_width - pad_left - pad_right, 100.0) / orig_w,
		max(max_px_height - pad_top - pad_bottom, 80.0) / orig_h,
	)
	draw_w = orig_w * scale
	draw_h = orig_h * scale
	canvas_w = pad_left + draw_w + pad_right
	canvas_h = pad_top + draw_h + pad_bottom
	ox = pad_left
	oy = pad_top

	def to_svg_y(y_mm: float, h_mm: float = 0.0) -> float:
		return oy + (orig_h - (y_mm + h_mm)) * scale

	sid = str(sheet.get("sheet_instance_id") or sheet.get("source_sheet_id") or "SHEET")
	hatch_id = f"gf-scrap-{abs(hash(sid)) % 1_000_000}"

	# Deterministic piece color map
	unique_pids = sorted({str(p.get("piece_id") or "") for p in placements})
	color_map = {pid: PALETTE[i % len(PALETTE)] for i, pid in enumerate(unique_pids)}

	parts = [
		f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {canvas_w:.1f} {canvas_h:.1f}" '
		f'width="{canvas_w:.0f}" height="{canvas_h:.0f}" '
		f'data-base-width="{canvas_w:.1f}" data-base-height="{canvas_h:.1f}" '
		f'class="gf-sheet-svg" data-sheet-id="{_esc(sid)}" role="img" aria-label="Cut map for {_esc(sid)}">',
		"<defs>",
		f'<pattern id="{hatch_id}" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">',
		'<rect width="8" height="8" fill="#e2e8f0"/>',
		'<line x1="0" y1="0" x2="0" y2="8" stroke="#94a3b8" stroke-width="1.4"/>',
		"</pattern>",
		"</defs>",
		# Outer sheet border + trim region
		f'<rect x="{ox:.2f}" y="{oy:.2f}" width="{draw_w:.2f}" height="{draw_h:.2f}" '
		'fill="#fef3c7" fill-opacity="0.42" stroke="#0f172a" stroke-width="2"/>',
		# Usable area boundary
		f'<rect x="{ox + ux * scale:.2f}" y="{to_svg_y(uy, uh):.2f}" '
		f'width="{uw * scale:.2f}" height="{uh * scale:.2f}" '
		'fill="#ffffff" stroke="#475569" stroke-width="1" stroke-dasharray="5,3"/>',
	]

	# Dimension rulers + origin (0, 0) marker
	origin_x = ox
	origin_y = to_svg_y(0.0, 0.0)
	parts.append(
		f'<circle cx="{origin_x:.2f}" cy="{origin_y:.2f}" r="3.5" fill="#dc2626"/>'
		f'<text x="{origin_x + 5:.2f}" y="{origin_y + 15:.2f}" '
		'font-family="Inter, Arial, sans-serif" font-size="9.5" font-weight="700" fill="#dc2626">'
		'Origin (0,0) mm</text>'
		f'<text x="{ox + draw_w / 2:.2f}" y="{oy + draw_h + 26:.2f}" text-anchor="middle" '
		'font-family="Inter, Arial, sans-serif" font-size="10" font-weight="600" fill="#334155">'
		f'X: {orig_w:g} mm</text>'
		f'<text x="14" y="{oy + draw_h / 2:.2f}" text-anchor="middle" '
		f'transform="rotate(-90 14 {oy + draw_h / 2:.2f})" '
		'font-family="Inter, Arial, sans-serif" font-size="10" font-weight="600" fill="#334155">'
		f'Y: {orig_h:g} mm</text>'
	)

	# Remaining rectangles (reusable remnants & scrap)
	for rr in remaining_rectangles:
		if rr.get("x_mm") is None or rr.get("y_mm") is None:
			continue
		rx = ox + float(rr["x_mm"]) * scale
		rw = float(rr.get("width_mm") or 0.0) * scale
		rh = float(rr.get("height_mm") or 0.0) * scale
		ry = to_svg_y(float(rr["y_mm"]), float(rr.get("height_mm") or 0.0))
		rid = _esc(rr.get("rect_id") or "")
		r_area = float(rr.get("area_m2") or 0.0)
		if rr.get("reusable"):
			parts.append(
				f'<g class="gf-remnant" data-rect-id="{rid}">'
				f'<title>Remnant {rid}: {float(rr["width_mm"]):g}x{float(rr["height_mm"]):g} mm ({r_area:.4f} m2)</title>'
				f'<rect x="{rx:.2f}" y="{ry:.2f}" width="{rw:.2f}" height="{rh:.2f}" '
				'fill="#dcfce7" fill-opacity="0.88" stroke="#15803d" stroke-width="1.2" stroke-dasharray="5,3"/>'
			)
			if rw >= 44 and rh >= 22:
				parts.append(
					f'<text x="{rx + rw / 2:.2f}" y="{ry + rh / 2 + 3:.2f}" text-anchor="middle" '
					'font-family="Inter, Arial, sans-serif" font-size="8.5" font-weight="600" fill="#166534">'
					f'REM {float(rr["width_mm"]):g}x{float(rr["height_mm"]):g}</text>'
				)
			parts.append("</g>")
		else:
			parts.append(
				f'<g class="gf-scrap" data-rect-id="{rid}">'
				f'<title>Scrap {rid}: {float(rr["width_mm"]):g}x{float(rr["height_mm"]):g} mm ({r_area:.4f} m2)</title>'
				f'<rect x="{rx:.2f}" y="{ry:.2f}" width="{rw:.2f}" height="{rh:.2f}" '
				f'fill="url(#{hatch_id})" stroke="#94a3b8" stroke-width="0.6"/></g>'
			)

	# Placed pieces with automatic indexed callouts for dense/small layouts
	callout_rows: list[dict] = []
	dense_sheet = len(placements) >= 18
	for idx, pl in enumerate(placements, start=1):
		if pl.get("x_mm") is None or pl.get("y_mm") is None:
			continue
		p_w_mm = float(pl.get("width_mm") or 0.0)
		p_h_mm = float(pl.get("height_mm") or 0.0)
		p_x_mm = float(pl["x_mm"])
		p_y_mm = float(pl["y_mm"])
		px = ox + p_x_mm * scale
		py = to_svg_y(p_y_mm, p_h_mm)
		pw = p_w_mm * scale
		ph = p_h_mm * scale
		fill = "#f8fafc" if print_mode else color_map.get(str(pl.get("piece_id") or ""), "#4E79A7")
		text_color = "#0f172a" if print_mode else "#ffffff"
		sub_color = "#334155" if print_mode else "#f1f5f9"
		rotated = bool(pl.get("rotated"))
		rot_tag = " [R]" if rotated else ""
		pid = str(pl.get("placement_id") or pl.get("piece_id") or f"P{idx}")
		det_uid = str(pl.get("deterministic_piece_uid") or "")
		order_ref = str(pl.get("sales_order") or "")
		cust_ref = str(pl.get("customer_name") or pl.get("customer") or "") if include_customer else ""

		tip_parts = [pid, f"{p_w_mm:g}x{p_h_mm:g} mm", f"({p_x_mm:g}, {p_y_mm:g}) mm"]
		if rotated:
			tip_parts.append("ROTATED 90 deg")
		if order_ref:
			tip_parts.append(f"SO: {order_ref}")
		if cust_ref:
			tip_parts.append(f"Customer: {cust_ref}")
		tooltip = _esc(" | ".join(tip_parts))

		callout_rows.append(
			{
				"callout": idx,
				"placement_id": pid,
				"piece_id": str(pl.get("piece_id") or ""),
				"deterministic_piece_uid": det_uid,
				"item_code": str(pl.get("item_code") or ""),
				"width_mm": p_w_mm,
				"height_mm": p_h_mm,
				"x_mm": p_x_mm,
				"y_mm": p_y_mm,
				"rotated": rotated,
				"sales_order": order_ref,
				"customer": cust_ref,
				"operations_summary": str(pl.get("operations_summary") or ""),
			}
		)

		parts.append(
			f'<g class="gf-piece" data-placement-id="{_esc(pid)}" data-piece-uid="{_esc(det_uid)}" data-callout="{idx}" '
			f'data-sheet-id="{_esc(sid)}">'
			f"<title>{tooltip}</title>"
			f'<rect x="{px:.2f}" y="{py:.2f}" width="{pw:.2f}" height="{ph:.2f}" '
			f'fill="{fill}" fill-opacity="{"1.0" if print_mode else "0.86"}" '
			f'stroke="#0f172a" stroke-width="{"1.2" if print_mode else "1.0"}"/>'
		)
		if not dense_sheet and pw >= 60 and ph >= 32:
			piece_heading = f"#{idx} {pid}{rot_tag}"
			parts.append(
				f'<text x="{px + pw / 2:.2f}" y="{py + ph / 2 - 2:.2f}" text-anchor="middle" '
				f'font-family="Inter, Arial, sans-serif" font-size="9.5" font-weight="700" fill="{text_color}">'
				f'{_esc(piece_heading)}</text>'
				f'<text x="{px + pw / 2:.2f}" y="{py + ph / 2 + 10:.2f}" text-anchor="middle" '
				f'font-family="Inter, Arial, sans-serif" font-size="8.2" fill="{sub_color}">'
				f'{p_w_mm:g}x{p_h_mm:g}</text>'
			)
		else:
			# Indexed callout keeps dense/small sheets crisp and readable
			font_sz = 8.5 if (pw >= 18 and ph >= 14) else 6.5
			parts.append(
				f'<text x="{px + pw / 2:.2f}" y="{py + ph / 2 + font_sz * 0.35:.2f}" text-anchor="middle" '
				f'font-family="Inter, Arial, sans-serif" font-size="{font_sz:.1f}" font-weight="700" fill="{text_color}">'
				f"#{idx}</text>"
			)
		parts.append("</g>")

	# Verified guillotine cuts by stage (never invented from placement order)
	stage_colors = {1: "#dc2626", 2: "#2563eb", 3: "#7c3aed", 4: "#0f766e"}
	placed_badges: list[tuple[float, float]] = []
	for cut in cuts:
		cut_info = format_cut_instruction_row(cut)
		pr = cut.get("parent_rect") or {}
		stage = cut_info["stage"] or 1
		seq = cut_info["sequence"]
		pos = cut_info["position_mm"]
		orient = cut_info["orientation"] or "vertical"
		is_trim = cut_info["is_trailing_trim"]
		parent_node_id = cut.get("parent_node_id")
		stroke = stage_colors.get(stage, "#475569")
		dash = "2,2" if is_trim else ("none" if stage == 1 else "5,2")
		pr_x = float(pr.get("x_mm") or 0.0)
		pr_y = float(pr.get("y_mm") or 0.0)
		pr_w = float(pr.get("width_mm") or 0.0)
		pr_h = float(pr.get("height_mm") or 0.0)
		if orient == "vertical":
			x1 = x2 = ox + pos * scale
			y1 = to_svg_y(pr_y, 0.0)
			y2 = to_svg_y(pr_y, pr_h)
			lx, ly = x1 + 2, (y1 + y2) / 2
		else:
			y1 = y2 = to_svg_y(pos, 0.0)
			x1 = ox + pr_x * scale
			x2 = ox + (pr_x + pr_w) * scale
			lx, ly = (x1 + x2) / 2, y1 - 3

		# Stagger overlapping C-labels slightly so two cuts at the same line stay readable.
		for bx, by in placed_badges:
			if abs(lx - bx) < 14 and abs(ly - by) < 14:
				if orient == "vertical":
					ly = by + 16
				else:
					lx = bx + 16
		placed_badges.append((lx, ly))

		parent_highlight_rect = ""
		if pr_w > 0 and pr_h > 0:
			parent_highlight_rect = (
				f'<rect class="gf-cut-parent-highlight" '
				f'x="{ox + pr_x * scale:.2f}" y="{to_svg_y(pr_y, pr_h):.2f}" '
				f'width="{pr_w * scale:.2f}" height="{pr_h * scale:.2f}" '
				'fill="rgba(245,158,11,0.16)" stroke="#d97706" stroke-width="1.8" '
				'stroke-dasharray="6,3" pointer-events="none" style="display:none"/>'
			)

		parts.append(
			f'<g class="gf-cut" data-cut-id="{_esc(cut_info["cut_id"])}" data-cut-seq="{seq}" '
			f'data-cut-stage="{stage}" data-parent-node-id="{_esc(parent_node_id)}" '
			f'data-parent-rect="{pr_x:g},{pr_y:g},{pr_w:g},{pr_h:g}" data-sheet-id="{_esc(sid)}">'
			f'<title>{_esc(cut_info["cut_id"])} | Stage {stage} | {_esc(orient)} @ {pos:g} mm | '
			f'Kerf {cut_info["kerf_mm"]:g} mm | Parent: {_esc(cut_info["parent_rect_label"])}'
			f'{" [trailing trim]" if is_trim else ""}</title>'
			f'{parent_highlight_rect}'
			f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" '
			f'stroke="{stroke}" stroke-width="{"1.5" if stage == 1 else "1.1"}" '
			f'stroke-dasharray="{dash}" stroke-opacity="0.88"/>'
		)
		if seq and ((abs(y2 - y1) > 36) or (abs(x2 - x1) > 36)):
			parts.append(
				f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="7.5" fill="#ffffff" stroke="{stroke}" stroke-width="1.0"/>'
				f'<text x="{lx:.1f}" y="{ly + 2.5:.1f}" text-anchor="middle" '
				f'font-family="Inter, Arial, sans-serif" font-size="6.8" font-weight="700" fill="{stroke}">'
				f"C{seq}</text>"
			)
		parts.append("</g>")

	parts.append("</svg>")
	return "".join(parts), callout_rows


def render_plan_sheets_html(
	plan_payload: dict,
	*,
	title: str = "Cutting Plan Layout",
	revision_number: int = 1,
	plan_status: str = "",
	include_customer: bool = False,
) -> tuple[str, list[dict]]:
	"""Render interactive multi-group/sheet HTML view with legend, zoom/pan wrappers, and linked checklist."""
	summary = plan_payload.get("summary") or {}
	src_area = float(summary.get("total_source_area_m2") or 0.0)
	piece_area = float(summary.get("total_useful_piece_area_m2") or 0.0)
	rem_area = float(summary.get("total_reusable_remnant_area_m2") or 0.0)
	scrap_area = float(summary.get("total_scrap_area_m2") or 0.0)
	kerf_area = float(summary.get("total_kerf_loss_area_m2") or 0.0)
	trim_area = float(summary.get("total_trim_loss_area_m2") or 0.0)
	yield_pct = _safe_pct(piece_area, src_area)
	util_pct = _safe_pct(piece_area + rem_area, src_area)
	waste_pct = _safe_pct(scrap_area + kerf_area + trim_area, src_area)

	all_table_rows: list[dict] = []
	cards: list[str] = []
	tabs: list[str] = []
	sheet_global_idx = 0

	for grp in plan_payload.get("groups") or []:
		mat_key = str((grp.get("input") or {}).get("material", {}).get("material_key") or grp.get("material_key") or "Material")
		res = grp.get("result") or {}
		pls_by_sheet: dict[str, list[dict]] = defaultdict(list)
		for pl in res.get("placements") or []:
			pls_by_sheet[str(pl.get("sheet_instance_id") or "")].append(pl)
		rems_by_sheet: dict[str, list[dict]] = defaultdict(list)
		for rr in res.get("remaining_rectangles") or []:
			rems_by_sheet[str(rr.get("sheet_instance_id") or "")].append(rr)
		cuts_by_sheet: dict[str, list[dict]] = defaultdict(list)
		for cut in res.get("cutting_instructions") or []:
			cuts_by_sheet[str(cut.get("sheet_instance_id") or "")].append(cut)

		for us in res.get("used_sheets") or []:
			sheet_global_idx += 1
			sid = str(us.get("sheet_instance_id") or f"SHEET-{sheet_global_idx}")
			ordered_cuts = sorted(cuts_by_sheet.get(sid, []), key=lambda c: int(c.get("sequence") or 0))
			svg, callouts = render_interactive_sheet_svg(
				sheet=us,
				placements=pls_by_sheet.get(sid, []),
				remaining_rectangles=rems_by_sheet.get(sid, []),
				cuts=ordered_cuts,
				include_customer=include_customer,
			)
			for c_row in callouts:
				all_table_rows.append({"sheet": sid, "material": mat_key, **c_row})

			cut_rows_html = ""
			if ordered_cuts:
				tr_items = []
				for cut in ordered_cuts:
					info = format_cut_instruction_row(cut)
					tr_items.append(
						f'<tr class="gf-cut-row" data-cut-id="{_esc(info["cut_id"])}" '
						f'data-cut-seq="{info["sequence"]}" data-sheet-id="{_esc(sid)}">'
						f'<td><b>{_esc(info["cut_id"])}</b></td>'
						f'<td>{info["sequence"]}</td>'
						f'<td>{info["stage"]}</td>'
						f'<td>{_esc(info["orientation_label"])}</td>'
						f'<td>{info["position_mm"]:g}</td>'
						f'<td>{info["kerf_mm"]:g}</td>'
						f'<td>{_esc(info["parent_rect_label"])}</td>'
						f'<td>{_esc(info["subpanels_label"])}</td>'
						"</tr>"
					)
				cut_rows_html = (
					'<div class="gf-cut-table-wrap">'
					'<div class="gf-cut-table-title">Ordered Guillotine Cut Sequence (click a cut to highlight its parent section)</div>'
					f'<table class="table table-bordered table-condensed gf-cut-table" data-cut-table="{_esc(sid)}">'
					'<thead><tr><th>Cut ID</th><th>Seq</th><th>Stage</th><th>Orientation</th><th>Pos (mm)</th><th>Kerf (mm)</th><th>Parent Section</th><th>Subpanels (mm)</th></tr></thead>'
					f'<tbody>{"".join(tr_items)}</tbody></table></div>'
				)

			s_gross = float(us.get("original_area_m2") or 0.0)
			s_piece = float(us.get("used_piece_area_m2") or 0.0)
			s_rem = float(us.get("reusable_remnant_area_m2") or 0.0)
			tabs.append(
				f'<button type="button" class="gf-lv-tab{" is-active" if sheet_global_idx == 1 else ""}" '
				f'data-target-sheet="{_esc(sid)}">{_esc(sid)} ({_esc(mat_key)})</button>'
			)
			card_style = "" if sheet_global_idx == 1 else ' style="display:none"'
			cards.append(
				f'<div class="lv-card gf-lv-sheet-card" data-sheet-card="{_esc(sid)}"{card_style}>'
				f'<div class="lv-card-head">'
				f'<div><span class="lv-sheet-tag">{_esc(sid)}</span>'
				f'<span class="lv-sheet-dim">{_esc(us.get("item_code") or "")} • '
				f'Batch: {_esc(us.get("batch_no") or "—")} • '
				f'{float(us.get("original_width_mm") or 0):g}x{float(us.get("original_height_mm") or 0):g} mm • '
				f'{_esc(mat_key)} • Origin (0,0) BL • First cut: {_esc(us.get("first_cut_orientation") or "—")}</span></div>'
				f'<div class="lv-metrics">'
				f'<span class="lv-metric"><b>{len(callouts)}</b> pcs</span>'
				f'<span class="lv-metric"><b>{_safe_pct(s_piece, s_gross):.1f}%</b> yield</span>'
				f'<span class="lv-metric lv-util"><b>{_safe_pct(s_piece + s_rem, s_gross):.1f}%</b> util</span>'
				f'<span class="lv-metric"><b>{int(us.get("guillotine_stages_used") or 0)}</b> stages</span>'
				f'</div></div>'
				f'<div class="gf-lv-viewport" data-sheet-viewport="{_esc(sid)}">'
				f'<div class="gf-lv-canvas-stage">{svg}</div>'
				f'</div>'
				f'{cut_rows_html}'
				f'</div>'
			)

	header = (
		f'<div class="lv-header">'
		f'<div class="lv-title">'
		f'<div class="lv-job">{_esc(title)} (Rev {int(revision_number)})</div>'
		f'<div class="lv-sub">Provider: {_esc(plan_payload.get("provider") or "")} '
		f'({_esc(plan_payload.get("cut_type") or "Exact")}) • '
		f'Sheets: {int(summary.get("sheets_consumed") or 0)} • '
		f'Pieces: {int(summary.get("total_placed_pieces") or 0)}/{int(summary.get("total_required_pieces") or 0)} • '
		f'Yield: {yield_pct:.2f}% • Util: {util_pct:.2f}% • Waste: {waste_pct:.2f}% • '
		f'Kerf: {kerf_area:.4f} m² • Trim: {trim_area:.4f} m²</div>'
		f'</div>'
		f'<div class="lv-status">{_esc(plan_status or plan_payload.get("status") or "")}</div>'
		f'</div>'
	)
	toolbar = (
		'<div class="gf-lv-toolbar">'
		'<div class="gf-lv-tabs">' + "".join(tabs) + '</div>'
		'<div class="gf-lv-zoom">'
		'<button type="button" data-zoom-action="out" title="Zoom out">-</button>'
		'<span class="gf-lv-zoom-label" data-zoom-label>100%</span>'
		'<button type="button" data-zoom-action="in" title="Zoom in">+</button>'
		'<button type="button" data-zoom-action="fit" title="Fit sheet to container">Fit</button>'
		'<button type="button" data-zoom-action="reset" title="Reset view to 100%">Reset</button>'
		'</div></div>'
	)
	legend = (
		'<div class="lv-legend"><span class="lv-legend-title">Legend</span>'
		'<span class="lv-chip"><i style="background:#dc2626"></i>Stage 1 Cut</span>'
		'<span class="lv-chip"><i style="background:#2563eb"></i>Stage 2 Cut</span>'
		'<span class="lv-chip"><i style="background:#7c3aed"></i>Stage 3 Cut</span>'
		'<span class="lv-chip"><i style="background:#dcfce7;border:1px solid #15803d"></i>Reusable Remnant</span>'
		'<span class="lv-chip"><i style="background:#e2e8f0;border:1px solid #94a3b8"></i>Scrap</span>'
		'<span class="lv-chip"><i style="background:#fef3c7;border:1px solid #d97706"></i>Edge Trim</span>'
		'</div>'
	)
	return "\n".join([header, toolbar, *cards, legend]), all_table_rows

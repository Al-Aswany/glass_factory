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

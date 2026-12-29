"""Permission-checked workshop print rendering with local Code128/QR generation.

Zero external services are called. Zero cost or valuation values appear on any
workshop document (Cut Map Pack or Piece Labels).
"""

from __future__ import annotations

import io
from collections import defaultdict
from html import escape
from typing import Any

from glass_factory.glass_factory.optimization.svg_renderer import (
	format_cut_instruction_row,
	render_interactive_sheet_svg,
)

# ---------------------------------------------------------------------------
# Pure-Python Code 128B Encoder & Round-Trip Verifier (zero external deps)
# ---------------------------------------------------------------------------

# Official ISO/IEC 15417 Code 128 bar/space width patterns (107 symbols, values 0..106).
CODE128_PATTERNS: tuple[str, ...] = (
	"212222", "222122", "222221", "121223", "121322", "131222", "122213", "122312",
	"132212", "221213", "221312", "231212", "112232", "122132", "122231", "113222",
	"123122", "123221", "223211", "221132", "221231", "213212", "223112", "312131",
	"311222", "321122", "321221", "312212", "322112", "322211", "212123", "212321",
	"232121", "111323", "131123", "131321", "112313", "132113", "132311", "211313",
	"231113", "231311", "112133", "112331", "132131", "113123", "113321", "133121",
	"313121", "211331", "231131", "213113", "213311", "213131", "311123", "311321",
	"331121", "312113", "312311", "332111", "314111", "221411", "431111", "111224",
	"111422", "121124", "121421", "141122", "141221", "112214", "112412", "122114",
	"122411", "142112", "142211", "241211", "221114", "413111", "241112", "134111",
	"111242", "121142", "121241", "114212", "124112", "124211", "411212", "421112",
	"421211", "212141", "214121", "412121", "111143", "111341", "131141", "114113",
	"114311", "411113", "411311", "113141", "114131", "311141", "411131", "211412",
	"211214", "211232", "2331112",
)
_PATTERN_TO_CODE: dict[str, int] = {pat: idx for idx, pat in enumerate(CODE128_PATTERNS)}
_CODE128_START_B = 104
_CODE128_STOP = 106


def sanitize_code128b(text: str) -> str:
	"""Restrict string to printable ASCII (32..126) for Code 128B encoding."""
	cleaned = "".join(ch if 32 <= ord(ch) <= 126 else "-" for ch in str(text or ""))
	return cleaned or "PIECE"


def encode_code128_modules(text: str) -> str:
	"""Encode ASCII text into Code 128B binary module string ('1'=bar, '0'=space)."""
	data = sanitize_code128b(text)
	codes = [_CODE128_START_B]
	checksum = _CODE128_START_B
	for pos, ch in enumerate(data, start=1):
		val = ord(ch) - 32
		codes.append(val)
		checksum += pos * val
	codes.append(checksum % 103)
	codes.append(_CODE128_STOP)

	modules: list[str] = []
	for code in codes:
		pattern = CODE128_PATTERNS[code]
		for i, width_ch in enumerate(pattern):
			bit = "1" if i % 2 == 0 else "0"
			modules.append(bit * int(width_ch))
	return "".join(modules)


def decode_code128_modules(modules: str) -> str:
	"""Decode a Code 128B binary module string and verify its Mod-103 checksum."""
	if not modules:
		raise ValueError("Empty barcode module string.")
	# Run-length encode '1'/'0' runs
	runs: list[str] = []
	cur = modules[0]
	count = 1
	for ch in modules[1:]:
		if ch == cur:
			count += 1
		else:
			runs.append(str(count))
			cur = ch
			count = 1
	runs.append(str(count))

	# Every symbol before STOP has 6 runs; STOP has 7 runs.
	if len(runs) < 19 or (len(runs) - 7) % 6 != 0:
		raise ValueError(f"Invalid Code 128 run length ({len(runs)} runs).")

	stop_pat = "".join(runs[-7:])
	if stop_pat != CODE128_PATTERNS[_CODE128_STOP]:
		raise ValueError("Invalid Code 128 STOP pattern.")

	codes: list[int] = []
	for i in range(0, len(runs) - 7, 6):
		pat = "".join(runs[i : i + 6])
		if pat not in _PATTERN_TO_CODE:
			raise ValueError(f"Unknown Code 128 pattern: {pat}")
		codes.append(_PATTERN_TO_CODE[pat])

	if len(codes) < 2 or codes[0] != _CODE128_START_B:
		raise ValueError("Expected Code 128 Start B symbol.")

	expected_chk = codes[-1]
	data_codes = codes[1:-1]
	actual_chk = (codes[0] + sum(pos * val for pos, val in enumerate(data_codes, start=1))) % 103
	if actual_chk != expected_chk:
		raise ValueError(f"Code 128 checksum mismatch: expected {expected_chk}, got {actual_chk}.")

	return "".join(chr(val + 32) for val in data_codes)


def render_code128_svg(text: str, *, bar_height_px: int = 32, quiet_zone: int = 6) -> str:
	"""Render a crisp, scannable inline SVG Code 128B barcode (zero external requests)."""
	modules = encode_code128_modules(text)
	total_w = len(modules) + quiet_zone * 2
	rects: list[str] = []
	i = 0
	n = len(modules)
	while i < n:
		if modules[i] == "1":
			j = i + 1
			while j < n and modules[j] == "1":
				j += 1
			rects.append(f'<rect x="{i + quiet_zone}" y="0" width="{j - i}" height="{bar_height_px}" fill="#000"/>')
			i = j
		else:
			i += 1
	return (
		f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total_w} {bar_height_px}" '
		f'class="gf-barcode-svg" role="img" aria-label="Barcode {escape(sanitize_code128b(text), quote=True)}" '
		'shape-rendering="crispEdges">'
		f'<rect width="{total_w}" height="{bar_height_px}" fill="#fff"/>'
		f'{"".join(rects)}</svg>'
	)


def render_local_qr_svg(text: str, *, scale: int = 2) -> str | None:
	"""Render an inline SVG QR code using optional local ``pyqrcode`` when installed."""
	try:
		import pyqrcode  # type: ignore[import-not-found]
	except ImportError:
		return None
	qr = pyqrcode.create(str(text or "PIECE"), error="M")
	svg_method = getattr(qr, "svg", None)
	if callable(svg_method):
		buf = io.BytesIO()
		try:
			svg_method(buf, scale=scale, quiet_zone=2, xmldecl=False, omithw=True)
		except TypeError:
			buf = io.BytesIO()
			svg_method(buf, scale=scale, quiet_zone=2, xmldecl=False)
		svg_text = buf.getvalue().decode("utf-8").strip()
		return svg_text or None
	svg_inline = getattr(qr, "svg_inline", None)
	if callable(svg_inline):
		svg_text = str(svg_inline(scale=scale, quiet_zone=2) or "").strip()
		return svg_text or None
	return None


def _esc(val: Any) -> str:
	return escape("" if val is None else str(val), quote=True)


def _chunk(items: list[dict], size: int) -> list[list[dict]]:
	return [items[i : i + size] for i in range(0, len(items), max(1, size))]


def _watermark_html(enabled: bool) -> str:
	if not enabled:
		return ""
	return '<div class="gf-watermark">DRAFT &mdash; DO NOT CUT</div>'


def render_workshop_print_blocked_html(
	*,
	job_name: str,
	document_title: str,
	heading: str,
	reason: str,
	guidance: str,
	status_badge: str = "PRINTING BLOCKED",
) -> str:
	"""Render a self-contained blocked workshop print state page.

	Contains zero cutting instructions, zero SVGs, zero barcodes/QR codes,
	zero piece labels, and zero cost fields so Frappe Print Preview cleanly
	replaces any previous standard draft preview.
	"""
	return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>{_esc(job_name)} — {_esc(document_title)} Unavailable</title>
<style>
@page {{ size: A4 portrait; margin: 16mm; }}
* {{ box-sizing: border-box; }}
body {{
	font-family: Inter, Arial, sans-serif;
	color: #0f172a;
	background: #f8fafc;
	margin: 0;
	padding: 24mm 16mm;
}}
.gf-blocked-card {{
	max-width: 170mm;
	margin: 0 auto;
	background: #ffffff;
	border: 2px solid #b91c1c;
	border-radius: 6px;
	padding: 12mm 14mm;
}}
.gf-blocked-badge {{
	display: inline-block;
	background: #fef2f2;
	color: #b91c1c;
	border: 1px solid #fecaca;
	font-weight: 700;
	font-size: 9pt;
	letter-spacing: 0.08em;
	text-transform: uppercase;
	padding: 2mm 4mm;
	border-radius: 4px;
	margin-bottom: 6mm;
}}
.gf-blocked-card h1 {{
	font-size: 16pt;
	margin: 0 0 3mm;
	color: #7f1d1d;
}}
.gf-blocked-meta {{
	font-size: 9.5pt;
	color: #475569;
	border-bottom: 1px solid #e2e8f0;
	padding-bottom: 4mm;
	margin-bottom: 5mm;
}}
.gf-blocked-reason {{
	font-size: 10.5pt;
	line-height: 1.45;
	margin: 0 0 5mm;
	color: #0f172a;
}}
.gf-blocked-guidance {{
	font-size: 9.5pt;
	line-height: 1.45;
	background: #fff7ed;
	border-left: 3px solid #c2410c;
	padding: 3.5mm 4.5mm;
	color: #7c2d12;
}}
.gf-blocked-footer {{
	margin-top: 6mm;
	font-size: 8.5pt;
	color: #64748b;
}}
</style>
</head>
<body>
<div class="gf-blocked-card" data-gf-print-blocked="1">
	<div class="gf-blocked-badge">{_esc(status_badge)}</div>
	<h1>{_esc(heading)}</h1>
	<div class="gf-blocked-meta">
		<strong>Cutting Job:</strong> {_esc(job_name)} &nbsp;|&nbsp;
		<strong>Document:</strong> {_esc(document_title)}
	</div>
	<p class="gf-blocked-reason">{_esc(reason)}</p>
	<div class="gf-blocked-guidance"><strong>Next Step:</strong> {_esc(guidance)}</div>
	<div class="gf-blocked-footer">
		No cutting instructions, diagrams, piece labels, or barcodes are issued for this state.
		Do not cut glass from this notice.
	</div>
</div>
</body>
</html>"""


def _print_styles(*, page_size: str = "A4 landscape", label_w_mm: float = 100.0, label_h_mm: float = 60.0) -> str:
	return f"""
<style>
@page {{ size: {page_size}; margin: 10mm; }}
* {{ box-sizing: border-box; }}
body {{ font-family: Inter, Arial, sans-serif; color: #0f172a; margin: 0; padding: 0; font-size: 10pt; }}
.gf-page {{ position: relative; page-break-after: always; padding: 4mm; }}
.gf-page:last-child {{ page-break-after: auto; }}
.gf-watermark {{
	position: fixed; top: 42%; left: 10%; right: 10%; text-align: center;
	font-size: 36pt; font-weight: 900; color: rgba(220, 38, 38, 0.16);
	transform: rotate(-24deg); pointer-events: none; z-index: 999;
	letter-spacing: 3px; border: 4px solid rgba(220, 38, 38, 0.16); padding: 8px;
}}
.gf-head {{ display: flex; justify-content: space-between; border-bottom: 2px solid #0f172a; padding-bottom: 6px; margin-bottom: 8px; }}
.gf-head h1 {{ margin: 0; font-size: 14pt; }}
.gf-meta {{ font-size: 8.5pt; color: #334155; }}
.gf-svg-box {{ text-align: center; margin: 6px 0 8px; }}
.gf-sheet-svg {{ max-width: 100%; height: auto; border: 1px solid #cbd5e1; }}
table.gf-tbl {{ width: 100%; border-collapse: collapse; font-size: 8pt; margin-top: 6px; }}
table.gf-tbl th, table.gf-tbl td {{ border: 1px solid #94a3b8; padding: 3px 5px; text-align: left; word-break: break-word; }}
table.gf-tbl th {{ background: #e2e8f0; font-weight: 700; }}
.gf-subhead {{ font-size: 9pt; font-weight: 700; margin: 8px 0 3px; }}
.gf-label-page {{
	position: relative; width: {label_w_mm:g}mm; height: {label_h_mm:g}mm;
	page-break-after: always; padding: 3mm; border: 0.4mm solid #0f172a;
	display: flex; flex-direction: column; justify-content: space-between; overflow: hidden;
}}
.gf-label-page:last-child {{ page-break-after: auto; }}
.gf-label-top {{ display: flex; justify-content: space-between; align-items: baseline; border-bottom: 1px solid #0f172a; padding-bottom: 1.5mm; }}
.gf-label-job {{ font-size: 8pt; font-weight: 700; }}
.gf-label-idx {{ font-size: 8pt; font-weight: 700; background: #0f172a; color: #fff; padding: 0.5mm 1.8mm; }}
.gf-label-dims {{ font-size: 13pt; font-weight: 800; margin: 1.5mm 0 0.5mm; }}
.gf-label-body {{ font-size: 7.2pt; line-height: 1.28; overflow-wrap: anywhere; }}
.gf-label-codes {{ display: flex; align-items: center; justify-content: space-between; gap: 2mm; margin-top: 1.5mm; }}
.gf-barcode-svg {{ width: 100%; max-height: 13mm; display: block; }}
.gf-label-qr {{ width: 13mm; height: 13mm; flex: 0 0 13mm; display: flex; align-items: center; justify-content: center; overflow: hidden; }}
.gf-label-qr svg {{ width: 100%; height: 100%; max-width: 13mm; max-height: 13mm; display: block; }}
.gf-label-uid {{ font-family: monospace; font-size: 6.5pt; text-align: center; margin-top: 0.5mm; word-break: break-all; }}
@media print {{
	.gf-page, .gf-label-page {{ border: none; }}
	.gf-label-page {{ border: 0.3mm dashed #94a3b8; }}
}}
</style>
"""


def render_cut_map_pack_html(
	*,
	job_name: str,
	revision_number: int,
	plan_name: str,
	plan_payload: dict[str, Any],
	draft_watermark: bool = False,
	include_customer: bool = True,
	rows_per_continuation_page: int = 18,
) -> str:
	"""Render workshop Cut Map Pack HTML — one physical sheet per starting page.

	Dense sheets automatically emit labelled continuation pages (Page k of N).
	Zero cost or valuation fields are rendered.
	"""
	pages: list[str] = []
	watermark = _watermark_html(draft_watermark)

	for grp in plan_payload.get("groups") or []:
		mat_key = str((grp.get("input") or {}).get("material", {}).get("material_key") or grp.get("material_key") or "")
		thickness = (grp.get("input") or {}).get("material", {}).get("thickness_mm") or ""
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
			sid = str(us.get("sheet_instance_id") or "SHEET")
			sheet_cuts = sorted(cuts_by_sheet.get(sid, []), key=lambda c: int(c.get("sequence") or 0))
			sheet_rems = [r for r in rems_by_sheet.get(sid, []) if r.get("reusable")]
			svg, callouts = render_interactive_sheet_svg(
				sheet=us,
				placements=pls_by_sheet.get(sid, []),
				remaining_rectangles=rems_by_sheet.get(sid, []),
				cuts=sheet_cuts,
				max_px_width=920.0,
				max_px_height=420.0,
				include_customer=include_customer,
				print_mode=True,
			)

			# Split tables cleanly onto continuation pages if dense
			cut_chunks = _chunk(sheet_cuts, rows_per_continuation_page) if len(sheet_cuts) > 10 else [sheet_cuts]
			piece_chunks = _chunk(callouts, rows_per_continuation_page) if len(callouts) > 12 else [callouts]
			extra_pages = max(0, len(cut_chunks) - 1) + max(0, len(piece_chunks) - 1)
			total_pages_for_sheet = 1 + extra_pages

			def _header(page_no: int, cont: bool = False) -> str:
				suffix = " — Continued" if cont else ""
				return (
					f'<div class="gf-head">'
					f'<div><h1>{_esc(job_name)} &bull; Rev {int(revision_number)} &bull; {_esc(sid)}{suffix}</h1>'
					f'<div class="gf-meta">Plan: {_esc(plan_name)} | Material: {_esc(mat_key)} '
					f'| Thickness: {_esc(thickness)} mm | '
					f'Size: {float(us.get("original_width_mm") or 0):g}x{float(us.get("original_height_mm") or 0):g} mm '
					f'| Warehouse: {_esc(us.get("warehouse") or "—")} | Batch: {_esc(us.get("batch_no") or "—")}</div>'
					f'<div class="gf-meta">Origin: (0,0) mm Bottom-Left | '
					f'First Cut: {_esc(us.get("first_cut_orientation") or "—")} | '
					f'Stages Used: {int(us.get("guillotine_stages_used") or 0)}</div></div>'
					f'<div class="gf-meta"><b>Page {page_no} of {total_pages_for_sheet}</b>'
					f'{"<br><span style=\"color:#dc2626;font-weight:700\">DRAFT — DO NOT CUT</span>" if draft_watermark else ""}'
					f'</div></div>'
				)

			def _remnant_table() -> str:
				if not sheet_rems:
					return '<div class="gf-meta">No reusable remnants recovered from this sheet.</div>'
				rows = "".join(
					f"<tr><td>{_esc(r.get('rect_id'))}</td>"
					f"<td>{float(r.get('width_mm') or 0):g} x {float(r.get('height_mm') or 0):g}</td>"
					f"<td>{float(r.get('area_m2') or 0):.4f}</td>"
					f"<td>({float(r.get('x_mm') or 0):g}, {float(r.get('y_mm') or 0):g})</td></tr>"
					for r in sheet_rems
				)
				return (
					'<div class="gf-subhead">Remnant Recovery</div>'
					'<table class="gf-tbl"><thead><tr><th>ID</th><th>Size (mm)</th><th>Area (m²)</th><th>Origin (mm)</th></tr></thead>'
					f"<tbody>{rows}</tbody></table>"
				)

			def _cuts_table(rows_slice: list[dict]) -> str:
				if not rows_slice:
					return '<div class="gf-meta">No guillotine cuts recorded.</div>'
				rows = []
				for c in rows_slice:
					info = format_cut_instruction_row(c)
					rows.append(
						f"<tr><td><b>{_esc(info['cut_id'])}</b></td>"
						f"<td>{info['sequence']}</td>"
						f"<td>{info['stage']}</td>"
						f"<td>{_esc(info['orientation_label'])}</td>"
						f"<td>{info['position_mm']:g}</td>"
						f"<td>{info['kerf_mm']:g}</td>"
						f"<td>{_esc(info['parent_rect_label'])}</td>"
						f"<td>{_esc(info['subpanels_label'])}</td></tr>"
					)
				return (
					'<div class="gf-subhead">Ordered Guillotine Cuts (Origin Bottom-Left)</div>'
					'<table class="gf-tbl"><thead><tr><th>Cut ID</th><th>Seq</th><th>Stage</th><th>Orientation</th><th>Pos (mm)</th><th>Kerf (mm)</th><th>Parent Section</th><th>Subpanels (mm)</th></tr></thead>'
					f"<tbody>{''.join(rows)}</tbody></table>"
				)

			def _pieces_table(rows_slice: list[dict]) -> str:
				if not rows_slice:
					return '<div class="gf-meta">No pieces placed on this sheet.</div>'
				rows = "".join(
					f"<tr><td>#{r['callout']}</td>"
					f"<td>{_esc(r['placement_id'])}</td>"
					f"<td style='font-family:monospace;font-size:6.8pt'>{_esc(r.get('deterministic_piece_uid') or '—')}</td>"
					f"<td>{r['width_mm']:g} x {r['height_mm']:g}{' [R]' if r['rotated'] else ''}</td>"
					f"<td>({r['x_mm']:g}, {r['y_mm']:g})</td>"
					f"<td>{_esc(r['sales_order'])}</td>"
					+ (f"<td>{_esc(r['customer'])}</td>" if include_customer else "")
					+ f"<td>{_esc(r['operations_summary'])}</td><td>&#9744;</td></tr>"
					for r in rows_slice
				)
				cust_th = "<th>Customer</th>" if include_customer else ""
				return (
					'<div class="gf-subhead">Piece Checklist</div>'
					f'<table class="gf-tbl"><thead><tr><th>#</th><th>Piece ID</th><th>Trace UID</th><th>Placed (mm)</th><th>Origin (mm)</th><th>Order</th>{cust_th}<th>Operations</th><th>Cut</th></tr></thead>'
					f"<tbody>{rows}</tbody></table>"
				)

			# Page 1: diagram + first slice of cuts/pieces (or summary when dense)
			page_no = 1
			if total_pages_for_sheet == 1:
				pages.append(
					f'<section class="gf-page" data-sheet="{_esc(sid)}" data-page="{page_no}">'
					f'{watermark}{_header(page_no)}'
					f'<div class="gf-svg-box">{svg}</div>'
					f'{_cuts_table(cut_chunks[0])}'
					f'{_pieces_table(piece_chunks[0])}'
					f'{_remnant_table()}'
					"</section>"
				)
			else:
				pages.append(
					f'<section class="gf-page" data-sheet="{_esc(sid)}" data-page="{page_no}">'
					f'{watermark}{_header(page_no)}'
					f'<div class="gf-svg-box">{svg}</div>'
					f'{_remnant_table()}'
					"</section>"
				)
				for c_slice in cut_chunks:
					page_no += 1
					pages.append(
						f'<section class="gf-page" data-sheet="{_esc(sid)}" data-page="{page_no}">'
						f'{watermark}{_header(page_no, cont=True)}'
						f'{_cuts_table(c_slice)}'
						"</section>"
					)
				for p_slice in piece_chunks:
					page_no += 1
					pages.append(
						f'<section class="gf-page" data-sheet="{_esc(sid)}" data-page="{page_no}">'
						f'{watermark}{_header(page_no, cont=True)}'
						f'{_pieces_table(p_slice)}'
						"</section>"
					)

	body = "\n".join(pages) or f'<section class="gf-page">{watermark}<p>No sheets available in this plan.</p></section>'
	return f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{_esc(job_name)} Cut Map Pack</title>{_print_styles(page_size='A4 landscape')}</head><body>{body}</body></html>"


def render_piece_labels_html(
	*,
	job_name: str,
	revision_number: int,
	plan_name: str,
	plan_payload: dict[str, Any],
	draft_watermark: bool = False,
	include_customer: bool = True,
	label_width_mm: float = 100.0,
	label_height_mm: float = 60.0,
	include_qr_if_available: bool = True,
) -> str:
	"""Render strictly one physical label page per placed glass piece.

	Uses locally generated Code 128B SVG barcodes (plus optional local PyQRCode SVG).
	Default label size: 100 x 60 mm. Zero external services; zero cost fields.
	"""
	all_pieces: list[tuple[str, dict]] = []
	for grp in plan_payload.get("groups") or []:
		mat_key = str((grp.get("input") or {}).get("material", {}).get("material_key") or grp.get("material_key") or "")
		for pl in (grp.get("result") or {}).get("placements") or []:
			all_pieces.append((mat_key, pl))

	total = len(all_pieces)
	watermark = _watermark_html(draft_watermark)
	labels: list[str] = []

	for idx, (mat_key, pl) in enumerate(all_pieces, start=1):
		placement_id = str(pl.get("placement_id") or pl.get("piece_id") or f"P{idx}")
		trace_id = str(pl.get("deterministic_piece_uid") or placement_id or f"{job_name}-R{revision_number}-P{idx}")
		barcode_svg = render_code128_svg(trace_id)
		qr_svg = render_local_qr_svg(trace_id, scale=2) if include_qr_if_available else None
		orig_w = float(pl.get("original_width_mm") or pl.get("width_mm") or 0.0)
		orig_h = float(pl.get("original_height_mm") or pl.get("height_mm") or 0.0)
		cust_line = (
			f"<div><b>Customer:</b> {_esc(pl.get('customer_name') or pl.get('customer') or '—')}</div>"
			if include_customer
			else ""
		)
		qr_block = f'<div class="gf-label-qr">{qr_svg}</div>' if qr_svg else ""
		labels.append(
			f'<div class="gf-label-page" data-piece-index="{idx}" data-placement-id="{_esc(placement_id)}" data-piece-uid="{_esc(trace_id)}">'
			f'{watermark}'
			f'<div class="gf-label-top">'
			f'<span class="gf-label-job">{_esc(job_name)} &bull; Rev {int(revision_number)} &bull; {_esc(placement_id)}</span>'
			f'<span class="gf-label-idx">{idx} / {total}</span>'
			f'</div>'
			f'<div class="gf-label-dims">{orig_w:g} &times; {orig_h:g} mm</div>'
			f'<div class="gf-label-body">'
			f'<div><b>Material:</b> {_esc(mat_key)} | <b>Sheet:</b> {_esc(pl.get("sheet_instance_id") or "")}</div>'
			f'<div><b>Order:</b> {_esc(pl.get("sales_order") or "—")} | <b>Item:</b> {_esc(pl.get("item_code") or "—")}</div>'
			f'{cust_line}'
			f'<div><b>Ops:</b> {_esc(pl.get("operations_summary") or "Cut only")}</div>'
			f'</div>'
			f'<div>'
			f'<div class="gf-label-codes"><div style="flex:1 1 auto">{barcode_svg}</div>{qr_block}</div>'
			f'<div class="gf-label-uid">{_esc(trace_id)}</div>'
			f'</div>'
			f'</div>'
		)

	page_size = f"{label_width_mm:g}mm {label_height_mm:g}mm"
	body = "\n".join(labels) or f'<div class="gf-label-page">{watermark}<div>No pieces in plan.</div></div>'
	return (
		f"<!DOCTYPE html><html><head><meta charset='utf-8'>"
		f"<title>{_esc(job_name)} Piece Labels ({total})</title>"
		f"{_print_styles(page_size=page_size, label_w_mm=label_width_mm, label_h_mm=label_height_mm)}"
		f"</head><body>{body}</body></html>"
	)

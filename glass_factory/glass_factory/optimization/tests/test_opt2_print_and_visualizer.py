"""OPT-2 print, Code 128B round-trip decode, SVG safety, and legacy visualizer tests."""

from __future__ import annotations

import sys
import types
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from glass_factory.glass_factory.optimization.print_renderer import (
	decode_code128_modules,
	encode_code128_modules,
	render_code128_svg,
	render_cut_map_pack_html,
	render_local_qr_svg,
	render_piece_labels_html,
)
from glass_factory.glass_factory.optimization.svg_renderer import (
	render_interactive_sheet_svg,
	render_plan_sheets_html,
)


def _extract_modules_from_svg(svg_text: str) -> str:
	"""Parse rendered SVG <rect> bar geometry back into a binary module string."""
	root = ET.fromstring(svg_text)
	ns = "{http://www.w3.org/2000/svg}"
	vb = [int(float(v)) for v in root.attrib["viewBox"].split()]
	total_w = vb[2]
	bits = ["0"] * total_w
	for rect in root.findall(f"{ns}rect"):
		if rect.attrib.get("fill") == "#000":
			x = int(rect.attrib["x"])
			w = int(rect.attrib["width"])
			for pos in range(x, x + w):
				bits[pos] = "1"
	# Strip outer quiet zone zeros
	return "".join(bits).strip("0")


@pytest.mark.parametrize(
	"code_text",
	[
		"SO-001:SOI-001:ROW-1-A1B2C3-U001",
		"GF-CUT-2026-00001-R2-P12",
		"LONG-ORDER-ID/ITEM-999#04",
	],
)
def test_code128_svg_round_trip_decode(code_text: str):
	modules = encode_code128_modules(code_text)
	assert decode_code128_modules(modules) == code_text

	svg = render_code128_svg(code_text)
	extracted = _extract_modules_from_svg(svg)
	assert decode_code128_modules(extracted) == code_text

	# Corrupted checksum must fail decode
	flipped = ("0" if modules[15] == "1" else "1")
	corrupted = modules[:15] + flipped + modules[16:]
	with pytest.raises(ValueError):
		decode_code128_modules(corrupted)


def _dense_plan_payload(piece_count: int = 24) -> dict:
	placements = []
	for i in range(1, piece_count + 1):
		col = (i - 1) % 6
		row = (i - 1) // 6
		placements.append(
			{
				"placement_id": f"P{i}#1",
				"piece_id": f"P{i}",
				"deterministic_piece_uid": f"SO-1:SOI-1:R{i}-UID{i:03d}",
				"sheet_instance_id": "SHEET-001#1",
				"source_sheet_id": "SHEET-001",
				"x_mm": 10.0 + col * 500.0,
				"y_mm": 10.0 + row * 600.0,
				"width_mm": 480.0,
				"height_mm": 580.0,
				"original_width_mm": 480.0,
				"original_height_mm": 580.0,
				"rotated": i % 3 == 0,
				"sales_order": "SO-2026-0001",
				"customer_name": "Very Long Architectural Glass & Facades LLC <script>alert(1)</script>",
				"item_code": "GLS-CLEAR-8MM-480X580-POL-TMP",
				"operations_summary": "POL-TMP-HOL04",
			}
		)
	cuts = [
		{
			"sheet_instance_id": "SHEET-001#1",
			"sequence": s,
			"stage": 1 if s < 6 else 2,
			"orientation": "vertical" if s < 6 else "horizontal",
			"position_mm": 500.0 * (s if s < 6 else 1),
			"kerf_mm": 3.0,
			"parent_rect": {"x_mm": 0.0, "y_mm": 0.0, "width_mm": 3200.0, "height_mm": 2600.0},
		}
		for s in range(1, 14)
	]
	return {
		"provider": "PackingSolver",
		"cut_type": "Exact",
		"summary": {
			"sheets_consumed": 1,
			"total_placed_pieces": piece_count,
			"total_required_pieces": piece_count,
			"total_source_area_m2": 8.32,
			"total_useful_piece_area_m2": 6.68,
			"total_reusable_remnant_area_m2": 0.5,
			"total_scrap_area_m2": 0.9,
			"total_kerf_loss_area_m2": 0.14,
			"total_trim_loss_area_m2": 0.1,
		},
		"groups": [
			{
				"material_key": "CLEAR-8MM",
				"input": {"material": {"material_key": "CLEAR-8MM", "thickness_mm": 8.0}},
				"result": {
					"used_sheets": [
						{
							"sheet_instance_id": "SHEET-001#1",
							"source_sheet_id": "SHEET-001",
							"item_code": "GLS-CLEAR-8MM-3200X2600",
							"batch_no": "B-001",
							"warehouse": "Raw Glass - EG",
							"original_width_mm": 3200.0,
							"original_height_mm": 2600.0,
							"usable_x_mm": 10.0,
							"usable_y_mm": 10.0,
							"usable_width_mm": 3180.0,
							"usable_height_mm": 2580.0,
							"original_area_m2": 8.32,
							"used_piece_area_m2": 6.68,
							"reusable_remnant_area_m2": 0.5,
							"first_cut_orientation": "vertical",
							"guillotine_stages_used": 2,
							"material_cost": 99999.99,  # MUST NEVER appear on printouts!
						}
					],
					"placements": placements,
					"remaining_rectangles": [
						{
							"rect_id": "REM-0001",
							"sheet_instance_id": "SHEET-001#1",
							"x_mm": 3010.0,
							"y_mm": 10.0,
							"width_mm": 180.0,
							"height_mm": 2580.0,
							"area_m2": 0.4644,
							"reusable": True,
						}
					],
					"cutting_instructions": cuts,
				},
			}
		],
	}


def test_interactive_svg_escapes_xss_and_uses_callouts_for_dense_sheets():
	payload = _dense_plan_payload(24)
	us = payload["groups"][0]["result"]["used_sheets"][0]
	pls = payload["groups"][0]["result"]["placements"]
	rems = payload["groups"][0]["result"]["remaining_rectangles"]
	cuts = payload["groups"][0]["result"]["cutting_instructions"]

	svg, callouts = render_interactive_sheet_svg(
		sheet=us, placements=pls, remaining_rectangles=rems, cuts=cuts, include_customer=True
	)
	assert "<script>" not in svg
	assert "&lt;script&gt;" in svg
	assert "onclick=" not in svg.lower()
	assert len(callouts) == 24
	assert "#24" in svg
	ET.fromstring(svg)

	html_view, rows = render_plan_sheets_html(payload, title="Test <Plan>", revision_number=2, include_customer=True)
	assert "<script>" not in html_view
	assert len(rows) == 24


def test_cut_map_pack_continuation_pages_watermark_and_zero_costs():
	payload = _dense_plan_payload(24)
	html_prod = render_cut_map_pack_html(
		job_name="GF-CUT-2026-00001",
		revision_number=2,
		plan_name="GF-CPLAN-2026-00002",
		plan_payload=payload,
		draft_watermark=False,
		rows_per_continuation_page=10,
	)
	assert "DRAFT &mdash; DO NOT CUT" not in html_prod
	assert "Continued" in html_prod
	assert "99999.99" not in html_prod
	assert "<script>" not in html_prod

	html_draft = render_cut_map_pack_html(
		job_name="GF-CUT-2026-00001",
		revision_number=2,
		plan_name="GF-CPLAN-2026-00002",
		plan_payload=payload,
		draft_watermark=True,
		rows_per_continuation_page=10,
	)
	assert "DRAFT &mdash; DO NOT CUT" in html_draft


def test_piece_labels_one_per_piece_no_costs_and_barcode_present():
	payload = _dense_plan_payload(6)
	html_labels = render_piece_labels_html(
		job_name="GF-CUT-2026-00001",
		revision_number=2,
		plan_name="GF-CPLAN-2026-00002",
		plan_payload=payload,
		draft_watermark=False,
		include_qr_if_available=False,
	)
	assert html_labels.count('class="gf-label-page"') == 6
	assert "1 / 6" in html_labels
	assert "6 / 6" in html_labels
	assert "99999.99" not in html_labels
	assert "<script>" not in html_labels
	assert html_labels.count('class="gf-barcode-svg"') == 6


def test_legacy_layout_visualizer_manual_piece_qty_logic_preserved():
	lv_path = Path(__file__).resolve().parents[2] / "report" / "layout_visualizer" / "layout_visualizer.py"
	src = lv_path.read_text()
	assert "def _piece_quantities" in src
	assert "raw_cut is not None" in src
	assert "def _render_manual_plan" in src
	assert "def _render_opt2_plan" in src


def test_render_local_qr_svg_supports_pyqrcode_stream_api(monkeypatch):
	calls: list[dict] = []

	class _PyQRCodeOnly:
		def __init__(self, text: str, error: str):
			self.text = text
			self.error = error

		def svg(self, buf, *, scale=1, quiet_zone=4, xmldecl=True, omithw=False):
			calls.append({"scale": scale, "quiet_zone": quiet_zone, "xmldecl": xmldecl, "omithw": omithw})
			assert not xmldecl
			assert omithw is True
			buf.write(
				b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 58 58" class="pyqrcode">'
				b'<path transform="scale(2)" stroke="#000" d="M2 2.5h7"/></svg>'
			)

	fake_mod = types.ModuleType("pyqrcode")
	fake_mod.create = lambda text, error="M": _PyQRCodeOnly(text, error)
	monkeypatch.setitem(sys.modules, "pyqrcode", fake_mod)

	svg = render_local_qr_svg("GF-CUT-2026-00006:S1:P1#1", scale=2)
	assert svg is not None
	assert svg.startswith("<svg")
	assert "<?xml" not in svg
	assert 'viewBox="0 0 58 58"' in svg
	ET.fromstring(svg)
	assert calls == [{"scale": 2, "quiet_zone": 2, "xmldecl": False, "omithw": True}]

	payload = _dense_plan_payload(2)
	html_labels = render_piece_labels_html(
		job_name="GF-CUT-2026-00006",
		revision_number=3,
		plan_name="GF-CPLAN-2026-00003",
		plan_payload=payload,
		draft_watermark=False,
		include_qr_if_available=True,
	)
	assert html_labels.count('class="gf-label-page"') == 2
	assert html_labels.count('class="gf-barcode-svg"') == 2
	assert html_labels.count('class="gf-label-qr"') == 2
	assert "100mm 60mm" in html_labels
	assert "99999.99" not in html_labels
	assert "<script>" not in html_labels


def test_render_local_qr_svg_fallbacks_and_missing_backend(monkeypatch):
	# 1. Legacy .svg() signature without omithw
	class _LegacySvgQR:
		def svg(self, buf, *, scale=1, quiet_zone=4, xmldecl=True):
			buf.write(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 40"></svg>')

	mod_legacy = types.ModuleType("pyqrcode")
	mod_legacy.create = lambda text, error="M": _LegacySvgQR()
	monkeypatch.setitem(sys.modules, "pyqrcode", mod_legacy)
	svg_legacy = render_local_qr_svg("GF-CUT-2026-00006:S1:P1#1")
	assert svg_legacy is not None and svg_legacy.startswith("<svg")
	ET.fromstring(svg_legacy)

	# 2. segno-like object exposing only .svg_inline()
	class _SegnoLikeQR:
		def svg_inline(self, *, scale=1, quiet_zone=2):
			return '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"></svg>'

	mod_inline = types.ModuleType("pyqrcode")
	mod_inline.create = lambda text, error="M": _SegnoLikeQR()
	monkeypatch.setitem(sys.modules, "pyqrcode", mod_inline)
	svg_inline = render_local_qr_svg("GF-CUT-2026-00006:S1:P1#1")
	assert svg_inline is not None and svg_inline.startswith("<svg")
	ET.fromstring(svg_inline)

	# 3. Missing backend returns None gracefully
	monkeypatch.setitem(sys.modules, "pyqrcode", None)
	assert render_local_qr_svg("GF-CUT-2026-00006:S1:P1#1") is None

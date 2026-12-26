"""Auto pricing for Quotation Glass Piece rows."""

from __future__ import annotations

import frappe
from frappe.utils import flt

from glass_factory.glass_factory.item_resolver import get_item_glass_meta

AREA_UOMS = frozenset({"sq m", "sqm", "square meter", "m2", "m²"})


def _piece_as_dict(piece) -> frappe._dict:
	if isinstance(piece, dict):
		return frappe._dict(piece)
	return frappe._dict(piece.as_dict())


def chargeable_area_m2(length_mm: float, width_mm: float) -> float:
	area_m2 = flt((flt(length_mm) * flt(width_mm)) / 1_000_000, 6)
	min_area = flt(_settings_value("min_chargeable_area_m2")) or 0
	return max(area_m2, min_area)


def get_buying_price_list(company: str | None = None, currency: str | None = None) -> str | None:
	if currency:
		from glass_factory.glass_factory.price_lists import resolve_buying_price_list

		return resolve_buying_price_list(currency, company=company, throw_if_missing=False)

	# Legacy currency-less caller path
	if company:
		price_list = frappe.get_cached_value("Company", company, "buying_price_list")
		if price_list:
			return price_list

	if frappe.db.exists("DocType", "Glass Factory Settings"):
		settings_pl = frappe.db.get_single_value("Glass Factory Settings", "default_buying_price_list")
		if settings_pl:
			return settings_pl

	compatible = frappe.get_all(
		"Price List",
		filters={"buying": 1, "enabled": 1},
		pluck="name",
		order_by="name asc",
	)
	return compatible[0] if len(compatible) == 1 else None


def get_glass_rate_per_m2(item_code: str | None, price_list: str | None = None, company: str | None = None) -> float:
	if not item_code:
		return 0

	buying_price_list = get_buying_price_list(company) or price_list
	unit_rate = get_item_buying_rate(item_code, buying_price_list, company)
	if unit_rate <= 0:
		return 0

	item = frappe.get_cached_doc("Item", item_code)
	stock_uom = (item.stock_uom or "").strip().lower()
	if stock_uom in AREA_UOMS:
		return unit_rate

	meta = get_item_glass_meta(item_code)
	sheet_area = flt(meta.get("gf_length_mm")) * flt(meta.get("gf_width_mm")) / 1_000_000
	if sheet_area > 0:
		return flt(unit_rate / sheet_area, 6)
	return unit_rate


def get_raw_glass_selling_rate_per_m2(
	item_code: str,
	price_list: str | None = None,
	*,
	currency: str | None = None,
	pricing_date=None,
	customer: str | None = None,
) -> float:
	"""Look up a raw glass sheet's selling rate per Square Meter from Item Price.

	Strict lookup only: selling=1, uom=Square Meter (the app's configured area UOM).
	There is intentionally no fallback to a per-sheet selling Item Price — raw glass
	selling must always be priced per m² using a dedicated Item Price record, since the
	buying side is priced per full sheet.
	"""
	if not item_code:
		return 0

	from glass_factory.glass_factory.settings_validation import get_area_uom

	if pricing_date is not None or customer is not None:
		from glass_factory.glass_factory.price_lists import lookup_strict_item_price

		if not price_list or not currency:
			return 0
		return lookup_strict_item_price(
			item_code,
			price_list=price_list,
			currency=currency,
			purpose="selling",
			uom=get_area_uom(),
			pricing_date=pricing_date,
			customer=customer,
		)

	filters = {"item_code": item_code, "selling": 1, "uom": get_area_uom()}
	if price_list:
		filters["price_list"] = price_list
	if currency:
		filters["currency"] = currency

	rate = frappe.db.get_value(
		"Item Price",
		filters,
		"price_list_rate",
		order_by="valid_from desc, creation desc",
	)
	return flt(rate) if rate else 0


def get_item_selling_rate(item_code: str, price_list: str | None = None, company: str | None = None) -> float:
	if price_list:
		filters = {"item_code": item_code, "price_list": price_list, "selling": 1}

		rate = frappe.db.get_value(
			"Item Price",
			filters,
			"price_list_rate",
			order_by="valid_from desc, creation desc",
		)
		if rate:
			return flt(rate)

	return flt(frappe.db.get_value("Item", item_code, "standard_rate"))


def get_item_buying_rate(
	item_code: str,
	price_list: str | None = None,
	company: str | None = None,
	*,
	currency: str | None = None,
	pricing_date=None,
	supplier: str | None = None,
) -> float:
	if not price_list and (company or currency):
		price_list = get_buying_price_list(company, currency)

	if price_list:
		if pricing_date is not None or supplier is not None:
			from glass_factory.glass_factory.price_lists import lookup_strict_item_price

			pl_currency = currency or frappe.db.get_value("Price List", price_list, "currency") or ""
			stock_uom = (frappe.db.get_value("Item", item_code, "stock_uom") or "Nos").strip()
			return lookup_strict_item_price(
				item_code,
				price_list=price_list,
				currency=pl_currency,
				purpose="buying",
				uom=stock_uom,
				pricing_date=pricing_date,
				supplier=supplier,
			)

		filters = {"item_code": item_code, "price_list": price_list, "buying": 1}
		if currency:
			filters["currency"] = currency
		rate = frappe.db.get_value(
			"Item Price",
			filters,
			"price_list_rate",
			order_by="valid_from desc, creation desc",
		)
		return flt(rate) if rate else 0

	return 0


def _settings_value(fieldname: str):
	if frappe.db.exists("DocType", "Glass Factory Settings"):
		return frappe.db.get_single_value("Glass Factory Settings", fieldname)
	return None

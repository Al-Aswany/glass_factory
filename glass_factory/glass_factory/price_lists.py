"""Centralized deterministic price-list resolution and strict Item Price lookup.

Supports multi-currency raw glass pricing (buying per sheet in stock UOM, selling per m²
in the configured area UOM) without silent cross-currency or cross-list fallbacks.
"""

from __future__ import annotations

from datetime import date

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, getdate, today

from glass_factory.glass_factory.settings_validation import SETTINGS_DOCTYPE, get_area_uom


def _get_settings(settings=None):
	if settings is not None:
		return settings
	if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		return None
	return frappe.get_single(SETTINGS_DOCTYPE)


def _get_currency_mappings(settings) -> list:
	"""Return Currency Price List rows, tolerating only an unmigrated schema on DB Documents."""
	if settings is None:
		return []
	if isinstance(settings, Document):
		meta = getattr(settings, "meta", None)
		if meta and not meta.has_field("currency_price_lists"):
			return []
	rows = settings.get("currency_price_lists") if hasattr(settings, "get") else getattr(settings, "currency_price_lists", None)
	return list(rows or [])


def _price_list_record(price_list: str) -> dict | None:
	if not price_list:
		return None
	rows = frappe.get_all(
		"Price List",
		filters={"name": price_list},
		fields=["name", "currency", "buying", "selling", "enabled"],
		limit=1,
	)
	return rows[0] if rows else None


def _validate_price_list_for_purpose(
	price_list: str,
	*,
	currency: str,
	purpose: str,
	source_label: str,
) -> str:
	"""Validate that a selected/configured Price List exists, is enabled, and matches purpose & currency."""
	rec = _price_list_record(price_list)
	if not rec:
		frappe.throw(
			_("{0} Price List {1} does not exist.").format(source_label, frappe.bold(price_list))
		)
	if not cint(rec.get("enabled")):
		frappe.throw(
			_("{0} Price List {1} is disabled.").format(source_label, frappe.bold(price_list))
		)
	if purpose == "buying" and not cint(rec.get("buying")):
		frappe.throw(
			_("{0} Price List {1} is not enabled for buying.").format(
				source_label, frappe.bold(price_list)
			)
		)
	if purpose == "selling" and not cint(rec.get("selling")):
		frappe.throw(
			_("{0} Price List {1} is not enabled for selling.").format(
				source_label, frappe.bold(price_list)
			)
		)
	pl_currency = (rec.get("currency") or "").strip()
	if currency and pl_currency != currency:
		frappe.throw(
			_("{0} Price List {1} uses currency {2}, which does not match requested currency {3}.").format(
				source_label,
				frappe.bold(price_list),
				frappe.bold(pl_currency or "blank"),
				frappe.bold(currency),
			)
		)
	return rec["name"]


def _resolve_price_list(
	*,
	purpose: str,
	currency: str | None,
	explicit_price_list: str | None = None,
	company: str | None = None,
	settings=None,
	throw_if_missing: bool = True,
) -> str | None:
	"""Resolve a deterministic buying or selling Price List for `currency`.

	Priority:
	1. Explicit compatible price list supplied by the caller (invalid explicit lists raise).
	2. Enabled currency-specific mapping in Glass Factory Settings.currency_price_lists
	   (duplicate or invalid mappings raise — never silently bypassed).
	3. Compatible legacy default price list (Company.buying_price_list for buying if set and
	   currency-matched, then Glass Factory Settings default_buying_price_list /
	   default_selling_price_list when its currency matches).
	4. Unique enabled compatible Price List for that currency and purpose (only if exactly 1).
	5. Clear configuration error when 0 or >1 compatible Price Lists exist.
	"""
	if purpose not in ("buying", "selling"):
		frappe.throw(f"Invalid price list purpose: {purpose}")

	req_currency = (currency or "").strip()
	if not req_currency:
		if company:
			req_currency = frappe.get_cached_value("Company", company, "default_currency") or ""
		if not req_currency:
			if throw_if_missing:
				frappe.throw(_("Currency is required to resolve a {0} Price List.").format(purpose))
			return None

	# 1. Explicit price list
	if explicit_price_list:
		return _validate_price_list_for_purpose(
			explicit_price_list,
			currency=req_currency,
			purpose=purpose,
			source_label=f"Selected {purpose}",
		)

	cfg = _get_settings(settings)

	# 2. Enabled currency-specific mapping in Glass Factory Settings
	pl_field = "buying_price_list" if purpose == "buying" else "selling_price_list"
	matching_rows = [
		row
		for row in _get_currency_mappings(cfg)
		if cint(row.get("enabled") if hasattr(row, "get") else getattr(row, "enabled", 0))
		and ((row.get("currency") if hasattr(row, "get") else getattr(row, "currency", "")) or "").strip()
		== req_currency
	]
	if len(matching_rows) > 1:
		frappe.throw(
			_(
				"Duplicate enabled Currency Price List mappings exist for currency {0} in Glass Factory Settings. "
				"Keep only one enabled row per currency."
			).format(frappe.bold(req_currency))
		)
	if len(matching_rows) == 1:
		row = matching_rows[0]
		mapped_pl = row.get(pl_field) if hasattr(row, "get") else getattr(row, pl_field, None)
		if not mapped_pl:
			frappe.throw(
				_(
					"Currency Price List mapping for {0} in Glass Factory Settings is missing a {1} Price List."
				).format(frappe.bold(req_currency), purpose)
			)
		return _validate_price_list_for_purpose(
			mapped_pl,
			currency=req_currency,
			purpose=purpose,
			source_label=f"Configured {req_currency} {purpose}",
		)

	# 3. Compatible legacy default price list(s) matching requested currency
	legacy_candidates: list[tuple[str, str]] = []
	if purpose == "buying" and company:
		co_pl = frappe.get_cached_value("Company", company, "buying_price_list")
		if co_pl:
			legacy_candidates.append((co_pl, f"Company {company} buying"))

	default_field = "default_buying_price_list" if purpose == "buying" else "default_selling_price_list"
	if cfg is not None:
		settings_pl = cfg.get(default_field) if hasattr(cfg, "get") else getattr(cfg, default_field, None)
		if settings_pl:
			legacy_candidates.append((settings_pl, f"Settings default {purpose}"))

	for candidate_pl, label in legacy_candidates:
		rec = _price_list_record(candidate_pl)
		if not rec:
			frappe.throw(_("{0} Price List {1} does not exist.").format(label, frappe.bold(candidate_pl)))
		# Only apply legacy default when its currency matches the requested currency.
		if (rec.get("currency") or "").strip() == req_currency:
			return _validate_price_list_for_purpose(
				candidate_pl,
				currency=req_currency,
				purpose=purpose,
				source_label=label,
			)

	# 4. Unique enabled compatible Price List fallback (only when unambiguous)
	compatible = frappe.get_all(
		"Price List",
		filters={"currency": req_currency, purpose: 1, "enabled": 1},
		pluck="name",
		order_by="name asc",
	)
	if len(compatible) == 1:
		return compatible[0]

	# 5. Clear configuration error when missing or ambiguous
	if not throw_if_missing:
		return None

	if len(compatible) > 1:
		frappe.throw(
			_(
				"Multiple enabled {0} Price Lists exist for currency {1} ({2}) and no authoritative mapping is configured. "
				"Configure Currency Price Lists in Glass Factory Settings."
			).format(purpose, frappe.bold(req_currency), ", ".join(compatible))
		)

	frappe.throw(
		_(
			"No enabled {0} Price List is configured for currency {1}. "
			"Add a {1} mapping under Currency Price Lists in Glass Factory Settings."
		).format(purpose, frappe.bold(req_currency))
	)
	return None


def resolve_buying_price_list(
	currency: str | None,
	explicit_price_list: str | None = None,
	*,
	company: str | None = None,
	settings=None,
	throw_if_missing: bool = True,
) -> str | None:
	"""Deterministically resolve the buying Price List for `currency`."""
	return _resolve_price_list(
		purpose="buying",
		currency=currency,
		explicit_price_list=explicit_price_list,
		company=company,
		settings=settings,
		throw_if_missing=throw_if_missing,
	)


def resolve_selling_price_list(
	currency: str | None,
	explicit_price_list: str | None = None,
	*,
	company: str | None = None,
	settings=None,
	throw_if_missing: bool = True,
) -> str | None:
	"""Deterministically resolve the selling Price List for `currency`."""
	return _resolve_price_list(
		purpose="selling",
		currency=currency,
		explicit_price_list=explicit_price_list,
		company=company,
		settings=settings,
		throw_if_missing=throw_if_missing,
	)


def lookup_strict_item_price(
	item_code: str,
	*,
	price_list: str,
	currency: str,
	purpose: str,
	uom: str,
	pricing_date=None,
	customer: str | None = None,
	supplier: str | None = None,
	qty: float = 1.0,
) -> float:
	"""Strictly look up an Item Price scoped to the exact price list, currency, purpose, UOM, and date.

	- Never falls back to another price list or currency.
	- Respects valid_from / valid_upto against `pricing_date` (defaults to today).
	- Respects customer/supplier scoping (prefers exact party match over generic; never matches another party).
	- Respects min_qty conditions when present on Item Price (prefers highest min_qty <= qty).
	- Enforces exact UOM match (for buying raw sheets: stock UOM such as Nos, also accepting blank UOM
	  only when ERPNext stored an empty UOM representing stock UOM; for selling raw sheets: strict area UOM).
	- Rejects genuinely conflicting equally-applicable Item Prices with different rates instead of
	  silently picking an arbitrary record.
	"""
	if not item_code or not price_list or not currency or not uom:
		return 0.0

	check_date = getdate(pricing_date or today())
	target_qty = flt(qty) if flt(qty) > 0 else 1.0
	base_filters = {
		"item_code": item_code,
		"price_list": price_list,
		"currency": currency,
		purpose: 1,
	}

	fields = [
		"name",
		"uom",
		"price_list_rate",
		"valid_from",
		"valid_upto",
		"customer",
		"supplier",
		"creation",
	]
	if frappe.get_meta("Item Price").has_field("min_qty"):
		fields.append("min_qty")

	rows = frappe.get_all(
		"Item Price",
		filters=base_filters,
		fields=fields,
		order_by="valid_from desc, creation desc",
	)

	party_field = "customer" if purpose == "selling" else "supplier"
	target_party = (customer if purpose == "selling" else supplier) or ""
	allow_blank_uom = purpose == "buying"

	candidates: list[tuple[tuple[int, float, date], dict]] = []
	for row in rows:
		row_uom = (row.get("uom") or "").strip()
		if row_uom:
			if row_uom != uom:
				continue
		elif not allow_blank_uom:
			continue

		valid_from = row.get("valid_from")
		valid_upto = row.get("valid_upto")
		vf_date = getdate(valid_from) if valid_from else date.min
		if valid_from and vf_date > check_date:
			continue
		if valid_upto and getdate(valid_upto) < check_date:
			continue

		row_min_qty = flt(row.get("min_qty") or 0)
		if row_min_qty > 0 and target_qty < row_min_qty:
			continue

		row_party = (row.get(party_field) or "").strip()
		if row_party:
			if not target_party or row_party != target_party:
				# Never match an Item Price belonging to a different customer/supplier
				continue
			party_rank = 1
		else:
			party_rank = 0

		candidates.append(((party_rank, row_min_qty, vf_date), row))

	if not candidates:
		return 0.0

	best_rank = max(rank for rank, _row in candidates)
	top_rows = [row for rank, row in candidates if rank == best_rank]
	distinct_rates = {flt(r.get("price_list_rate"), 6) for r in top_rows}
	if len(distinct_rates) > 1:
		names = ", ".join(sorted(r.get("name") or "" for r in top_rows))
		# Never include raw buying rates in error text so unauthorized sales users cannot see costs.
		frappe.throw(
			_(
				"Conflicting active {0} Item Prices exist for {1} in {2} ({3}) with identical validity and specificity ({4}). "
				"Expire or disable duplicate Item Prices so pricing remains deterministic."
			).format(
				purpose,
				frappe.bold(item_code),
				frappe.bold(price_list),
				frappe.bold(currency),
				names,
			)
		)

	return flt(top_rows[0].get("price_list_rate"))


def lookup_raw_sheet_buying_rate(
	item_code: str,
	*,
	currency: str,
	explicit_price_list: str | None = None,
	company: str | None = None,
	pricing_date=None,
	supplier: str | None = None,
	qty: float = 1.0,
	settings=None,
	throw_if_missing: bool = False,
) -> tuple[float, str | None]:
	"""Resolve buying Price List and look up raw sheet per-sheet buying rate strictly."""
	if not item_code:
		return 0.0, None

	buying_pl = resolve_buying_price_list(
		currency,
		explicit_price_list=explicit_price_list,
		company=company,
		settings=settings,
		throw_if_missing=throw_if_missing,
	)
	if not buying_pl:
		return 0.0, None

	stock_uom = (frappe.db.get_value("Item", item_code, "stock_uom") or "Nos").strip()
	rate = lookup_strict_item_price(
		item_code,
		price_list=buying_pl,
		currency=currency,
		purpose="buying",
		uom=stock_uom,
		pricing_date=pricing_date,
		supplier=supplier,
		qty=qty,
	)
	if rate > 0:
		return rate, buying_pl

	if throw_if_missing:
		# Actionable error without leaking any internal cost figures or rates from other currencies
		frappe.throw(
			_(
				"No valid buying price was found for raw glass item {0} in the configured {1} "
				"buying price list ({2}) with UOM {3}."
			).format(
				frappe.bold(item_code),
				frappe.bold(currency),
				frappe.bold(buying_pl),
				frappe.bold(stock_uom),
			)
		)
	return 0.0, buying_pl


def lookup_raw_sheet_selling_rate_per_m2(
	item_code: str,
	*,
	currency: str,
	explicit_price_list: str | None = None,
	company: str | None = None,
	pricing_date=None,
	customer: str | None = None,
	qty: float = 1.0,
	settings=None,
	throw_if_missing: bool = False,
) -> tuple[float, str | None]:
	"""Resolve selling Price List and look up raw sheet per-m² selling rate strictly."""
	if not item_code:
		return 0.0, None

	selling_pl = resolve_selling_price_list(
		currency,
		explicit_price_list=explicit_price_list,
		company=company,
		settings=settings,
		throw_if_missing=throw_if_missing,
	)
	if not selling_pl:
		return 0.0, None

	area_uom = get_area_uom()
	rate = lookup_strict_item_price(
		item_code,
		price_list=selling_pl,
		currency=currency,
		purpose="selling",
		uom=area_uom,
		pricing_date=pricing_date,
		customer=customer,
		qty=qty,
	)
	if rate > 0:
		return rate, selling_pl

	if throw_if_missing:
		frappe.throw(
			_(
				"Missing selling Item Price: No valid selling price was found for raw glass item {0} "
				"in the configured {1} selling price list ({2}) with UOM {3}. "
				"Please add a selling price per m²."
			).format(
				frappe.bold(item_code),
				frappe.bold(currency),
				frappe.bold(selling_pl),
				frappe.bold(area_uom),
			)
		)
	return 0.0, selling_pl

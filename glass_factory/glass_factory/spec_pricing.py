"""Pricing engine for Glass Product Specification."""

from __future__ import annotations

import math

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from glass_factory.glass_factory.operation_rates import OPERATION_PRICING_BASIS
from glass_factory.glass_factory.piece_pricing import (
    chargeable_area_m2,
    get_buying_price_list,
    get_item_buying_rate,
    get_raw_glass_selling_rate_per_m2,
)
from glass_factory.glass_factory.price_lists import (
    lookup_raw_sheet_buying_rate,
    lookup_raw_sheet_selling_rate_per_m2,
    resolve_buying_price_list,
    resolve_selling_price_list,
)

AREA_OPERATIONS = frozenset({"Temper", "Sandblast", "Laminate"})
EDGE_OPERATIONS = frozenset({"Polish", "Bevel"})
UNIT_OPERATIONS = {
    "Hole": "hole_count",
    "Special Hole": "special_hole_count",
    "Slot": "slot_count",
    "Special Slot": "special_slot_count",
}

BOOLEAN_OPERATION_FIELDS = {
    "Polish": "polish",
    "Bevel": "bevel",
    "Temper": "temper",
    "Sandblast": "sandblast",
    "Laminate": "laminate",
}


OPERATION_ORDER = [
    "Polish",
    "Bevel",
    "Hole",
    "Special Hole",
    "Slot",
    "Special Slot",
    "Temper",
    "Sandblast",
    "Laminate",
]

OPERATION_QUANTITY_FIELD = {
    "Polish": "edge_meter",
    "Bevel": "edge_meter",
    "Temper": "chargeable_area_m2",
    "Sandblast": "chargeable_area_m2",
    "Laminate": "chargeable_area_m2",
    "Hole": "hole_count",
    "Special Hole": "special_hole_count",
    "Slot": "slot_count",
    "Special Slot": "special_slot_count",
}


def get_spec_currency(spec) -> str:
    if spec.get("currency"):
        return spec.currency
    if spec.get("company"):
        return frappe.get_cached_value("Company", spec.company, "default_currency") or "USD"
    return "USD"


def _load_settings(settings=None):
    if settings is not None:
        return settings
    if frappe.db.exists("DocType", "Glass Factory Settings"):
        return frappe.get_single("Glass Factory Settings")
    return None


def get_operation_rate(operation: str, currency: str, pricing_basis: str, *, settings=None) -> float:
    """Return configured selling rate for an operation from the Operation Rates table."""
    cfg = _load_settings(settings)
    if cfg is not None:
        for row in cfg.get("operation_rates") or []:
            if (
                row.operation == operation
                and row.currency == currency
                and row.pricing_basis == pricing_basis
                and cint(row.enabled)
            ):
                return flt(row.rate)
    return 0


def get_operation_cost_info(
    operation: str,
    currency: str,
    pricing_basis: str,
    *,
    settings=None,
) -> tuple[float, bool, bool]:
    """Return (cost_rate, cost_rate_set, found) for an enabled operation row in `currency`."""
    cfg = _load_settings(settings)
    if cfg is not None:
        for row in cfg.get("operation_rates") or []:
            if (
                row.operation == operation
                and row.currency == currency
                and row.pricing_basis == pricing_basis
                and cint(row.enabled)
            ):
                cost_rate = flt(row.get("cost_rate") or 0)
                cost_set = bool(cint(row.get("cost_rate_set")) or cost_rate > 0)
                return cost_rate, cost_set, True
    return 0.0, False, False


def get_operation_cost_rate(
    operation: str,
    currency: str,
    pricing_basis: str,
    *,
    settings=None,
) -> float:
    """Return configured cost rate for an operation from the flexible child table."""
    cost_rate, _cost_set, _found = get_operation_cost_info(
        operation, currency, pricing_basis, settings=settings
    )
    return cost_rate


def _spec_pricing_date(spec):
    return (
        spec.get("pricing_date")
        or spec.get("transaction_date")
        or spec.get("posting_date")
        or None
    )


def _is_operation_selected(spec, operation: str) -> bool:
    """Return True if the operation is currently selected on the spec."""
    boolean_field = BOOLEAN_OPERATION_FIELDS.get(operation)
    if boolean_field:
        return bool(cint(spec.get(boolean_field)))
    unit_field = UNIT_OPERATIONS.get(operation)
    if unit_field:
        return cint(spec.get(unit_field)) > 0
    return False


def fetch_raw_sheet_rate(
    spec,
    *,
    fetch_from_item_price: bool = False,
    force_refresh: bool = False,
    throw_if_missing: bool = False,
    settings=None,
) -> float:
    if not force_refresh and flt(spec.get("raw_sheet_rate_per_piece")) > 0:
        return flt(spec.get("raw_sheet_rate_per_piece"))

    if not (fetch_from_item_price or force_refresh) or not spec.get("raw_sheet_item"):
        return 0

    currency = get_spec_currency(spec)
    rate, _buying_pl = lookup_raw_sheet_buying_rate(
        spec.raw_sheet_item,
        currency=currency,
        company=spec.get("company"),
        pricing_date=_spec_pricing_date(spec),
        supplier=spec.get("supplier"),
        qty=flt(spec.get("qty")) or 1.0,
        settings=settings,
        throw_if_missing=throw_if_missing,
    )
    return flt(rate)


def _resolve_selling_price_list(spec, *, settings=None, throw_if_missing: bool = False) -> str | None:
    """Resolve selling Price List deterministically for the spec's currency."""
    currency = get_spec_currency(spec)
    return resolve_selling_price_list(
        currency,
        explicit_price_list=spec.get("price_list") or None,
        company=spec.get("company"),
        settings=settings,
        throw_if_missing=throw_if_missing,
    )


def fetch_raw_selling_rate_per_m2(spec, *, throw_if_missing: bool = False, settings=None) -> float:
    """Fetch the raw sheet selling rate per m² directly from a selling Item Price.

    The lookup is strict:
    - selling = 1
    - item_code = raw sheet item
    - price_list = deterministically resolved selling price list for spec currency
    - uom = Square Meter (the app's configured area UOM)
    - currency = spec currency
    - valid_from / valid_upto respected against pricing date

    There is intentionally NO fallback to a per-sheet selling price or another price list.
    """
    if not spec.get("raw_sheet_item"):
        return 0

    currency = get_spec_currency(spec)
    area_qty = flt(spec.get("total_area_m2")) or flt(spec.get("area_m2")) or flt(spec.get("qty")) or 1.0
    rate, _selling_pl = lookup_raw_sheet_selling_rate_per_m2(
        spec.raw_sheet_item,
        currency=currency,
        explicit_price_list=spec.get("price_list") or None,
        company=spec.get("company"),
        pricing_date=_spec_pricing_date(spec),
        customer=spec.get("customer"),
        qty=area_qty,
        settings=settings,
        throw_if_missing=throw_if_missing,
    )
    return flt(rate)


def build_operation_pricing_rows(spec, *, reset_overrides: bool = False, settings=None) -> None:
    """Build or refresh operation pricing rows on the spec's operation_pricing child table.

    - Includes only currently selected operations.
    - Pulls default rates from Glass Factory Settings (loaded once per call).
    - Preserves manually overridden rates unless reset_overrides=True or currency changed.
    """
    currency = get_spec_currency(spec)
    cfg = _load_settings(settings)

    existing_rows: dict[str, object] = {}
    for row in spec.get("operation_pricing") or []:
        op = row.get("operation") if hasattr(row, "get") else row.operation
        existing_rows[op] = row

    new_rows = []
    for operation in OPERATION_ORDER:
        if not _is_operation_selected(spec, operation):
            continue

        pricing_basis = OPERATION_PRICING_BASIS[operation]
        qty_field = OPERATION_QUANTITY_FIELD[operation]

        if pricing_basis == "Per Unit":
            quantity = cint(spec.get(qty_field))
        else:
            quantity = flt(spec.get(qty_field))

        default_rate = get_operation_rate(operation, currency, pricing_basis, settings=cfg)

        existing = existing_rows.get(operation)
        ex_is_overridden = 0
        ex_remarks = ""
        ex_currency = ""
        if existing:
            ex_is_overridden = cint(
                existing.get("is_overridden") if hasattr(existing, "get") else existing.is_overridden
            )
            ex_remarks = (
                existing.get("remarks") if hasattr(existing, "get") else existing.remarks
            ) or ""
            ex_currency = (
                (existing.get("currency") if hasattr(existing, "get") else existing.currency) or ""
            ).strip()

        # Never carry a manual override from another currency into the new currency.
        same_currency_override = (not ex_currency) or (ex_currency == currency)
        if existing and ex_is_overridden and same_currency_override and not reset_overrides:
            rate = flt(
                existing.get("rate") if hasattr(existing, "get") else existing.rate
            )
            is_overridden = 1
            source = "Manual"
        else:
            rate = default_rate
            is_overridden = 0
            source = "Settings"

        amount = flt(quantity * rate, 2)

        new_rows.append(
            {
                "operation": operation,
                "operation_label": operation,
                "pricing_basis": pricing_basis,
                "quantity": quantity,
                "default_rate": default_rate,
                "rate": rate,
                "amount": amount,
                "currency": currency,
                "is_overridden": is_overridden,
                "source": source,
                "remarks": ex_remarks,
            }
        )

    if isinstance(spec, Document):
        spec.set("operation_pricing", new_rows)
    else:
        spec["operation_pricing"] = [frappe._dict(r) for r in new_rows]


def calculate_spec_pricing(spec) -> None:
    calculate_processing_quantities(spec)
    calculate_raw_cost(spec)
    calculate_raw_selling_price(spec)
    calculate_processing_amounts(spec)
    calculate_final_pricing(spec)
    calculate_margin_fields(spec)


def calculate_processing_quantities(spec) -> None:
    length = flt(spec.length_mm)
    width = flt(spec.width_mm)
    area_m2 = flt(spec.area_m2)

    spec.edge_meter = flt((2 * (length + width)) / 1000, 6) if length > 0 and width > 0 else 0
    spec.chargeable_area_m2 = chargeable_area_m2(length, width) if length > 0 and width > 0 else 0
    spec.total_chargeable_area_m2 = spec.chargeable_area_m2

    if area_m2 <= 0 and length > 0 and width > 0:
        spec.chargeable_area_m2 = chargeable_area_m2(length, width)


def validate_waste_percent(raw_value, label: str = "Waste %") -> float:
    """Validate and return a waste percentage strictly in [0, 100)."""
    if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        return 0.0
    if isinstance(raw_value, bool):
        frappe.throw(f"{label} must be a finite percentage >= 0 and < 100.")
    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        frappe.throw(f"{label} ({raw_value!r}) must be a valid percentage >= 0 and < 100.")
    if not math.isfinite(value) or value < 0 or value >= 100:
        frappe.throw(f"{label} must be at least 0% and strictly less than 100%.")
    return flt(value, 6)


def calculate_adjusted_material_cost(raw_cost: float, waste_percent: float) -> float:
    """Return raw_cost / (1 - waste_percent / 100) for estimated costing only."""
    cost = flt(raw_cost)
    if cost <= 0:
        return 0.0
    waste = validate_waste_percent(waste_percent)
    if waste == 0:
        return flt(cost, 6)
    return flt(cost / (1.0 - waste / 100.0), 6)


def calculate_raw_cost(spec) -> None:
    raw_rate = flt(spec.get("raw_sheet_rate_per_piece"))
    raw_area = flt(spec.get("raw_sheet_area_m2"))
    area_m2 = flt(spec.get("area_m2"))

    if raw_rate > 0 and raw_area <= 0:
        frappe.throw("Raw sheet dimensions are required to calculate raw cost per m².")

    if raw_area > 0 and raw_rate > 0:
        spec.raw_cost_per_m2 = flt(raw_rate / raw_area, 6)
    else:
        spec.raw_cost_per_m2 = 0

    spec.raw_cost_per_finished_piece = flt(spec.raw_cost_per_m2 * area_m2, 6) if area_m2 > 0 else 0
    waste_pct = validate_waste_percent(spec.get("waste_percent"))
    spec.adjusted_material_cost_per_piece = calculate_adjusted_material_cost(
        spec.raw_cost_per_finished_piece, waste_pct
    )


def calculate_raw_selling_price(spec) -> None:
    """Compute the raw selling amount from the already-fetched per-m² selling rate.

    raw_selling_rate_per_m2 must come directly from a selling Item Price with UOM
    Square Meter (see fetch_raw_selling_rate_per_m2). It is intentionally NOT derived
    by dividing a per-sheet selling price by the raw sheet area anymore.
    """
    selling_rate_per_m2 = flt(spec.get("raw_selling_rate_per_m2"))
    area_m2 = flt(spec.get("area_m2"))

    spec.raw_selling_amount_per_finished_piece = (
        flt(selling_rate_per_m2 * area_m2, 6) if area_m2 > 0 and selling_rate_per_m2 > 0 else 0
    )


def calculate_processing_amounts(spec, *, settings=None) -> None:
    """Sum processing amounts from operation_pricing table; fall back to settings if table is empty."""
    operation_rows = spec.get("operation_pricing") or []
    cfg = _load_settings(settings)

    if operation_rows:
        area_total = 0.0
        edge_total = 0.0
        unit_total = 0.0
        cost_total = 0.0
        currency = get_spec_currency(spec)

        for row in operation_rows:
            operation = row.get("operation") if hasattr(row, "get") else row.operation
            if not _is_operation_selected(spec, operation):
                continue

            pricing_basis = row.get("pricing_basis") if hasattr(row, "get") else row.pricing_basis
            qty_field = OPERATION_QUANTITY_FIELD.get(operation)
            if not qty_field:
                continue

            if pricing_basis == "Per Unit":
                quantity = cint(spec.get(qty_field))
            else:
                quantity = flt(spec.get(qty_field))

            rate = flt(row.get("rate") if hasattr(row, "get") else row.rate)
            amount = flt(quantity * rate, 2)

            # Internal cost on the same chargeable quantity. It comes only from the cost rate in
            # Glass Factory Settings, so selling-rate overrides never touch it.
            cost_rate, cost_rate_set, _found = get_operation_cost_info(
                operation, currency, pricing_basis, settings=cfg
            )
            cost_amount = flt(quantity * cost_rate, 2)
            cost_total += cost_amount

            row.quantity = quantity
            row.amount = amount
            row.cost_rate = cost_rate
            row.cost_amount = cost_amount
            row.cost_rate_set = 1 if cost_rate_set else 0

            if pricing_basis == "Per Square Meter":
                area_total += amount
            elif pricing_basis == "Per Edge Meter":
                edge_total += amount
            elif pricing_basis == "Per Unit":
                unit_total += amount

        spec.area_processing_amount_per_piece = flt(area_total, 2)
        spec.edge_processing_amount_per_piece = flt(edge_total, 2)
        spec.unit_processing_amount_per_piece = flt(unit_total, 2)
        spec.processing_cost_per_piece = flt(cost_total, 2)
    else:
        _calculate_processing_amounts_from_settings(spec, settings=cfg)
        spec.processing_cost_per_piece = calculate_internal_processing_cost(spec, settings=cfg)

    spec.processing_amount_per_piece = flt(
        spec.area_processing_amount_per_piece
        + spec.edge_processing_amount_per_piece
        + spec.unit_processing_amount_per_piece,
        2,
    )


def _calculate_processing_amounts_from_settings(spec, *, settings=None) -> None:
    """Legacy: compute processing amounts directly from Glass Factory Settings rates."""
    currency = get_spec_currency(spec)
    cfg = _load_settings(settings)
    chargeable_area = flt(spec.chargeable_area_m2)
    edge_meter = flt(spec.edge_meter)

    area_rate_total = 0.0
    for operation in AREA_OPERATIONS:
        fieldname = BOOLEAN_OPERATION_FIELDS[operation]
        if cint(spec.get(fieldname)):
            area_rate_total += get_operation_rate(
                operation, currency, OPERATION_PRICING_BASIS[operation], settings=cfg
            )

    edge_rate_total = 0.0
    for operation in EDGE_OPERATIONS:
        fieldname = BOOLEAN_OPERATION_FIELDS[operation]
        if cint(spec.get(fieldname)):
            edge_rate_total += get_operation_rate(
                operation, currency, OPERATION_PRICING_BASIS[operation], settings=cfg
            )

    unit_amount = 0.0
    for operation, count_field in UNIT_OPERATIONS.items():
        count = cint(spec.get(count_field))
        if count > 0:
            rate = get_operation_rate(
                operation, currency, OPERATION_PRICING_BASIS[operation], settings=cfg
            )
            unit_amount += count * rate

    spec.area_processing_amount_per_piece = flt(chargeable_area * area_rate_total, 2)
    spec.edge_processing_amount_per_piece = flt(edge_meter * edge_rate_total, 2)
    spec.unit_processing_amount_per_piece = flt(unit_amount, 2)


def calculate_final_pricing(spec) -> None:
    area_m2 = flt(spec.get("area_m2"))

    if area_m2 <= 0:
        frappe.throw("Area (m²) must be greater than zero to calculate pricing.")

    raw_selling = flt(spec.get("raw_selling_amount_per_finished_piece"))
    raw_cost = flt(spec.get("raw_cost_per_finished_piece"))
    # Use selling price for customer material charge when available; fall back to buying cost.
    material_charge = raw_selling if raw_selling > 0 else raw_cost
    spec.calculated_amount_per_piece = flt(
        material_charge + flt(spec.processing_amount_per_piece),
        2,
    )
    spec.calculated_rate_per_m2 = flt(spec.calculated_amount_per_piece / area_m2, 6)

    # The selling documents bill each piece at its area rounded to the Quantity precision and store the
    # rate to the rate precision. Pricing the specification the same way keeps its rate, price per piece
    # and amount identical to the Quotation, Sales Order, Delivery Note and Sales Invoice built from it.
    from glass_factory.glass_factory.selling_uom import billing_area_m2

    billed_area_m2 = billing_area_m2(area_m2)
    rate_precision = cint(frappe.get_precision("Sales Order Item", "rate", currency=get_spec_currency(spec))) or 2
    calculated_rate = flt(spec.calculated_rate_per_m2, rate_precision)

    manual_rate = flt(spec.get("manual_selling_rate_per_m2"))
    if manual_rate > 0:
        spec.selling_rate_per_m2 = flt(manual_rate, rate_precision)
        spec.price_override = 1
    else:
        spec.selling_rate_per_m2 = calculated_rate
        spec.price_override = 0

    spec.price_difference_per_m2 = flt(spec.selling_rate_per_m2 - calculated_rate, 6)
    spec.rate_per_piece = flt(spec.selling_rate_per_m2 * billed_area_m2, 2)

    qty = flt(spec.get("qty")) or 1
    spec.amount = flt(spec.selling_rate_per_m2 * billed_area_m2 * qty, 2)


def calculate_internal_processing_cost(spec, *, settings=None) -> float:
    """Processing cost from internal cost rates when there are no operation rows to sum.

    Selling-rate overrides are ignored. With operation rows, calculate_processing_amounts
    sums the rows' cost_amount instead, so the rows and the margin always agree.
    """
    currency = get_spec_currency(spec)
    cfg = _load_settings(settings)
    total = 0.0
    for operation, qty_field in OPERATION_QUANTITY_FIELD.items():
        if not _is_operation_selected(spec, operation):
            continue
        basis = OPERATION_PRICING_BASIS.get(operation)
        quantity = cint(spec.get(qty_field)) if basis == "Per Unit" else flt(spec.get(qty_field))
        total += flt(quantity) * get_operation_cost_rate(operation, currency, basis, settings=cfg)
    return flt(total, 2)


def calculate_margin_fields(spec) -> None:
    """Compute gross profit from waste-adjusted material cost plus internal processing cost."""
    area_m2 = flt(spec.get("area_m2"))
    qty = flt(spec.get("qty")) or 1

    raw_cost = flt(spec.get("raw_cost_per_finished_piece"))
    waste_pct = validate_waste_percent(spec.get("waste_percent"))
    adjusted_material = flt(spec.get("adjusted_material_cost_per_piece"))
    if raw_cost > 0 and (adjusted_material <= 0 or waste_pct > 0):
        adjusted_material = calculate_adjusted_material_cost(raw_cost, waste_pct)
        spec.adjusted_material_cost_per_piece = adjusted_material

    # processing_cost_per_piece is the sum of the operation rows' internal cost amounts.
    estimated_cost = adjusted_material + flt(spec.get("processing_cost_per_piece"))
    spec.estimated_cost_per_piece = flt(estimated_cost, 2)

    rate_per_piece = flt(spec.get("rate_per_piece"))
    gross_profit_per_piece = flt(rate_per_piece - spec.estimated_cost_per_piece, 2)
    spec.gross_profit_per_piece = gross_profit_per_piece
    spec.gross_profit_per_m2 = flt(gross_profit_per_piece / area_m2, 6) if area_m2 > 0 else 0
    spec.gross_profit_percent = (
        flt(gross_profit_per_piece / rate_per_piece * 100, 2) if rate_per_piece != 0 else 0
    )
    spec.total_gross_profit = flt(gross_profit_per_piece * qty, 2)


def collect_pricing_warnings(spec) -> list[str]:
    """Return a list of pricing warning messages for the spec."""
    warnings = []

    if flt(spec.get("raw_sheet_rate_per_piece")) <= 0:
        warnings.append(
            "Warning: Raw buying cost is missing. Profit calculation may be wrong."
        )

    if flt(spec.get("raw_selling_rate_per_m2")) <= 0:
        warnings.append(
            "Warning: Raw selling price per m² is missing. Customer material price is incomplete."
        )

    zero_rate_ops = [
        (row.get("operation") if hasattr(row, "get") else row.operation)
        for row in (spec.get("operation_pricing") or [])
        if flt(row.get("rate") if hasattr(row, "get") else row.rate) <= 0
    ]
    if zero_rate_ops:
        warnings.append(
            f"Warning: Some selected operations have zero rate: {', '.join(zero_rate_ops)}"
        )

    currency = get_spec_currency(spec)
    cfg = _load_settings()
    zero_cost_ops = []
    for row in spec.get("operation_pricing") or []:
        op = row.get("operation") if hasattr(row, "get") else row.operation
        basis = row.get("pricing_basis") if hasattr(row, "get") else row.pricing_basis
        row_cost = flt(row.get("cost_rate") if hasattr(row, "get") else row.cost_rate)
        if row_cost <= 0:
            _cfg_rate, cost_rate_set, found = get_operation_cost_info(op, currency, basis, settings=cfg)
            if not (found and cost_rate_set):
                zero_cost_ops.append(op)
    if zero_cost_ops:
        warnings.append(
            "Warning: No internal cost rate is configured for "
            f"{', '.join(zero_cost_ops)}. Margin treats those operations as free."
        )

    return warnings


COST_RESULT_KEYS = (
    "raw_sheet_rate_per_piece",
    "raw_cost_per_m2",
    "raw_cost_per_finished_piece",
    "adjusted_material_cost_per_piece",
    "processing_cost_per_piece",
    "estimated_cost_per_piece",
    "gross_profit_per_piece",
    "gross_profit_per_m2",
    "gross_profit_percent",
    "total_gross_profit",
)


def pricing_result(spec) -> dict:
    """Pricing figures for the form. Internal costs are left out for users without cost access."""
    from glass_factory.glass_factory.authorization import can_view_costs

    result = _pricing_result(spec)
    result["processing_cost_per_piece"] = flt(spec.get("processing_cost_per_piece"))
    if not can_view_costs():
        for key in COST_RESULT_KEYS:
            result.pop(key, None)
    return result


def _pricing_result(spec) -> dict:
    return {
        "raw_sheet_rate_per_piece": flt(spec.get("raw_sheet_rate_per_piece")),
        "raw_cost_per_m2": flt(spec.get("raw_cost_per_m2")),
        "raw_cost_per_finished_piece": flt(spec.get("raw_cost_per_finished_piece")),
        "waste_percent": flt(spec.get("waste_percent")),
        "adjusted_material_cost_per_piece": flt(spec.get("adjusted_material_cost_per_piece")),
        "raw_sheet_selling_rate_per_piece": flt(spec.get("raw_sheet_selling_rate_per_piece")),
        "raw_selling_rate_per_m2": flt(spec.get("raw_selling_rate_per_m2")),
        "raw_selling_amount_per_finished_piece": flt(
            spec.get("raw_selling_amount_per_finished_piece")
        ),
        "edge_meter": flt(spec.get("edge_meter")),
        "chargeable_area_m2": flt(spec.get("chargeable_area_m2")),
        "total_chargeable_area_m2": flt(spec.get("total_chargeable_area_m2")),
        "area_processing_amount_per_piece": flt(spec.get("area_processing_amount_per_piece")),
        "edge_processing_amount_per_piece": flt(spec.get("edge_processing_amount_per_piece")),
        "unit_processing_amount_per_piece": flt(spec.get("unit_processing_amount_per_piece")),
        "processing_amount_per_piece": flt(spec.get("processing_amount_per_piece")),
        "calculated_amount_per_piece": flt(spec.get("calculated_amount_per_piece")),
        "calculated_rate_per_m2": flt(spec.get("calculated_rate_per_m2")),
        "manual_selling_rate_per_m2": flt(spec.get("manual_selling_rate_per_m2")),
        "selling_rate_per_m2": flt(spec.get("selling_rate_per_m2")),
        "price_override": cint(spec.get("price_override")),
        "price_difference_per_m2": flt(spec.get("price_difference_per_m2")),
        "rate_per_piece": flt(spec.get("rate_per_piece")),
        "amount": flt(spec.get("amount")),
        "estimated_cost_per_piece": flt(spec.get("estimated_cost_per_piece")),
        "gross_profit_per_piece": flt(spec.get("gross_profit_per_piece")),
        "gross_profit_per_m2": flt(spec.get("gross_profit_per_m2")),
        "gross_profit_percent": flt(spec.get("gross_profit_percent")),
        "total_gross_profit": flt(spec.get("total_gross_profit")),
    }

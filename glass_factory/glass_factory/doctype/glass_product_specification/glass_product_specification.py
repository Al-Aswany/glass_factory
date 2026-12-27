"""Glass Product Specification controller."""

from __future__ import annotations

import frappe
from frappe.model.document import Document
from frappe.utils import cint, flt, now_datetime

from glass_factory.glass_factory.item_resolver import (
    build_final_item_code_from_spec,
    build_glass_operation_code,
    generate_items_from_spec,
    get_allowed_glass_types,
    get_item_glass_meta,
    infer_glass_role_from_item_code,
    spec_is_used_in_transaction,
    validate_glass_type,
)
from glass_factory.glass_factory.design_attachments import sync_design_attachments_to_item
from glass_factory.glass_factory.spec_pricing import (
    OPERATION_ORDER,
    OPERATION_QUANTITY_FIELD,
    _is_operation_selected,
    build_operation_pricing_rows,
    calculate_raw_cost,
    calculate_spec_pricing,
    collect_pricing_warnings,
    fetch_raw_selling_rate_per_m2,
    fetch_raw_sheet_rate,
    get_spec_currency,
    pricing_result,
    validate_waste_percent,
)
from glass_factory.glass_factory.operation_rates import OPERATION_PRICING_BASIS

OPERATION_LABELS = {
    "polish": "Polish",
    "bevel": "Bevel",
    "temper": "Temper",
    "sandblast": "Sandblast",
    "laminate": "Laminate",
}

TECHNICAL_SPEC_FIELDS = (
    "glass_type",
    "thickness_mm",
    "length_mm",
    "width_mm",
    "raw_sheet_item",
    "raw_sheet_length_mm",
    "raw_sheet_width_mm",
    "polish",
    "bevel",
    "temper",
    "sandblast",
    "laminate",
    "hole_count",
    "special_hole_count",
    "slot_count",
    "special_slot_count",
)

TRANSACTION_READY_STATUSES = frozenset({"Ready", "Items Generated", "Used", "Submitted"})
PRICING_REFRESHED_STATUSES = frozenset({"Priced", "Ready", "Items Generated", "Used"})

REFRESH_PRICING_REQUIRED_FIELDS = (
    "customer",
    "company",
    "currency",
    "price_list",
    "raw_sheet_item",
    "length_mm",
    "width_mm",
    "qty",
)

ELIGIBLE_SOURCE_GLASS_ROLES = ("Raw Sheet", "Remnant")


def validate_raw_sheet_item_eligibility(item_code: str, *, company: str | None = None) -> dict:
    """Validate that an Item is an eligible Raw Sheet or reusable Remnant for specifications.

    - Raw Sheet items must be enabled stock items, non-sales, purchase-enabled, with valid glass
      dimensions and an allowed glass type.
    - Remnant items are eligible reusable sources even when is_purchase_item is unchecked.
    - Accessories, Cut WIP, Final goods, Scrap, disabled items, templates, and non-glass items
      are rejected with clear business-friendly messages.
    """
    if not item_code:
        frappe.throw("Raw Glass Sheet is required.")

    if not frappe.db.exists("Item", item_code):
        frappe.throw(f"Selected Raw Glass Sheet Item {item_code} does not exist.")

    item = frappe.get_doc("Item", item_code)
    if frappe.session.user != "Administrator" and not frappe.has_permission("Item", "read", doc=item):
        frappe.throw(
            f"You do not have permission to use Item {item_code}.",
            frappe.PermissionError,
        )

    if cint(item.get("disabled")):
        frappe.throw(f"Item {item_code} is disabled and cannot be used as a raw glass source.")

    if not cint(item.get("is_stock_item")):
        frappe.throw(f"Item {item_code} is not a stock item and cannot be used as a raw glass source.")

    if cint(item.get("has_variants")):
        frappe.throw(
            f"Item {item_code} is a template item with variants. Select a concrete Raw Sheet or Remnant item."
        )

    role = (item.get("gf_glass_item_role") or infer_glass_role_from_item_code(item_code) or "").strip()
    if role not in ELIGIBLE_SOURCE_GLASS_ROLES:
        role_label = role or "non-glass / ordinary item"
        frappe.throw(
            f"Item {item_code} ({role_label}) cannot be used as a Raw Glass Sheet. "
            "Select an eligible Raw Sheet or reusable Remnant glass item."
        )

    if cint(item.get("is_sales_item")):
        frappe.throw(
            f"{role} item {item_code} is marked for sales. "
            "Raw Sheets and Remnants used in specifications must have 'Allow Sales' unchecked."
        )

    if role == "Raw Sheet" and not cint(item.get("is_purchase_item")):
        frappe.throw(
            f"Raw Sheet item {item_code} is not enabled for purchase. "
            "Enable 'Allow Purchase' on the Raw Sheet item or select a reusable Remnant."
        )

    meta = get_item_glass_meta(item_code)
    glass_type = (meta.get("gf_base_glass_type") or item.get("gf_base_glass_type") or "").strip()
    thickness_mm = flt(meta.get("gf_thickness_mm")) or flt(item.get("gf_thickness_mm"))
    length_mm = flt(meta.get("gf_length_mm")) or flt(item.get("gf_length_mm"))
    width_mm = flt(meta.get("gf_width_mm")) or flt(item.get("gf_width_mm"))

    if not glass_type:
        frappe.throw(f"Item {item_code} is missing a glass type and cannot be used as a raw glass source.")
    validate_glass_type(glass_type, context=f"Item {item_code}")

    if thickness_mm <= 0 or length_mm <= 0 or width_mm <= 0:
        frappe.throw(
            f"Item {item_code} must have positive thickness, length, and width dimensions "
            "to be used as a raw glass source."
        )

    if company and item.get("item_defaults"):
        companies_with_defaults = {
            row.company for row in item.get("item_defaults") if row.get("company")
        }
        if companies_with_defaults and company not in companies_with_defaults:
            frappe.throw(
                f"Item {item_code} is restricted to company {', '.join(sorted(companies_with_defaults))} "
                f"and cannot be used for company {company}."
            )

    return {
        "item_code": item_code,
        "role": role,
        "glass_type": glass_type,
        "thickness_mm": thickness_mm,
        "length_mm": length_mm,
        "width_mm": width_mm,
    }


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def raw_sheet_item_query(doctype, txt, searchfield, start, page_len, filters):
    """Link query exposing only eligible Raw Sheet and reusable Remnant glass items."""
    from frappe.desk.reportview import get_match_cond

    filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
    company = (filters.get("company") or "").strip()
    allowed_types = [t.upper() for t in (get_allowed_glass_types() or []) if t]

    conditions = [
        "i.disabled = 0",
        "i.is_stock_item = 1",
        "i.has_variants = 0",
        "i.is_sales_item = 0",
        "((i.gf_glass_item_role = 'Raw Sheet' AND i.is_purchase_item = 1) OR i.gf_glass_item_role = 'Remnant')",
        "i.gf_thickness_mm > 0",
        "i.gf_length_mm > 0",
        "i.gf_width_mm > 0",
    ]
    params: dict = {
        "txt": f"%{txt or ''}%",
        "start": cint(start),
        "page_len": cint(page_len) or 20,
    }

    if allowed_types:
        conditions.append("UPPER(COALESCE(i.gf_base_glass_type, '')) IN %(allowed_types)s")
        params["allowed_types"] = tuple(allowed_types)

    if company:
        conditions.append(
            "(NOT EXISTS (SELECT 1 FROM `tabItem Default` idf WHERE idf.parent = i.name AND idf.company IS NOT NULL AND idf.company != '') "
            "OR EXISTS (SELECT 1 FROM `tabItem Default` idf WHERE idf.parent = i.name AND idf.company = %(company)s))"
        )
        params["company"] = company

    search_clauses = ["i.name LIKE %(txt)s", "i.item_name LIKE %(txt)s"]
    if frappe.get_meta("Item").has_field("gf_legacy_reference"):
        search_clauses.append("COALESCE(i.gf_legacy_reference, '') LIKE %(txt)s")
    conditions.append(f"({' OR '.join(search_clauses)})")

    match_cond = get_match_cond("Item")
    if match_cond:
        match_cond = match_cond.replace("`tabItem`", "i")

    sql = f"""
        SELECT i.name, i.item_name, i.gf_glass_item_role
        FROM `tabItem` i
        WHERE {' AND '.join(conditions)}
        {match_cond}
        ORDER BY
            CASE WHEN i.gf_glass_item_role = 'Raw Sheet' THEN 0 ELSE 1 END,
            i.name ASC
        LIMIT %(page_len)s OFFSET %(start)s
    """
    return frappe.db.sql(sql, params)


@frappe.whitelist()
def resolve_currency_pricing_context(
    currency: str,
    company: str | None = None,
    current_price_list: str | None = None,
) -> dict:
    """Validate/resolve selling Price List when currency changes on Glass Product Specification."""
    from glass_factory.glass_factory.authorization import require_logged_in_glass_user
    from glass_factory.glass_factory.price_lists import (
        _price_list_record,
        resolve_selling_price_list,
    )

    require_logged_in_glass_user()
    req_currency = (currency or "").strip()
    if not req_currency:
        return {"price_list": "", "cleared_incompatible": bool(current_price_list)}

    current_pl = (current_price_list or "").strip()
    cleared = False
    if current_pl:
        rec = _price_list_record(current_pl)
        if (
            rec
            and cint(rec.get("enabled"))
            and cint(rec.get("selling"))
            and (rec.get("currency") or "").strip() == req_currency
        ):
            return {"price_list": current_pl, "cleared_incompatible": False}
        cleared = True

    resolved = (
        resolve_selling_price_list(
            req_currency,
            company=(company or "").strip() or None,
            throw_if_missing=False,
        )
        or ""
    )
    return {"price_list": resolved, "cleared_incompatible": cleared}


@frappe.whitelist()
def get_default_waste_percent() -> float:
    """Return Default Waste % configured in Glass Factory Settings (defaults to 0)."""
    from glass_factory.glass_factory.authorization import require_logged_in_glass_user

    require_logged_in_glass_user()
    if frappe.db.exists("DocType", "Glass Factory Settings"):
        return flt(frappe.db.get_single_value("Glass Factory Settings", "default_waste_percent") or 0)
    return 0.0


PREVIEW_ALLOWED_INPUT_FIELDS = (
    "company",
    "currency",
    "price_list",
    "raw_sheet_item",
    "length_mm",
    "width_mm",
    "qty",
    "manual_selling_rate_per_m2",
    "polish",
    "bevel",
    "temper",
    "sandblast",
    "laminate",
    "hole_count",
    "special_hole_count",
    "slot_count",
    "special_slot_count",
)

PREVIEW_EXCLUDED_RESULT_KEYS = (
    "waste_percent",
    "manual_selling_rate_per_m2",
    "price_list",
    "currency",
    "company",
    "raw_sheet_item",
    "length_mm",
    "width_mm",
    "qty",
    "polish",
    "bevel",
    "temper",
    "sandblast",
    "laminate",
    "hole_count",
    "special_hole_count",
    "slot_count",
    "special_slot_count",
    "status",
)


@frappe.whitelist()
def preview_spec_pricing(spec_data=None) -> dict:
    """Stateless pricing preview for Glass Product Specification.

    Never saves to the database and never returns `frappe.response.docs`, so calling
    this endpoint via `frappe.call` cannot trigger `frappe.model.sync` and cannot
    overwrite newer user inputs on the form.
    """
    from glass_factory.glass_factory.authorization import require_logged_in_glass_user

    require_logged_in_glass_user()
    data = frappe.parse_json(spec_data) if isinstance(spec_data, str) else spec_data
    if not isinstance(data, dict):
        return {}

    raw_sheet_item = (data.get("raw_sheet_item") or "").strip()
    if not raw_sheet_item or not frappe.db.exists("Item", raw_sheet_item):
        return {}

    raw_waste = data.get("waste_percent")
    if raw_waste is None or (isinstance(raw_waste, str) and not raw_waste.strip()):
        waste_percent = get_default_waste_percent()
    else:
        try:
            waste_percent = validate_waste_percent(raw_waste, label="Waste %")
        except frappe.ValidationError as exc:
            return {"skipped": True, "reason": str(exc)}

    doc = frappe.new_doc("Glass Product Specification")
    for fieldname in PREVIEW_ALLOWED_INPUT_FIELDS:
        if fieldname in data:
            doc.set(fieldname, data.get(fieldname))
    doc.waste_percent = waste_percent

    # Copy only safe manual-override metadata; server always recomputes default rates and costs.
    op_rows = data.get("operation_pricing")
    if isinstance(op_rows, list):
        for row in op_rows:
            if not isinstance(row, dict):
                continue
            op = (row.get("operation") or "").strip()
            if not op:
                continue
            doc.append(
                "operation_pricing",
                {
                    "operation": op,
                    "currency": (row.get("currency") or "").strip(),
                    "is_overridden": cint(row.get("is_overridden")),
                    "rate": flt(row.get("rate")),
                    "default_rate": flt(row.get("default_rate")),
                    "source": (row.get("source") or "").strip(),
                    "remarks": row.get("remarks") or "",
                },
            )

    try:
        doc._handle_pricing_context_changes()
        doc._validate_raw_sheet_item()
        doc._validate_price_list()
        doc.pull_from_raw_sheet_item(force_price_lookup=True)
    except frappe.ValidationError as exc:
        return {"skipped": True, "reason": str(exc)}

    doc.calculate_area()
    doc.update_item_code_preview()
    doc.build_technical_summary()

    if flt(doc.length_mm) > 0 and flt(doc.width_mm) > 0:
        doc.calculate_processing_quantities()
        build_operation_pricing_rows(doc, reset_overrides=False)
        doc.calculate_pricing()

    result = {
        "glass_type": doc.get("glass_type"),
        "thickness_mm": doc.get("thickness_mm"),
        "raw_sheet_length_mm": doc.get("raw_sheet_length_mm"),
        "raw_sheet_width_mm": doc.get("raw_sheet_width_mm"),
        "raw_sheet_area_m2": doc.get("raw_sheet_area_m2"),
        "area_m2": doc.get("area_m2"),
        "total_area_m2": doc.get("total_area_m2"),
        "item_code_preview": doc.get("item_code_preview"),
        "operation_code_preview": doc.get("operation_code_preview"),
        "technical_summary": doc.get("technical_summary"),
    }
    # pricing_result() is the single authority that strips internal cost keys for non-cost-viewers.
    result.update(pricing_result(doc))
    for key in PREVIEW_EXCLUDED_RESULT_KEYS:
        result.pop(key, None)
    return result


class GlassProductSpecification(Document):
    def validate(self):
        if self.docstatus != 1:
            self._handle_pricing_context_changes()
            self._validate_raw_sheet_item()
            self._validate_price_list()
            self.pull_from_raw_sheet_item()
        self._validate_glass_dimensions()
        self.calculate_area()
        self.validate_counts()
        self.validate_primary_design_attachment()
        self.update_item_code_preview()
        self.build_technical_summary()
        if self.docstatus != 1:
            self._initialize_and_validate_waste_percent()
            self.calculate_processing_quantities()
            build_operation_pricing_rows(self, reset_overrides=False)
            self.calculate_pricing()
        self._check_regeneration_required()

    def _initialize_and_validate_waste_percent(self):
        raw_waste = self.get("waste_percent")
        if self.is_new() and (raw_waste is None or (isinstance(raw_waste, str) and not raw_waste.strip())):
            self.waste_percent = get_default_waste_percent()
        else:
            self.waste_percent = validate_waste_percent(raw_waste, label="Waste %")

    def _validate_raw_sheet_item(self):
        if not self.raw_sheet_item:
            return
        validate_raw_sheet_item_eligibility(self.raw_sheet_item, company=self.get("company"))

    def _validate_price_list(self):
        if not self.get("price_list"):
            return
        from glass_factory.glass_factory.price_lists import _validate_price_list_for_purpose

        _validate_price_list_for_purpose(
            self.price_list,
            currency=get_spec_currency(self),
            purpose="selling",
            source_label="Specification selling",
        )

    def _handle_pricing_context_changes(self):
        """Clear stale cached rates, enforce cost authority, and clear incompatible overrides."""
        from glass_factory.glass_factory.authorization import can_view_costs

        before = self.get_doc_before_save() if not self.is_new() else None
        if before is None and not self.is_new() and self.name and frappe.db.exists(self.doctype, self.name):
            before = frappe.db.get_value(
                self.doctype,
                self.name,
                [
                    "currency",
                    "raw_sheet_item",
                    "price_list",
                    "customer",
                    "raw_sheet_rate_per_piece",
                    "manual_selling_rate_per_m2",
                ],
                as_dict=True,
            )
        new_currency = get_spec_currency(self)

        currency_changed = bool(
            before and before.get("currency") and self.get("currency") and before.get("currency") != self.get("currency")
        )
        raw_item_changed = bool(before and before.get("raw_sheet_item") != self.get("raw_sheet_item"))
        price_list_changed = bool(before and before.get("price_list") != self.get("price_list"))
        customer_changed = bool(before and before.get("customer") != self.get("customer"))

        # Prevent unauthorized users from tampering with server-authoritative raw buying cost
        if not can_view_costs():
            if before and not currency_changed and not raw_item_changed:
                self.raw_sheet_rate_per_piece = flt(before.get("raw_sheet_rate_per_piece"))
            else:
                self.raw_sheet_rate_per_piece = 0

        # Also detect operation rows left over from a different currency (e.g., mutated in memory)
        op_currency_mismatch = any(
            (row.get("currency") or "").strip() and (row.get("currency") or "").strip() != new_currency
            for row in (self.get("operation_pricing") or [])
        )

        if currency_changed or op_currency_mismatch:
            self.raw_sheet_rate_per_piece = 0
            self.raw_selling_rate_per_m2 = 0
            # Never silently reinterpret a manual selling override from another currency
            if currency_changed:
                self.manual_selling_rate_per_m2 = 0
                self.price_override = 0
            if self.get("price_list"):
                pl_currency = frappe.db.get_value("Price List", self.price_list, "currency")
                if pl_currency and pl_currency != new_currency:
                    from glass_factory.glass_factory.price_lists import resolve_selling_price_list

                    self.price_list = (
                        resolve_selling_price_list(
                            new_currency,
                            company=self.get("company"),
                            throw_if_missing=False,
                        )
                        or ""
                    )
            if self.get("operation_pricing"):
                build_operation_pricing_rows(self, reset_overrides=True)
        else:
            if raw_item_changed:
                self.raw_sheet_rate_per_piece = 0
                self.raw_selling_rate_per_m2 = 0
            elif price_list_changed or customer_changed:
                self.raw_selling_rate_per_m2 = 0

        # Auto-populate selling price_list from explicit currency mapping when blank on draft
        if not self.get("price_list") and self.get("currency") and frappe.db.exists("DocType", "Glass Factory Settings"):
            settings = frappe.get_single("Glass Factory Settings")
            from glass_factory.glass_factory.price_lists import _get_currency_mappings

            mapped = [
                row
                for row in _get_currency_mappings(settings)
                if cint(row.get("enabled")) and (row.get("currency") or "").strip() == new_currency
            ]
            if len(mapped) == 1 and mapped[0].get("selling_price_list"):
                self.price_list = mapped[0].get("selling_price_list")

    def before_submit(self):
        self._validate_submit_prerequisites()

    def on_cancel(self):
        self.status = "Cancelled"

    def on_submit(self):
        if self.status != "Cancelled":
            self.db_set("status", "Submitted", update_modified=False)

    def _validate_submit_prerequisites(self):
        if not cint(self.items_generated):
            frappe.throw("Generate items before submitting this specification.")
        if flt(self.rate_per_piece) <= 0:
            frappe.throw("Final Price / Piece must be greater than zero before submit.")
        final_item = self.get("final_item_code") or self.get("generated_item")
        if not final_item:
            frappe.throw("Final item must exist before submit.")
        if self.get("generation_status") not in ("Generated",):
            frappe.throw("Generation status must be Generated before submit.")
        validate_waste_percent(self.get("waste_percent"), label="Waste %")
        self._validate_operation_pricing_for_submit()

    def _validate_operation_pricing_for_submit(self):
        expected_ops = [op for op in OPERATION_ORDER if _is_operation_selected(self, op)]
        rows = list(self.get("operation_pricing") or [])

        if not expected_ops:
            if rows:
                frappe.throw("Operation Pricing rows must be empty when no processing operations are selected.")
            if abs(flt(self.get("processing_cost_per_piece"), 2)) > 0.01:
                frappe.throw("Internal Processing Cost / Piece must be zero when no processing operations are selected.")
            return

        if not rows:
            frappe.throw(
                "Operation Pricing rows are missing for selected operations: "
                + ", ".join(expected_ops)
                + ". Save draft or refresh pricing before submitting."
            )

        spec_currency = get_spec_currency(self)
        seen_ops: set[str] = set()
        expected_set = set(expected_ops)
        cost_sum = 0.0
        selling_sum = 0.0

        for row in rows:
            op = (row.get("operation") or "").strip()
            if not op:
                frappe.throw(f"Operation Pricing row {row.idx}: Operation is required.")
            if op in seen_ops:
                frappe.throw(f"Operation Pricing contains duplicate rows for {op}.")
            seen_ops.add(op)
            if op not in expected_set:
                frappe.throw(f"Operation Pricing row {op} is not selected on this specification.")

            expected_basis = OPERATION_PRICING_BASIS[op]
            if (row.get("pricing_basis") or "").strip() != expected_basis:
                frappe.throw(
                    f"Operation Pricing row {op}: Pricing Basis must be {expected_basis}, not {row.get('pricing_basis') or 'blank'}."
                )

            qty_field = OPERATION_QUANTITY_FIELD[op]
            expected_qty = cint(self.get(qty_field)) if expected_basis == "Per Unit" else flt(self.get(qty_field))
            row_qty = flt(row.get("quantity"))
            if row_qty <= 0 or abs(row_qty - expected_qty) > 1e-4:
                frappe.throw(
                    f"Operation Pricing row {op}: Quantity {row_qty} does not match expected {expected_qty}."
                )

            row_currency = (row.get("currency") or "").strip()
            if not row_currency or row_currency != spec_currency:
                frappe.throw(
                    f"Operation Pricing row {op}: Currency {row_currency or 'blank'} must match specification currency {spec_currency}."
                )

            rate = flt(row.get("rate"))
            cost_rate = flt(row.get("cost_rate"))
            if rate < 0 or cost_rate < 0:
                frappe.throw(f"Operation Pricing row {op}: Rates cannot be negative.")

            expected_amt = flt(row_qty * rate, 2)
            row_amt = flt(row.get("amount"), 2)
            if abs(row_amt - expected_amt) > 0.01:
                frappe.throw(
                    f"Operation Pricing row {op}: Amount {row_amt} does not match Quantity × Rate ({expected_amt})."
                )

            expected_cost_amt = flt(row_qty * cost_rate, 2)
            row_cost_amt = flt(row.get("cost_amount"), 2)
            if abs(row_cost_amt - expected_cost_amt) > 0.01:
                frappe.throw(
                    f"Operation Pricing row {op}: Cost Amount {row_cost_amt} does not match Quantity × Cost Rate ({expected_cost_amt})."
                )

            cost_sum += row_cost_amt
            selling_sum += row_amt

        missing_ops = [op for op in expected_ops if op not in seen_ops]
        if missing_ops:
            frappe.throw(
                "Operation Pricing is incomplete. Missing selected operations: " + ", ".join(missing_ops) + "."
            )

        parent_cost = flt(self.get("processing_cost_per_piece"), 2)
        if abs(flt(cost_sum, 2) - parent_cost) > 0.01:
            frappe.throw(
                f"Operation Pricing total cost ({flt(cost_sum, 2)}) does not match Internal Processing Cost / Piece ({parent_cost})."
            )

        parent_selling = flt(self.get("processing_amount_per_piece"), 2)
        if abs(flt(selling_sum, 2) - parent_selling) > 0.01:
            frappe.throw(
                f"Operation Pricing total selling amount ({flt(selling_sum, 2)}) does not match Processing Charge ({parent_selling})."
            )

    def _validate_refresh_pricing_prerequisites(self):
        # Allow explicit currency mapping to supply price_list if blank
        if not self.get("price_list") and self.get("currency"):
            self._handle_pricing_context_changes()

        for fieldname in REFRESH_PRICING_REQUIRED_FIELDS:
            if not self.get(fieldname):
                frappe.throw(f"{self.meta.get_label(fieldname)} is required before refreshing pricing.")

        if flt(self.get("qty")) <= 0:
            frappe.throw(f"{self.meta.get_label('qty')} must be greater than zero.")

        self._handle_pricing_context_changes()
        self._validate_raw_sheet_item()
        self._validate_price_list()
        self.pull_from_raw_sheet_item(force_price_lookup=True)
        self._validate_glass_dimensions()
        self.calculate_area()

        if flt(self.raw_sheet_area_m2) <= 0:
            frappe.throw("Raw Sheet Area m² must be greater than zero.")

        # Always resolve and validate the selling price list for the current currency
        currency = get_spec_currency(self)
        from glass_factory.glass_factory.price_lists import resolve_selling_price_list

        self.price_list = resolve_selling_price_list(
            currency,
            explicit_price_list=self.price_list,
            company=self.company,
            throw_if_missing=True,
        )

        # Always refresh authoritative raw buying price from the configured buying Price List
        self.raw_sheet_rate_per_piece = 0
        self.fetch_raw_sheet_rate(fetch_from_item_price=True, force_refresh=True, throw_if_missing=True)

        # Always refresh authoritative raw selling price per m² from the resolved selling Price List
        self.raw_selling_rate_per_m2 = 0
        self.fetch_raw_selling_rate_per_m2(throw_if_missing=True)

        build_operation_pricing_rows(self)
        for row in self.get("operation_pricing") or []:
            if flt(row.rate) <= 0:
                frappe.throw(
                    f"Missing operation rate for {row.operation} in {currency}. Configure it in Glass Factory Settings."
                )

    def _has_valid_pricing(self) -> bool:
        return flt(self.calculated_amount_per_piece) > 0 and bool(self.item_code_preview)

    def _validate_generate_items_prerequisites(self):
        if (self.status or "Draft") not in PRICING_REFRESHED_STATUSES and not self._has_valid_pricing():
            frappe.throw("Refresh pricing before generating items.")

        if flt(self.calculated_amount_per_piece) <= 0:
            frappe.throw("Calculated Price / Piece must be greater than zero before generating items.")

        if not self.item_code_preview:
            frappe.throw("Item Code Preview is required before generating items.")

        final_item = self.get("final_item_code") or self.get("generated_item")
        if final_item and not cint(self.allow_regeneration):
            if self.generation_status != "Regeneration Required":
                frappe.throw(
                    "Items already generated. Enable Allow Regeneration or use Regenerate Items."
                )

    def _pricing_ready_for_generation(self) -> bool:
        return (
            flt(self.calculated_amount_per_piece) > 0
            and bool(self.item_code_preview)
            and (self.status or "Draft") in PRICING_REFRESHED_STATUSES
        )

    def _update_status_after_pricing_refresh(self):
        if self.docstatus == 1 or (self.status or "Draft") == "Cancelled":
            return
        if cint(self.items_generated) and self.generation_status == "Generated":
            self.status = "Items Generated"
            return
        self.status = "Ready" if self._pricing_ready_for_generation() else "Priced"

    def calculate_pricing(self):
        calculate_spec_pricing(self)

    def calculate_raw_cost(self):
        calculate_raw_cost(self)

    def calculate_processing_quantities(self):
        from glass_factory.glass_factory.spec_pricing import calculate_processing_quantities

        calculate_processing_quantities(self)

    def calculate_processing_amounts(self):
        from glass_factory.glass_factory.spec_pricing import calculate_processing_amounts

        calculate_processing_amounts(self)

    def calculate_final_pricing(self):
        from glass_factory.glass_factory.spec_pricing import calculate_final_pricing

        calculate_final_pricing(self)

    def fetch_raw_sheet_rate(
        self,
        *,
        fetch_from_item_price: bool = False,
        force_refresh: bool = False,
        throw_if_missing: bool = False,
    ):
        rate = fetch_raw_sheet_rate(
            self,
            fetch_from_item_price=fetch_from_item_price,
            force_refresh=force_refresh,
            throw_if_missing=throw_if_missing,
        )
        if rate > 0 or force_refresh:
            self.raw_sheet_rate_per_piece = rate
        return rate

    def fetch_raw_selling_rate_per_m2(self, *, throw_if_missing: bool = False):
        rate = fetch_raw_selling_rate_per_m2(self, throw_if_missing=throw_if_missing)
        self.raw_selling_rate_per_m2 = rate if rate > 0 else 0
        return rate

    def calculate_area(self):
        length = flt(self.length_mm)
        width = flt(self.width_mm)
        qty = flt(self.get("qty")) or 1
        self.area_m2 = flt((length * width) / 1_000_000, 6) if length > 0 and width > 0 else 0
        self.total_area_m2 = flt(self.area_m2 * qty, 6)

    def pull_from_raw_sheet_item(self, *, force_price_lookup: bool = False):
        if self.docstatus == 1 and not cint(self.allow_regeneration):
            return

        if not self.raw_sheet_item:
            self.glass_type = ""
            self.thickness_mm = 0
            self.raw_sheet_length_mm = 0
            self.raw_sheet_width_mm = 0
            self.raw_sheet_area_m2 = 0
            self.raw_sheet_rate_per_piece = 0
            self.raw_selling_rate_per_m2 = 0
            return

        meta = get_item_glass_meta(self.raw_sheet_item)
        glass_type = meta.get("gf_base_glass_type") or ""
        if glass_type:
            self.glass_type = glass_type

        thickness = flt(meta.get("gf_thickness_mm"))
        if thickness > 0:
            self.thickness_mm = thickness

        length = flt(meta.get("gf_length_mm"))
        width = flt(meta.get("gf_width_mm"))
        if not length or not width:
            item = frappe.get_doc("Item", self.raw_sheet_item)
            length = flt(item.get("gf_length_mm")) or length
            width = flt(item.get("gf_width_mm")) or width

        self.raw_sheet_length_mm = length
        self.raw_sheet_width_mm = width
        self.raw_sheet_area_m2 = (
            flt((length * width) / 1_000_000, 6) if length > 0 and width > 0 else 0
        )

        try:
            rate = fetch_raw_sheet_rate(
                self,
                fetch_from_item_price=True,
                force_refresh=force_price_lookup,
                throw_if_missing=False,
            )
        except frappe.ValidationError:
            rate = 0
        if rate > 0 or force_price_lookup:
            self.raw_sheet_rate_per_piece = rate

        # Selling is priced per m² directly from Item Price (UOM = Square Meter).
        # Never leave a stale selling rate when switching raw item / price list / currency.
        try:
            selling_rate = fetch_raw_selling_rate_per_m2(self, throw_if_missing=False)
        except frappe.ValidationError:
            selling_rate = 0
        if selling_rate > 0 or force_price_lookup:
            self.raw_selling_rate_per_m2 = selling_rate if selling_rate > 0 else 0

    def validate_counts(self):
        for fieldname in ("hole_count", "special_hole_count", "slot_count", "special_slot_count"):
            if cint(self.get(fieldname)) < 0:
                frappe.throw(f"{self.meta.get_label(fieldname)} cannot be negative.")

    def validate_primary_design_attachment(self):
        primary_rows = [row for row in self.design_attachments or [] if cint(row.is_primary)]
        if len(primary_rows) > 1:
            frappe.throw("Only one design attachment can be marked as primary.")

    def update_item_code_preview(self):
        if (
            not self.glass_type
            or flt(self.thickness_mm) <= 0
            or flt(self.length_mm) <= 0
            or flt(self.width_mm) <= 0
        ):
            self.item_code_preview = ""
            self.operation_code_preview = ""
            return

        self.item_code_preview = build_final_item_code_from_spec(self)
        self.operation_code_preview = build_glass_operation_code(
            polish=cint(self.polish),
            bevel=cint(self.bevel),
            hole_count=cint(self.hole_count),
            special_hole_count=cint(self.special_hole_count),
            slot_count=cint(self.slot_count),
            special_slot_count=cint(self.special_slot_count),
            temper=cint(self.temper),
            sandblast=cint(self.sandblast),
            laminate=cint(self.laminate),
        )

    def build_technical_summary(self):
        if (
            not self.glass_type
            or flt(self.thickness_mm) <= 0
            or flt(self.length_mm) <= 0
            or flt(self.width_mm) <= 0
        ):
            self.technical_summary = ""
            return

        parts = [
            f"{self.glass_type.upper()} {flt(self.thickness_mm):g}mm",
            f"{flt(self.length_mm):g} x {flt(self.width_mm):g} mm",
            f"Area {flt(self.area_m2):g} m²",
        ]

        operations = self._operation_summary_parts()
        if operations:
            parts.append(f"Operations: {', '.join(operations)}")

        self.technical_summary = ", ".join(parts)

    def _validate_glass_dimensions(self):
        if not self.raw_sheet_item:
            frappe.throw("Raw Glass Sheet is required.")
        if self.glass_type:
            validate_glass_type(self.glass_type, context="Glass type")
        if flt(self.thickness_mm) <= 0:
            frappe.throw("Thickness must be greater than zero.")
        if flt(self.length_mm) <= 0:
            frappe.throw("Finished Length must be greater than zero.")
        if flt(self.width_mm) <= 0:
            frappe.throw("Finished Width must be greater than zero.")

    def _operation_summary_parts(self) -> list[str]:
        parts: list[str] = []
        for fieldname, label in OPERATION_LABELS.items():
            if cint(self.get(fieldname)):
                parts.append(label)

        count_labels = {
            "hole_count": "Hole",
            "special_hole_count": "Special Hole",
            "slot_count": "Slot",
            "special_slot_count": "Special Slot",
        }
        for fieldname, label in count_labels.items():
            count = cint(self.get(fieldname))
            if count > 0:
                suffix = "s" if count != 1 else ""
                parts.append(f"{count} {label}{suffix}")

        return parts

    def _check_regeneration_required(self):
        if not cint(self.items_generated):
            return

        before = self.get_doc_before_save()
        if not before:
            return

        for fieldname in TECHNICAL_SPEC_FIELDS:
            if self.get(fieldname) != before.get(fieldname):
                self.generation_status = "Regeneration Required"
                return

    @frappe.whitelist()
    def refresh_preview(self):
        if self.docstatus != 1:
            self._handle_pricing_context_changes()
            self._validate_raw_sheet_item()
            self._validate_price_list()
            self.pull_from_raw_sheet_item(force_price_lookup=True)
        self.calculate_area()
        self.update_item_code_preview()
        self.build_technical_summary()
        if flt(self.length_mm) > 0 and flt(self.width_mm) > 0:
            self.calculate_pricing()
        result = {
            "glass_type": self.get("glass_type"),
            "thickness_mm": self.get("thickness_mm"),
            "area_m2": self.get("area_m2"),
            "total_area_m2": self.get("total_area_m2"),
            "raw_sheet_length_mm": self.get("raw_sheet_length_mm"),
            "raw_sheet_width_mm": self.get("raw_sheet_width_mm"),
            "raw_sheet_area_m2": self.get("raw_sheet_area_m2"),
            "raw_selling_rate_per_m2": flt(self.get("raw_selling_rate_per_m2")),
            "price_list": self.get("price_list"),
            "item_code_preview": self.get("item_code_preview"),
            "operation_code_preview": self.get("operation_code_preview"),
            "technical_summary": self.get("technical_summary"),
        }
        # pricing_result() is the single authority that strips internal cost keys for non-cost-viewers.
        result.update(pricing_result(self))
        return result

    @frappe.whitelist()
    def refresh_pricing(self):
        """Fetch prices, rebuild operation pricing rows, recalculate, and save.

        Raw selling is strict: a selling Item Price for the raw sheet item with UOM
        Square Meter is required. There is no fallback to a per-sheet selling price;
        if none is found, this raises a clear validation error instead of saving.
        """
        if self.docstatus == 1 and not cint(self.allow_regeneration):
            frappe.throw("Submitted specifications cannot be repriced unless regeneration is allowed.")

        self._validate_refresh_pricing_prerequisites()
        self.calculate_pricing()
        self._update_status_after_pricing_refresh()
        self.save()

        result = pricing_result(self)
        result["currency"] = get_spec_currency(self)
        result["status"] = self.status
        warnings = collect_pricing_warnings(self)
        if warnings:
            result["warnings"] = warnings

        return result

    @frappe.whitelist()
    def refresh_operation_rates(self):
        """Rebuild operation pricing rows from selected operations, preserving manual overrides."""
        self.calculate_area()
        if flt(self.length_mm) > 0 and flt(self.width_mm) > 0:
            from glass_factory.glass_factory.spec_pricing import calculate_processing_quantities

            calculate_processing_quantities(self)

        build_operation_pricing_rows(self, reset_overrides=False)
        self.calculate_pricing()
        self.save()

        result = pricing_result(self)
        result["currency"] = get_spec_currency(self)
        warnings = collect_pricing_warnings(self)
        if warnings:
            result["warnings"] = warnings
        return result

    @frappe.whitelist()
    def reset_operation_rates_to_settings(self):
        """Clear all manual operation rate overrides and reload from Glass Factory Settings."""
        self.calculate_area()
        if flt(self.length_mm) > 0 and flt(self.width_mm) > 0:
            from glass_factory.glass_factory.spec_pricing import calculate_processing_quantities

            calculate_processing_quantities(self)

        build_operation_pricing_rows(self, reset_overrides=True)
        self.calculate_pricing()
        self.save()

        result = pricing_result(self)
        result["currency"] = get_spec_currency(self)
        return result

    @frappe.whitelist()
    def generate_items(self):
        from glass_factory.glass_factory.authorization import require_doc_permission

        require_doc_permission(self, "write")
        if self.docstatus == 1:
            frappe.throw("Submitted specifications cannot generate items.")

        self._validate_generate_items_prerequisites()
        self.validate()

        if cint(self.items_generated):
            if self.generation_status != "Regeneration Required" and not cint(
                self.allow_regeneration
            ):
                frappe.throw(
                    "Items already generated. Enable regeneration or use Regenerate Items."
                )

        items = generate_items_from_spec(self)

        self.raw_item_code = items["raw_item_code"]
        self.cut_wip_item_code = items["cut_wip_item_code"]
        self.final_item_code = items["final_item_code"]
        self.generated_item = items["final_item_code"]
        self.items_generated = 1
        self.generated_on = now_datetime()
        self.generated_by = frappe.session.user
        self.generation_status = "Generated"
        self.status = "Items Generated"
        self.save()
        sync_design_attachments_to_item(self)

        return {
            "raw_item_code": self.raw_item_code,
            "cut_wip_item_code": self.cut_wip_item_code,
            "final_item_code": self.final_item_code,
            "generated_item": self.generated_item,
            "items_generated": self.items_generated,
            "generation_status": self.generation_status,
            "status": self.status,
        }

    @frappe.whitelist()
    def reset_generated_items(self):
        if not cint(self.items_generated):
            return {
                "items_generated": 0,
                "generation_status": self.generation_status or "Not Generated",
                "status": self.status,
            }

        if spec_is_used_in_transaction(self.name):
            frappe.throw(
                "Cannot reset generated item links because this specification is already used in a transaction."
            )

        self.raw_item_code = None
        self.cut_wip_item_code = None
        self.final_item_code = None
        self.generated_item = None
        self.items_generated = 0
        self.generated_on = None
        self.generated_by = None
        self.generation_status = "Not Generated"
        self.status = "Draft"
        self.save()

        return {
            "raw_item_code": self.raw_item_code,
            "cut_wip_item_code": self.cut_wip_item_code,
            "final_item_code": self.final_item_code,
            "generated_item": self.generated_item,
            "items_generated": self.items_generated,
            "generation_status": self.generation_status,
            "status": self.status,
        }

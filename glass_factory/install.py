import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from glass_factory.glass_factory.glass_stock_entry_types import ensure_glass_stock_entry_types
from glass_factory.glass_factory.settings_validation import (
	DEMO_ALLOWED_GLASS_TYPES,
	require_area_uom,
	resolve_setup_company,
)
from glass_factory.glass_factory.operation_rates import default_operation_rate_rows


GLASS_ROLES = [
	"Glass Sales User",
	"Glass Production Planner",
	"Glass Cutting Operator",
	"Glass Processing Operator",
	"Glass Stock User",
	"Glass Manager",
]


def before_install():
	"""Runs before Frappe registers the app, creates its DocTypes, or marks patches complete.

	A failing prerequisite here leaves the site untouched, so a retry after fixing the cause is a
	normal ``bench install-app`` and never needs ``--force``.
	"""
	validate_install_prerequisites()


def after_install():
	"""Set up the Phase 0 manual glass MVP foundation."""
	from glass_factory.legacy_reference import ensure_legacy_references

	create_phase0_foundation()
	ensure_legacy_references()


def validate_install_prerequisites(company: str | None = None) -> str:
	"""Fail before any Glass Factory setup writes when the site is not ready.

	Returns the operating company that setup will use.
	"""
	if "erpnext" not in set(frappe.get_installed_apps()):
		frappe.throw(
			_(
				"Glass Factory requires ERPNext. Install ERPNext and complete its setup "
				"before installing Glass Factory."
			)
		)
	if not frappe.db.exists("DocType", "Company"):
		frappe.throw(_("Glass Factory requires the Company DocType from ERPNext."))
	operating_company = resolve_setup_company(company)
	require_area_uom()
	if not frappe.db.exists("UOM", "Nos"):
		frappe.throw(_("Glass Factory requires the Nos Unit of Measure from ERPNext."))
	if not frappe.db.exists("Item Group", "All Item Groups"):
		frappe.throw(_("Glass Factory requires the All Item Groups item group from ERPNext."))
	return operating_company


@frappe.whitelist()
def ensure_glass_factory_setup(company: str | None = None):
	"""Re-run essential setup. Safe to call again after a partial install.

	Pass ``company`` to choose the operating company when several exist.
	"""
	frappe.only_for("System Manager")
	operating_company = create_phase0_foundation(company=company)
	return {"message": "Glass Factory setup is ready.", "company": operating_company}


def create_phase0_foundation(company: str | None = None) -> str:
	operating_company = validate_install_prerequisites(company)
	create_roles()
	create_glass_custom_fields()
	seed_standard_permissions()
	create_item_groups()
	abbr = create_warehouses(operating_company)
	seed_glass_factory_settings(abbr, operating_company)
	ensure_glass_stock_entry_types()
	from glass_factory.glass_factory.selling_uom import backfill_area_uom_conversions

	backfill_area_uom_conversions()
	frappe.db.commit()
	return operating_company


def create_roles():
	for role_name in GLASS_ROLES:
		if frappe.db.exists("Role", role_name):
			continue
		role = frappe.new_doc("Role")
		role.role_name = role_name
		role.desk_access = 1
		role.insert(ignore_permissions=True)
	frappe.db.commit()


def seed_standard_permissions():
	permission_matrix = {
		"Quotation": {"Glass Sales User": ["read", "write", "create", "submit", "print", "email"], "Glass Manager": ["read", "write", "create", "submit", "cancel", "amend", "print", "email"]},
		"Sales Order": {"Glass Sales User": ["read", "write", "create", "submit", "print", "email"], "Glass Manager": ["read", "write", "create", "submit", "cancel", "amend", "print", "email"]},
		"Delivery Note": {"Glass Sales User": ["read", "write", "create", "submit", "print", "email"], "Glass Manager": ["read", "write", "create", "submit", "cancel", "amend", "print", "email"]},
		"Sales Invoice": {"Glass Sales User": ["read", "write", "create", "submit", "print", "email"], "Glass Manager": ["read", "write", "create", "submit", "cancel", "amend", "print", "email"]},
		"Stock Entry": {"Glass Stock User": ["read", "write", "create", "submit", "cancel", "amend", "print", "email"], "Glass Manager": ["read", "write", "create", "submit", "cancel", "amend", "print", "email"]},
	}
	for doctype, role_map in permission_matrix.items():
		for role, permissions in role_map.items():
			if not frappe.db.exists("Custom DocPerm", {"parent": doctype, "role": role, "permlevel": 0}):
				frappe.permissions.add_permission(doctype, role, 0)
			for permission in permissions:
				frappe.permissions.update_permission_property(doctype, role, 0, permission, 1)
	sync_ux1b1_stock_posting_permissions()
	frappe.db.commit()


def sync_ux1b1_stock_posting_permissions():
	"""Idempotently grant least-privilege SABB and Glass Processing Job read permissions.

	- ``Serial and Batch Bundle`` (permlevel=0): grant read/write/create/submit/cancel
	  (delete=0) to stock-posting Glass roles only (CUTTING_STOCK_ROLES ∪ PROCESSING_STOCK_ROLES
	  minus System Manager). Preserves all existing standard/custom permissions for non-Glass roles.
	- ``Glass Processing Job`` (permlevel=0): grant read/report-only access to ``Glass Stock User``,
	  matching its ``Cutting Job`` DocPerm posture. Uses standard DocPerm reload when no
	  Custom DocPerm override exists, or updates Custom DocPerm safely when shadowed.
	Never commits inside this helper so callers and patches control the transaction boundary.
	"""
	stock_posting_roles = (
		"Glass Manager",
		"Glass Stock User",
		"Glass Cutting Operator",
		"Glass Processing Operator",
	)
	sabb_doctype = "Serial and Batch Bundle"
	if frappe.db.exists("DocType", sabb_doctype):
		sabb_perms = {
			"read": 1,
			"write": 1,
			"create": 1,
			"submit": 1,
			"cancel": 1,
			"delete": 0,
		}
		for role in stock_posting_roles:
			if not frappe.db.exists("Role", role):
				continue
			existing = frappe.db.get_value(
				"Custom DocPerm",
				{"parent": sabb_doctype, "role": role, "permlevel": 0, "if_owner": 0},
				"name",
			)
			if not existing:
				frappe.permissions.add_permission(sabb_doctype, role, 0)
			for ptype, value in sabb_perms.items():
				frappe.permissions.update_permission_property(sabb_doctype, role, 0, ptype, value)
		frappe.clear_cache(doctype=sabb_doctype)

	# Companion least-privilege Batch select=1 (matching ERPNext's standard Manufacturing/Delivery/Sales User
	# posture) required by erpnext.stock.doctype.batch.batch.get_batch_qty during R1 validation.
	batch_doctype = "Batch"
	if frappe.db.exists("DocType", batch_doctype):
		batch_perms = {
			"select": 1,
			"read": 0,
			"write": 0,
			"create": 0,
			"delete": 0,
		}
		for role in stock_posting_roles:
			if not frappe.db.exists("Role", role):
				continue
			existing_batch = frappe.db.get_value(
				"Custom DocPerm",
				{"parent": batch_doctype, "role": role, "permlevel": 0, "if_owner": 0},
				"name",
			)
			if not existing_batch:
				frappe.permissions.add_permission(batch_doctype, role, 0, ptype="select")
			for ptype, value in batch_perms.items():
				frappe.permissions.update_permission_property(batch_doctype, role, 0, ptype, value)
		frappe.clear_cache(doctype=batch_doctype)

	pj_doctype = "Glass Processing Job"
	if frappe.db.exists("DocType", pj_doctype) and frappe.db.exists("Role", "Glass Stock User"):
		if frappe.db.exists("Custom DocPerm", {"parent": pj_doctype}):
			existing_pj = frappe.db.get_value(
				"Custom DocPerm",
				{"parent": pj_doctype, "role": "Glass Stock User", "permlevel": 0, "if_owner": 0},
				"name",
			)
			if not existing_pj:
				frappe.permissions.add_permission(pj_doctype, "Glass Stock User", 0)
			for ptype, value in (
				("read", 1),
				("report", 1),
				("write", 0),
				("create", 0),
				("submit", 0),
				("cancel", 0),
				("delete", 0),
			):
				frappe.permissions.update_permission_property(pj_doctype, "Glass Stock User", 0, ptype, value)
		else:
			frappe.reload_doc("glass_factory", "doctype", "glass_processing_job")
		frappe.clear_cache(doctype=pj_doctype)


def sync_glass_report_permissions():
	"""Ensure Custom DocPerm overrides never shadow standard Glass report permissions.

	In Frappe, if even one Custom DocPerm row exists for a DocType, standard DocPerm rows
	from the DocType JSON are ignored. Keep report=1 synchronized for authorized roles on
	Glass Factory DocTypes whenever Custom DocPerm rows are present.
	"""
	matrix = {
		"Glass Product Specification": (
			"System Manager",
			"Glass Manager",
			"Glass Production Planner",
			"Glass Sales User",
			"Glass Stock User",
			"Glass Cutting Operator",
			"Glass Processing Operator",
		),
		"Cutting Job": (
			"System Manager",
			"Glass Manager",
			"Glass Production Planner",
			"Glass Cutting Operator",
			"Glass Stock User",
		),
		"Glass Processing Job": (
			"System Manager",
			"Glass Manager",
			"Glass Production Planner",
			"Glass Processing Operator",
			"Glass Stock User",
		),
	}
	for doctype, roles in matrix.items():
		if not frappe.db.exists("DocType", doctype):
			continue
		if not frappe.db.exists("Custom DocPerm", {"parent": doctype}):
			continue
		for role in roles:
			if not frappe.db.exists("Role", role):
				continue
			existing = frappe.db.get_value(
				"Custom DocPerm",
				{"parent": doctype, "role": role, "permlevel": 0},
				"name",
			)
			if existing:
				frappe.db.set_value("Custom DocPerm", existing, "report", 1, update_modified=False)
			else:
				frappe.permissions.add_permission(doctype, role, 0)
				frappe.permissions.update_permission_property(doctype, role, 0, "read", 1)
				frappe.permissions.update_permission_property(doctype, role, 0, "report", 1)
		frappe.clear_cache(doctype=doctype)


def sync_cancelled_job_statuses():
	"""Idempotently normalize operational status='Cancelled' on already-cancelled jobs."""
	for doctype in ("Cutting Job", "Glass Processing Job"):
		if not frappe.db.exists("DocType", doctype):
			continue
		stale = frappe.get_all(
			doctype,
			filters={"docstatus": 2, "status": ["!=", "Cancelled"]},
			pluck="name",
		)
		for name in stale:
			frappe.db.set_value(doctype, name, "status", "Cancelled", update_modified=False)


def create_glass_custom_fields():
	hidden_glass_meta = {"hidden": 1, "read_only": 1, "allow_on_submit": 1}
	quotation_item_glass_fields = [
		{"fieldname": "gf_is_glass_item", "label": "Is Glass Item", "fieldtype": "Check", "insert_after": "item_code", **hidden_glass_meta},
		{"fieldname": "gf_glass_specification", "label": "Glass Specification", "fieldtype": "Data", "insert_after": "gf_is_glass_item", **hidden_glass_meta},
		{"fieldname": "gf_from_glass_specification", "label": "From Glass Specification", "fieldtype": "Check", "insert_after": "gf_glass_specification", **hidden_glass_meta},
		{"fieldname": "gf_raw_sheet_item", "label": "Raw Sheet Item", "fieldtype": "Link", "options": "Item", "insert_after": "gf_from_glass_specification", **hidden_glass_meta},
		{"fieldname": "gf_cut_wip_item", "label": "Cut WIP Item", "fieldtype": "Link", "options": "Item", "insert_after": "gf_raw_sheet_item", **hidden_glass_meta},
		{"fieldname": "gf_final_item", "label": "Final Item", "fieldtype": "Link", "options": "Item", "insert_after": "gf_cut_wip_item", **hidden_glass_meta},
		{"fieldname": "gf_length_mm", "label": "Length (mm)", "fieldtype": "Float", "insert_after": "gf_final_item", **hidden_glass_meta},
		{"fieldname": "gf_width_mm", "label": "Width (mm)", "fieldtype": "Float", "insert_after": "gf_length_mm", **hidden_glass_meta},
		{"fieldname": "gf_thickness_mm", "label": "Thickness (mm)", "fieldtype": "Float", "insert_after": "gf_width_mm", **hidden_glass_meta},
		{"fieldname": "gf_processing_flags", "label": "Processing Flags", "fieldtype": "Data", "insert_after": "gf_thickness_mm", **hidden_glass_meta},
		{"fieldname": "gf_area_m2", "label": "Area (m²)", "fieldtype": "Float", "insert_after": "gf_processing_flags", **hidden_glass_meta},
		{"fieldname": "gf_total_area_m2", "label": "Total Area (m²)", "fieldtype": "Float", "insert_after": "gf_area_m2", **hidden_glass_meta},
		{"fieldname": "gf_selling_rate_per_m2", "label": "Selling Rate per m²", "fieldtype": "Currency", "insert_after": "gf_total_area_m2", **hidden_glass_meta},
		{"fieldname": "gf_calculated_rate_per_m2", "label": "Calculated Rate per m²", "fieldtype": "Currency", "insert_after": "gf_selling_rate_per_m2", **hidden_glass_meta},
		{"fieldname": "gf_manual_selling_rate_per_m2", "label": "Manual Selling Rate per m²", "fieldtype": "Currency", "insert_after": "gf_calculated_rate_per_m2", **hidden_glass_meta},
		{"fieldname": "gf_price_override", "label": "Price Override", "fieldtype": "Check", "insert_after": "gf_manual_selling_rate_per_m2", **hidden_glass_meta},
		{"fieldname": "gf_price_difference_per_m2", "label": "Price Difference per m²", "fieldtype": "Currency", "insert_after": "gf_price_override", **hidden_glass_meta},
		{"fieldname": "gf_rate_per_piece", "label": "Spec Rate per Piece", "fieldtype": "Currency", "insert_after": "gf_price_difference_per_m2", **hidden_glass_meta},
		{"fieldname": "gf_source_row_id", "label": "Source Row ID", "fieldtype": "Data", "insert_after": "gf_rate_per_piece", **hidden_glass_meta},
		{"fieldname": "gf_technical_summary", "label": "Technical Summary", "fieldtype": "Small Text", "insert_after": "gf_source_row_id", **hidden_glass_meta},
		{"fieldname": "gf_design_attachment_summary", "label": "Design Attachment Summary", "fieldtype": "Small Text", "insert_after": "gf_technical_summary", **hidden_glass_meta},
		{"fieldname": "gf_transaction_rate_overridden", "label": "Transaction Rate Overridden", "fieldtype": "Check", "insert_after": "gf_design_attachment_summary", **hidden_glass_meta},
	]
	common_selling_fields = [
		{"fieldname": "gf_is_glass_item", "label": "Is Glass Item", "fieldtype": "Check", "insert_after": "item_code", "read_only": 1},
		{"fieldname": "gf_glass_specification", "label": "Glass Specification", "fieldtype": "Data", "insert_after": "gf_is_glass_item", "read_only": 1},
		{"fieldname": "gf_from_glass_specification", "label": "From Glass Specification", "fieldtype": "Check", "insert_after": "gf_glass_specification", "read_only": 1},
		{"fieldname": "gf_raw_sheet_item", "label": "Raw Sheet Item", "fieldtype": "Link", "options": "Item", "insert_after": "gf_from_glass_specification", "read_only": 1},
		{"fieldname": "gf_cut_wip_item", "label": "Cut WIP Item", "fieldtype": "Link", "options": "Item", "read_only": 1, "insert_after": "gf_raw_sheet_item"},
		{"fieldname": "gf_final_item", "label": "Final Item", "fieldtype": "Link", "options": "Item", "read_only": 1, "insert_after": "gf_cut_wip_item"},
		{"fieldname": "gf_length_mm", "label": "Length (mm)", "fieldtype": "Float", "read_only": 1, "insert_after": "gf_final_item"},
		{"fieldname": "gf_width_mm", "label": "Width (mm)", "fieldtype": "Float", "read_only": 1, "insert_after": "gf_length_mm"},
		{"fieldname": "gf_thickness_mm", "label": "Thickness (mm)", "fieldtype": "Float", "read_only": 1, "insert_after": "gf_width_mm"},
		{"fieldname": "gf_processing_flags", "label": "Processing Flags", "fieldtype": "Data", "read_only": 1, "insert_after": "gf_thickness_mm"},
		{"fieldname": "gf_area_m2", "label": "Area (m²)", "fieldtype": "Float", "read_only": 1, "insert_after": "gf_processing_flags"},
		{"fieldname": "gf_total_area_m2", "label": "Total Area (m²)", "fieldtype": "Float", "read_only": 1, "insert_after": "gf_area_m2"},
		{"fieldname": "gf_selling_rate_per_m2", "label": "Selling Rate per m²", "fieldtype": "Currency", "read_only": 1, "insert_after": "gf_total_area_m2"},
		{"fieldname": "gf_calculated_rate_per_m2", "label": "Calculated Rate per m²", "fieldtype": "Currency", "read_only": 1, "insert_after": "gf_selling_rate_per_m2"},
		{"fieldname": "gf_manual_selling_rate_per_m2", "label": "Manual Selling Rate per m²", "fieldtype": "Currency", "read_only": 1, "insert_after": "gf_calculated_rate_per_m2"},
		{"fieldname": "gf_price_override", "label": "Price Override", "fieldtype": "Check", "read_only": 1, "insert_after": "gf_manual_selling_rate_per_m2"},
		{"fieldname": "gf_price_difference_per_m2", "label": "Price Difference per m²", "fieldtype": "Currency", "read_only": 1, "insert_after": "gf_price_override"},
		{"fieldname": "gf_rate_per_piece", "label": "Spec Rate per Piece", "fieldtype": "Currency", "read_only": 1, "insert_after": "gf_price_difference_per_m2"},
		{"fieldname": "gf_source_row_id", "label": "Source Row ID", "fieldtype": "Data", "read_only": 1, "insert_after": "gf_rate_per_piece"},
		{"fieldname": "gf_technical_summary", "label": "Technical Summary", "fieldtype": "Small Text", "read_only": 1, "insert_after": "gf_source_row_id"},
		{"fieldname": "gf_design_attachment_summary", "label": "Design Attachment Summary", "fieldtype": "Small Text", "read_only": 1, "insert_after": "gf_technical_summary"},
		{"fieldname": "gf_transaction_rate_overridden", "label": "Transaction Rate Overridden", "fieldtype": "Check", "read_only": 1, "insert_after": "gf_design_attachment_summary"},
	]

	custom_fields = {
		"Item": [
			{
				"fieldname": "gf_glass_section",
				"fieldtype": "Section Break",
				"label": "Glass",
				"insert_after": "item_group",
				"collapsible": 1,
			},
			{
				"fieldname": "gf_glass_item_role",
				"label": "Glass Item Role",
				"fieldtype": "Select",
				"options": "\nRaw Sheet\nCut WIP\nFinal\nRemnant\nScrap",
				"insert_after": "gf_glass_section",
				"description": "Set for glass stock items. Dimensions are auto-filled from the GLS-* item code.",
			},
			{
				"fieldname": "gf_base_glass_type",
				"label": "Glass Type",
				"fieldtype": "Data",
				"insert_after": "gf_glass_item_role",
				"read_only": 1,
				"description": "Allowed glass types are configured in Glass Factory Settings.",
			},
			{
				"fieldname": "gf_thickness_mm",
				"label": "Thickness (mm)",
				"fieldtype": "Float",
				"insert_after": "gf_base_glass_type",
				"read_only": 1,
			},
			{
				"fieldname": "gf_length_mm",
				"label": "Length (mm)",
				"fieldtype": "Float",
				"insert_after": "gf_thickness_mm",
				"read_only": 1,
			},
			{
				"fieldname": "gf_width_mm",
				"label": "Width (mm)",
				"fieldtype": "Float",
				"insert_after": "gf_length_mm",
				"read_only": 1,
			},
			{
				"fieldname": "gf_sheet_area_m2",
				"label": "Sheet Area (m²)",
				"fieldtype": "Float",
				"precision": "6",
				"insert_after": "gf_width_mm",
				"read_only": 1,
				"description": "Raw sheet area in square meters (Length × Width / 1,000,000). Used as the basis for the Square Meter UOM conversion.",
			},
			{
				"fieldname": "custom_glass_product_specification",
				"label": "Glass Product Specification",
				"fieldtype": "Link",
				"options": "Glass Product Specification",
				"insert_after": "gf_sheet_area_m2",
				"read_only": 1,
				"description": "Linked specification whose design files are carried on this item.",
			},
		],
		"Quotation": _glass_piece_parent_fields(),
		"Sales Order": _glass_piece_parent_fields() + _sales_order_payment_policy_fields(),
		"Customer": _customer_payment_policy_fields(),
		"Quotation Item": quotation_item_glass_fields,
		"Sales Order Item": common_selling_fields + _sales_order_item_production_tracking_fields(),
		"Delivery Note Item": [
			{"fieldname": "gf_is_glass_item", "label": "Is Glass Item", "fieldtype": "Check", "insert_after": "item_code"},
			{"fieldname": "gf_sales_order_item", "label": "Sales Order Item Row", "fieldtype": "Data", "read_only": 1, "insert_after": "gf_is_glass_item"},
			{"fieldname": "gf_glass_specification", "label": "Glass Specification", "fieldtype": "Data", "read_only": 1, "insert_after": "gf_sales_order_item"},
			{"fieldname": "gf_from_glass_specification", "label": "From Glass Specification", "fieldtype": "Check", "read_only": 1, "insert_after": "gf_glass_specification"},
			{"fieldname": "gf_cutting_job", "label": "Cutting Job", "fieldtype": "Link", "options": "Cutting Job", "read_only": 1, "insert_after": "gf_from_glass_specification"},
			{"fieldname": "gf_processing_job", "label": "Glass Processing Job", "fieldtype": "Link", "options": "Glass Processing Job", "read_only": 1, "insert_after": "gf_cutting_job"},
			{"fieldname": "gf_technical_summary", "label": "Technical Summary", "fieldtype": "Small Text", "read_only": 1, "insert_after": "gf_processing_job"},
		],
		"Stock Entry": [
			{"fieldname": "gf_cutting_job", "label": "Cutting Job", "fieldtype": "Link", "options": "Cutting Job", "insert_after": "remarks", "allow_on_submit": 1},
			{"fieldname": "gf_processing_job", "label": "Glass Processing Job", "fieldtype": "Link", "options": "Glass Processing Job", "insert_after": "gf_cutting_job", "allow_on_submit": 1},
			{"fieldname": "gf_glass_stock_flow", "label": "Glass Stock Flow", "fieldtype": "Select", "options": "\nRaw to Cut WIP\nCut WIP to Final\nRemnant/Scrap", "insert_after": "gf_processing_job"},
			{"fieldname": "gf_created_by_glass_factory", "label": "Created by Glass Factory", "fieldtype": "Check", "insert_after": "gf_glass_stock_flow"},
		],
		"Stock Entry Detail": [
			{"fieldname": "gf_cutting_job", "label": "Cutting Job", "fieldtype": "Link", "options": "Cutting Job", "insert_after": "item_code", "read_only": 1},
			{"fieldname": "gf_sales_order", "label": "Sales Order", "fieldtype": "Link", "options": "Sales Order", "insert_after": "gf_cutting_job"},
			{"fieldname": "gf_sales_order_item", "label": "Sales Order Item Row", "fieldtype": "Data", "insert_after": "gf_sales_order"},
			{"fieldname": "gf_glass_specification", "label": "Glass Specification", "fieldtype": "Data", "insert_after": "gf_sales_order_item"},
			{"fieldname": "gf_from_glass_specification", "label": "From Glass Specification", "fieldtype": "Check", "read_only": 1, "insert_after": "gf_glass_specification"},
			{"fieldname": "gf_technical_summary", "label": "Technical Summary", "fieldtype": "Small Text", "read_only": 1, "insert_after": "gf_from_glass_specification"},
			{"fieldname": "gf_source_item_role", "label": "Source Item Role", "fieldtype": "Select", "options": "\nRaw Sheet\nCut WIP\nFinal\nRemnant\nScrap", "insert_after": "gf_technical_summary"},
			{"fieldname": "gf_processing_cost", "label": "Glass Processing Cost", "fieldtype": "Currency", "options": "Company:company:default_currency", "read_only": 1, "no_copy": 1, "insert_after": "gf_source_item_role", "description": "Internal processing cost of this row's Sales Order line, added to its valuation."},
		],
		"Batch": [
			{"fieldname": "gf_glass_section", "fieldtype": "Section Break", "label": "Glass", "insert_after": "item", "collapsible": 1},
			{"fieldname": "gf_cutting_job", "label": "Source Cutting Job", "fieldtype": "Link", "options": "Cutting Job", "insert_after": "gf_glass_section"},
			{"fieldname": "gf_length_mm", "label": "Length (mm)", "fieldtype": "Float", "insert_after": "gf_cutting_job"},
			{"fieldname": "gf_width_mm", "label": "Width (mm)", "fieldtype": "Float", "insert_after": "gf_length_mm"},
			{"fieldname": "gf_area_m2", "label": "Area (m²)", "fieldtype": "Float", "insert_after": "gf_width_mm", "read_only": 1},
		],
	}

	create_custom_fields(custom_fields, ignore_validate=True)
	frappe.db.commit()


def _glass_piece_parent_fields():
	return [
		{"fieldname": "gf_glass_section", "fieldtype": "Section Break", "label": "Glass Pieces", "insert_after": "items", "hidden": 1},
		{
			"fieldname": "glass_pieces",
			"fieldtype": "Table",
			"label": "Glass Pieces",
			"options": "Quotation Glass Piece",
			"insert_after": "gf_glass_section",
			"hidden": 1,
		},
	]


def _customer_payment_policy_fields():
	return [
		{
			"fieldname": "gf_payment_policy_section",
			"fieldtype": "Section Break",
			"label": "Glass Factory Payment Policy",
			"insert_after": "payment_terms",
			"collapsible": 1,
		},
		{
			"fieldname": "gf_payment_policy",
			"label": "Payment Policy",
			"fieldtype": "Select",
			"options": "Inherit Global Settings\nCustom\nApproved Credit",
			"default": "Inherit Global Settings",
			"insert_after": "gf_payment_policy_section",
			"description": "Controls how Glass Factory payment gates apply to this customer. Only authorized management or finance roles may change this policy.",
		},
		{
			"fieldname": "gf_production_payment_percent",
			"label": "Production Payment (%)",
			"fieldtype": "Percent",
			"insert_after": "gf_payment_policy",
			"depends_on": "eval:doc.gf_payment_policy == 'Custom'",
			"description": "Minimum percentage of the Sales Order payable total required before cutting begins (0 to 100).",
		},
		{
			"fieldname": "gf_column_break_payment_policy",
			"fieldtype": "Column Break",
			"insert_after": "gf_production_payment_percent",
		},
		{
			"fieldname": "gf_delivery_payment_percent",
			"label": "Delivery Payment (%)",
			"fieldtype": "Percent",
			"insert_after": "gf_column_break_payment_policy",
			"depends_on": "eval:doc.gf_payment_policy == 'Custom'",
			"description": "Minimum percentage of the Sales Order payable total required before delivery (0 to 100).",
		},
		{
			"fieldname": "gf_allow_credit_delivery_exemption",
			"label": "Allow Delivery Under Approved Credit",
			"fieldtype": "Check",
			"default": "0",
			"insert_after": "gf_delivery_payment_percent",
			"depends_on": "eval:doc.gf_payment_policy == 'Approved Credit'",
			"description": "Explicitly authorize delivery without 100% prepayment for an Approved Credit customer (standard ERPNext credit limits still apply). Leave unchecked to require full payment before delivery.",
		},
	]


def _sales_order_payment_policy_fields():
	return [
		{
			"fieldname": "gf_payment_policy_section",
			"fieldtype": "Section Break",
			"label": "Glass Factory Payment Policy",
			"insert_after": "payment_terms_template",
			"collapsible": 1,
		},
		{
			"fieldname": "gf_payment_controls_applicable",
			"label": "Payment Controls Applicable",
			"fieldtype": "Check",
			"default": "0",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "gf_payment_policy_section",
		},
		{
			"fieldname": "gf_payment_policy_source",
			"label": "Payment Policy Source",
			"fieldtype": "Data",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "gf_payment_controls_applicable",
		},
		{
			"fieldname": "gf_credit_exemption",
			"label": "Approved Credit Exemption",
			"fieldtype": "Check",
			"default": "0",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "gf_payment_policy_source",
		},
		{
			"fieldname": "gf_column_break_so_payment_policy",
			"fieldtype": "Column Break",
			"insert_after": "gf_credit_exemption",
		},
		{
			"fieldname": "gf_production_payment_percent",
			"label": "Required Production Payment (%)",
			"fieldtype": "Percent",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "gf_column_break_so_payment_policy",
		},
		{
			"fieldname": "gf_delivery_payment_percent",
			"label": "Required Delivery Payment (%)",
			"fieldtype": "Percent",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "gf_production_payment_percent",
		},
		{
			"fieldname": "gf_credit_delivery_exemption",
			"label": "Credit Delivery Exemption",
			"fieldtype": "Check",
			"default": "0",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "gf_delivery_payment_percent",
		},
		{
			"fieldname": "gf_payment_policy_snapshotted",
			"label": "Payment Policy Snapshotted",
			"fieldtype": "Check",
			"default": "0",
			"read_only": 1,
			"hidden": 1,
			"no_copy": 1,
			"insert_after": "gf_credit_delivery_exemption",
		},
	]


def _sales_order_item_production_tracking_fields():
	"""Operational manufacturing tracking fields on Sales Order Item that must never be copied."""
	return [
		{"fieldname": "gf_cutting_job", "label": "Cutting Job", "fieldtype": "Link", "options": "Cutting Job", "read_only": 1, "no_copy": 1, "insert_after": "gf_transaction_rate_overridden"},
		{"fieldname": "gf_processing_job", "label": "Glass Processing Job", "fieldtype": "Link", "options": "Glass Processing Job", "read_only": 1, "no_copy": 1, "insert_after": "gf_cutting_job"},
		{"fieldname": "gf_cut_qty", "label": "Cut Qty", "fieldtype": "Float", "read_only": 1, "no_copy": 1, "insert_after": "gf_processing_job"},
		{"fieldname": "gf_processed_qty", "label": "Processed Qty", "fieldtype": "Float", "read_only": 1, "no_copy": 1, "insert_after": "gf_cut_qty"},
		{"fieldname": "gf_delivered_qty", "label": "Glass Delivered Qty", "fieldtype": "Float", "read_only": 1, "no_copy": 1, "insert_after": "gf_processed_qty"},
	]


def sync_sales_order_item_production_field_hygiene():
	"""Idempotently set no_copy=1 on Sales Order Item operational production tracking fields."""
	create_custom_fields(
		{"Sales Order Item": _sales_order_item_production_tracking_fields()},
		update=True,
		ignore_validate=True,
	)
	frappe.clear_cache(doctype="Sales Order Item")
	frappe.clear_cache(doctype="Sales Order")


def create_payment_control_custom_fields():
	"""Idempotently install Customer and Sales Order payment-control custom fields."""
	create_custom_fields(
		{
			"Customer": _customer_payment_policy_fields(),
			"Sales Order": _sales_order_payment_policy_fields(),
		},
		ignore_validate=True,
	)


def create_item_groups():
	for group_name in ("Glass Raw", "Glass Cut WIP", "Glass Final", "Glass Remnants", "Glass Scrap"):
		if frappe.db.exists("Item Group", group_name):
			continue
		group = frappe.new_doc("Item Group")
		group.item_group_name = group_name
		group.parent_item_group = "All Item Groups"
		group.is_group = 0
		group.insert(ignore_permissions=True)
	frappe.db.commit()


GLASS_WAREHOUSE_NAMES = ("Glass Raw Stock", "Glass Cut WIP", "Glass Final Goods", "Glass Remnants", "Glass Scrap")


def create_warehouses(company: str | None = None):
	"""Create the five glass warehouses for the operating company and return its abbreviation.

	A warehouse that already exists must belong to that company. It is never silently reused
	for another one.
	"""
	company = resolve_setup_company(company)
	abbr = frappe.get_value("Company", company, "abbr") or company[:4].upper()
	for wh_name in GLASS_WAREHOUSE_NAMES:
		full_name = f"{wh_name} - {abbr}"
		if frappe.db.exists("Warehouse", full_name):
			_assert_warehouse_company(full_name, company)
			continue
		wh = frappe.new_doc("Warehouse")
		wh.warehouse_name = wh_name
		wh.company = company
		wh.insert(ignore_permissions=True)
	frappe.db.commit()
	return abbr


def _assert_warehouse_company(warehouse: str, company: str) -> None:
	owner = frappe.db.get_value("Warehouse", warehouse, "company")
	if owner != company:
		frappe.throw(
			_("Warehouse {0} belongs to company {1}, not the operating company {2}.").format(
				warehouse, owner, company
			)
		)


def seed_glass_factory_settings(abbr, company: str | None = None):
	company = resolve_setup_company(company)
	settings = frappe.get_single("Glass Factory Settings")
	first_seed = not settings.raw_warehouse
	if settings.meta.has_field("company"):
		if settings.company and settings.company != company:
			frappe.throw(
				_(
					"Glass Factory is already set up for company {0}. This deployment is single-company, "
					"so it cannot also be set up for {1}."
				).format(settings.company, company)
			)
		settings.company = company
	defaults = {
		"raw_warehouse": f"Glass Raw Stock - {abbr}",
		"cut_wip_warehouse": f"Glass Cut WIP - {abbr}",
		"final_goods_warehouse": f"Glass Final Goods - {abbr}",
		"remnants_warehouse": f"Glass Remnants - {abbr}",
		"scrap_warehouse": f"Glass Scrap - {abbr}",
	}
	for fieldname, default in defaults.items():
		existing = settings.get(fieldname)
		if existing:
			# Reuse a saved warehouse only when it belongs to the operating company.
			if frappe.db.exists("Warehouse", existing):
				_assert_warehouse_company(existing, company)
		else:
			settings.set(fieldname, default)
	settings.default_uom = settings.default_uom or "Nos"
	if settings.meta.has_field("default_item_group"):
		settings.default_item_group = settings.default_item_group or "All Item Groups"
	settings.raw_item_group = settings.raw_item_group or "Glass Raw"
	settings.cut_wip_item_group = settings.cut_wip_item_group or "Glass Cut WIP"
	settings.final_item_group = settings.final_item_group or "Glass Final"
	settings.remnant_item_group = settings.remnant_item_group or "Glass Remnants"
	settings.scrap_item_group = settings.scrap_item_group or "Glass Scrap"
	settings.scrap_item = settings.scrap_item or _ensure_scrap_item()
	if hasattr(settings, "allowed_glass_types") and not settings.allowed_glass_types:
		settings.allowed_glass_types = DEMO_ALLOWED_GLASS_TYPES
	settings.min_remnant_area_m2 = settings.min_remnant_area_m2 or 0.1
	settings.min_remnant_side_mm = settings.min_remnant_side_mm or 100
	settings.min_chargeable_area_m2 = settings.min_chargeable_area_m2 or 0.05
	if first_seed:
		settings.enable_cop = 0
	ensure_default_operation_rates(settings, company)
	settings.save(ignore_permissions=True)
	frappe.db.commit()


def ensure_default_operation_rates(settings, company: str | None = None):
	"""Seed flexible operation rates, in the operating company's currency, when the table is empty."""
	if settings.get("operation_rates"):
		return

	currency = _get_default_company_currency(company)
	for row in default_operation_rate_rows(currency):
		settings.append("operation_rates", row)


def _get_default_company_currency(company: str | None = None) -> str:
	company = resolve_setup_company(company)
	return frappe.get_cached_value("Company", company, "default_currency") or "USD"


def _ensure_scrap_item():
	item_code = "Glass Scrap"
	if frappe.db.exists("Item", item_code):
		return item_code
	item = frappe.new_doc("Item")
	item.item_code = item_code
	item.item_name = item_code
	item.item_group = "Glass Scrap" if frappe.db.exists("Item Group", "Glass Scrap") else "All Item Groups"
	item.stock_uom = require_area_uom()
	item.is_stock_item = 1
	item.is_sales_item = 0
	item.is_purchase_item = 0
	item.gf_glass_item_role = "Scrap"
	item.insert(ignore_permissions=True)
	return item_code

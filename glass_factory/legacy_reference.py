"""Schema-only setup. No runtime dependency on columns on unmigrated sites."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_field
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

FIELD = "gf_legacy_reference"
TARGETS = {"Item": "item_name", "Customer": "customer_name", "Supplier": "supplier_name"}


def ensure_legacy_references():
	for dt, anchor in TARGETS.items():
		meta = frappe.get_meta(dt, cached=False)
		field = meta.get_field(FIELD)
		if not field:
			if frappe.db.has_column(dt, FIELD):
				frappe.throw(f"Review orphaned {dt}.{FIELD} before migration")
			create_custom_field(
				dt,
				dict(
					fieldname=FIELD,
					label="Legacy Reference",
					fieldtype="Data",
					insert_after=anchor,
					unique=1,
					reqd=0,
					in_standard_filter=1,
					no_copy=1,
				),
			)
			meta = frappe.get_meta(dt, cached=False)
			field = meta.get_field(FIELD)
		if (
			not field
			or field.fieldtype != "Data"
			or field.reqd
			or not field.unique
			or not field.in_standard_filter
			or field.default
			or field.hidden
		):
			frappe.throw(f"Review incompatible {dt}.{FIELD} customization")
		if not frappe.db.get_column_index("tab" + dt, FIELD, unique=True):
			frappe.db.updatedb(dt)
			if not frappe.db.get_column_index("tab" + dt, FIELD, unique=True):
				frappe.throw(f"Missing unique index on {dt}.{FIELD}")
		if FIELD in meta.get_search_fields():
			continue
		value = ", ".join(filter(None, [meta.search_fields, FIELD]))
		setter = frappe.db.get_value(
			"Property Setter", {"doc_type": dt, "property": "search_fields", "doctype_or_field": "DocType"}
		)
		if setter:
			doc = frappe.get_doc("Property Setter", setter)
			doc.value = value
			doc.save()
		else:
			make_property_setter(dt, None, "search_fields", value, "Data", for_doctype=True)
		frappe.clear_cache(doctype=dt)

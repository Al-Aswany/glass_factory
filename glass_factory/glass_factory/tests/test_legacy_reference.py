"""Run on a schema-migrated test site with ERPNext setup complete."""

from uuid import uuid4

import frappe
from frappe.desk.search import search_widget
from frappe.tests import IntegrationTestCase

from glass_factory.legacy_reference import FIELD, TARGETS, ensure_legacy_references


class TestLegacyReference(IntegrationTestCase):
	def test_legacy_reference(self):
		previous = {dt: frappe.get_meta(dt).get_search_fields() for dt in TARGETS}
		ensure_legacy_references()
		ensure_legacy_references()
		suffix = uuid4().hex[:9]
		token = "000Ab" + suffix
		for dt, anchor in TARGETS.items():
			meta = frappe.get_meta(dt)
			self.assertTrue(set(previous[dt]) <= set(meta.get_search_fields()))
			self.assertEqual(meta.get_search_fields().count(FIELD), 1)
			self.assertTrue(meta.get_field(FIELD).in_standard_filter)
			self.assertEqual(meta.get_field(FIELD).fieldtype, "Data")
			self.assertFalse(meta.get_field(FIELD).reqd)
			self.assertTrue(frappe.db.get_column_index("tab" + dt, FIELD, unique=True))
			for i, value in enumerate([None, "", "   ", token, token.lower(), token + " ", token]):
				name = f"TestLegacy-{suffix}-{i}"
				doc = frappe.new_doc(dt)
				doc.update({anchor: name, FIELD: value})
				if dt == "Item":
					doc.update(dict(item_code=name, item_group="Glass Raw", stock_uom="Nos", is_stock_item=0))
				else:
					doc.set(dt.lower() + "_type", "Company")
				if i >= 4:
					frappe.db.savepoint("duplicate_ref")
					with self.assertRaises(frappe.UniqueValidationError):
						doc.insert()
					frappe.db.rollback(save_point="duplicate_ref")
					continue
				doc.insert()
				self.assertEqual(frappe.db.get_value(dt, doc.name, FIELD), value if i == 3 else None)
				if i == 3:
					self.assertIn(doc.name, [row[0] for row in search_widget(dt, token)])
					self.assertEqual(frappe.get_list(dt, filters={FIELD: token}, pluck="name"), [doc.name])

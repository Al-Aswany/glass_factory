"""Ensure Sales Order Item operational production tracking fields have no_copy=1.

Idempotent post-model-sync patch for OPT-2.5.1. Preserves all commercial specification
fields and never modifies existing Sales Order records or historical production links.
"""

from __future__ import annotations

from glass_factory.install import sync_sales_order_item_production_field_hygiene


def execute():
	sync_sales_order_item_production_field_hygiene()

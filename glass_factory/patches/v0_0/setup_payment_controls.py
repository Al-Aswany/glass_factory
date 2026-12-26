"""Install Customer and Sales Order custom fields for Payment Controls (Milestone 2C).

Idempotent post-model-sync patch. Keeps payment enforcement disabled by default on
existing sites and does not modify existing Customer payment policies or historical orders.
"""

from __future__ import annotations

from glass_factory.install import create_payment_control_custom_fields


def execute():
	create_payment_control_custom_fields()

"""Idempotently grant least-privilege SABB and Glass Processing Job read permissions."""

from __future__ import annotations

from glass_factory.install import sync_ux1b1_stock_posting_permissions


def execute():
	sync_ux1b1_stock_posting_permissions()

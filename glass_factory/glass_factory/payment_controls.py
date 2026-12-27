"""Payment controls, customer payment policies, and audited manager overrides (Milestone 2C).

Responsibilities are separated cleanly into:
1. Configuration & authorization helpers.
2. Customer payment policy validation & resolution.
3. Sales Order policy snapshotting (with amendment & historical-order safety).
4. Authoritative ERPNext payment calculation (Advance Payment Ledger Entry + Payment Ledger Entry).
5. Enforcement gates for Cutting Job, Cutting Repack #1 Stock Entry, Delivery Note, and
   stock-updating Sales Invoice.
6. Transactional Glass Payment Override validation, locking, and consumption.
7. Permission-safe API endpoints for Sales Order, Cutting Job, and Delivery Note UX.
"""

from __future__ import annotations

import math
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, fmt_money, now_datetime

from erpnext.setup.utils import get_exchange_rate

from glass_factory.glass_factory.authorization import require_doc_permission
from glass_factory.glass_factory.glass_stock_entry_types import (
	GLASS_CUTTING_REPACK_STOCK_ENTRY_TYPE,
	GLASS_PROCESSING_REPACK_STOCK_ENTRY_TYPE,
)
from glass_factory.glass_factory.item_resolver import item_role
from glass_factory.glass_factory.spec_production import sales_order_has_glass_production_items

SETTINGS_DOCTYPE = "Glass Factory Settings"

POLICY_INHERIT = "Inherit Global Settings"
POLICY_CUSTOM = "Custom"
POLICY_APPROVED_CREDIT = "Approved Credit"
VALID_CUSTOMER_POLICIES = (POLICY_INHERIT, POLICY_CUSTOM, POLICY_APPROVED_CREDIT)

STAGE_PRODUCTION = "Production"
STAGE_DELIVERY = "Delivery"

VALID_STAGE_DOCTYPES: dict[str, tuple[str, ...]] = {
	STAGE_PRODUCTION: ("Cutting Job",),
	STAGE_DELIVERY: ("Delivery Note", "Sales Invoice"),
}

CUSTOMER_POLICY_FIELDS = (
	"gf_payment_policy",
	"gf_production_payment_percent",
	"gf_delivery_payment_percent",
	"gf_allow_credit_delivery_exemption",
)

CUSTOMER_POLICY_MANAGER_ROLES = frozenset({"System Manager", "Accounts Manager", "Glass Manager"})

FINANCIAL_VISIBILITY_ROLES = frozenset({
	"System Manager",
	"Glass Manager",
	"Accounts Manager",
	"Accounts User",
	"Sales Manager",
	"Sales User",
	"Glass Sales User",
})

PAYMENT_VOUCHER_TYPES = ("Payment Entry", "Journal Entry")

# Journal Entry voucher types that can carry genuine customer cash/bank collections.
# All other types (Write Off Entry, Exchange Gain Or Loss, Exchange Rate Revaluation,
# Opening Entry, Credit Note, Debit Note, etc.) are explicitly excluded even if a Cash
# or Bank account happens to appear in the journal.
ELIGIBLE_JE_VOUCHER_TYPES = frozenset({
	"Bank Entry",
	"Cash Entry",
	"Credit Card Entry",
	"Journal Entry",
})

EXCLUDED_JE_VOUCHER_TYPES = frozenset({
	"Write Off Entry",
	"Exchange Gain Or Loss",
	"Exchange Rate Revaluation",
	"Opening Entry",
	"Credit Note",
	"Debit Note",
	"Depreciation Entry",
	"Asset Disposal",
	"Periodic Accounting Entry",
	"Deferred Revenue",
	"Deferred Expense",
	"Contra Entry",
	"Excise Entry",
	"Inter Company Journal Entry",
})


# ---------------------------------------------------------------------------
# 1. Configuration & Authorization Helpers
# ---------------------------------------------------------------------------


def get_payment_control_settings() -> frappe._dict:
	"""Return global Payment Controls settings with pre-migration safety."""
	defaults = frappe._dict(
		enable_payment_controls=0,
		minimum_production_payment_percent=0.0,
		minimum_delivery_payment_percent=0.0,
		allow_payment_overrides=0,
		payment_override_role="",
	)
	if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		return defaults

	meta = frappe.get_meta(SETTINGS_DOCTYPE)
	if not meta.has_field("enable_payment_controls"):
		return defaults

	settings = frappe.get_single(SETTINGS_DOCTYPE)
	return frappe._dict(
		enable_payment_controls=cint(settings.get("enable_payment_controls")),
		minimum_production_payment_percent=flt(settings.get("minimum_production_payment_percent")),
		minimum_delivery_payment_percent=flt(settings.get("minimum_delivery_payment_percent")),
		allow_payment_overrides=cint(settings.get("allow_payment_overrides")),
		payment_override_role=(settings.get("payment_override_role") or "").strip(),
	)


def _user_roles(user: str | None = None) -> set[str]:
	target_user = user or frappe.session.user
	if target_user == "Administrator":
		return {"Administrator", "System Manager"}
	return set(frappe.get_roles(target_user))


def can_manage_customer_payment_policy(user: str | None = None) -> bool:
	"""True if user is authorized to change Customer payment policy fields."""
	target_user = user or frappe.session.user
	if target_user == "Administrator":
		return True
	roles = _user_roles(target_user)
	allowed = set(CUSTOMER_POLICY_MANAGER_ROLES)
	settings = get_payment_control_settings()
	if settings.payment_override_role:
		allowed.add(settings.payment_override_role)
	return bool(roles.intersection(allowed))


def can_approve_payment_override(settings: frappe._dict | None = None, user: str | None = None) -> bool:
	"""True if user holds the configured payment override role (or System Manager/Administrator)."""
	cfg = settings or get_payment_control_settings()
	if not cint(cfg.get("enable_payment_controls")) or not cint(cfg.get("allow_payment_overrides")):
		return False
	override_role = (cfg.get("payment_override_role") or "").strip()
	if not override_role or not frappe.db.exists("Role", override_role):
		return False
	if cint(frappe.db.get_value("Role", override_role, "disabled")):
		return False

	target_user = user or frappe.session.user
	if target_user == "Administrator":
		return True
	roles = _user_roles(target_user)
	return "System Manager" in roles or override_role in roles


def assert_override_approver(settings: frappe._dict | None = None) -> None:
	"""Enforce server-side manager authorization for approving/cancelling overrides."""
	cfg = settings or get_payment_control_settings()
	override_role = (cfg.get("payment_override_role") or "").strip()
	if not override_role:
		frappe.throw(
			_("Payment Override Role is not configured in Glass Factory Settings."),
			frappe.PermissionError,
		)
	if not can_approve_payment_override(cfg):
		frappe.throw(
			_("Only users with role {0} (or System Manager) may approve or cancel payment overrides.").format(
				frappe.bold(override_role)
			),
			frappe.PermissionError,
		)


def can_view_payment_financials(user: str | None = None) -> bool:
	"""True if user is permitted to view monetary totals, paid amounts, and shortfalls."""
	target_user = user or frappe.session.user
	if target_user == "Administrator":
		return True
	return bool(_user_roles(target_user).intersection(FINANCIAL_VISIBILITY_ROLES))


def _parse_percent(raw_value, label: str, *, allow_empty: bool = False) -> float | None:
	if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
		if allow_empty:
			return None
		frappe.throw(_("{0} is required.").format(label))
	if isinstance(raw_value, bool):
		frappe.throw(_("{0} must be a finite percentage between 0 and 100.").format(label))
	try:
		value = float(raw_value)
	except (TypeError, ValueError):
		frappe.throw(_("{0} ({1}) must be a valid percentage between 0 and 100.").format(label, raw_value))
	if not math.isfinite(value) or value < 0 or value > 100:
		frappe.throw(_("{0} must be between 0 and 100.").format(label))
	return value


# ---------------------------------------------------------------------------
# 2. Customer Payment Policy Validation & Resolution
# ---------------------------------------------------------------------------


def _customer_policy_changed(doc) -> bool:
	"""Return True if Customer payment policy fields were changed or set to non-default on insert."""
	policy = (doc.get("gf_payment_policy") or POLICY_INHERIT).strip() or POLICY_INHERIT
	if doc.is_new() or not doc.name or not frappe.db.exists("Customer", doc.name):
		if policy != POLICY_INHERIT:
			return True
		if cint(doc.get("gf_allow_credit_delivery_exemption")):
			return True
		if flt(doc.get("gf_production_payment_percent")) != 0 or flt(doc.get("gf_delivery_payment_percent")) != 0:
			return True
		return False

	before = doc.get_doc_before_save()
	if before is None:
		before = frappe.db.get_value("Customer", doc.name, CUSTOMER_POLICY_FIELDS, as_dict=True) or {}

	old_policy = (before.get("gf_payment_policy") or POLICY_INHERIT).strip() or POLICY_INHERIT
	if policy != old_policy:
		return True
	if cint(doc.get("gf_allow_credit_delivery_exemption")) != cint(before.get("gf_allow_credit_delivery_exemption")):
		return True

	if policy == POLICY_CUSTOM:
		old_prod = before.get("gf_production_payment_percent")
		new_prod = doc.get("gf_production_payment_percent")
		old_deliv = before.get("gf_delivery_payment_percent")
		new_deliv = doc.get("gf_delivery_payment_percent")
		if flt(old_prod, 6) != flt(new_prod, 6) or (old_prod is None) != (new_prod is None):
			return True
		if flt(old_deliv, 6) != flt(new_deliv, 6) or (old_deliv is None) != (new_deliv is None):
			return True

	return False


def validate_customer_payment_policy(doc, method=None) -> None:
	"""Hook on Customer.validate: enforce policy authorization and value integrity."""
	if doc.doctype != "Customer" or not doc.meta.has_field("gf_payment_policy"):
		return

	policy = (doc.get("gf_payment_policy") or POLICY_INHERIT).strip() or POLICY_INHERIT
	doc.gf_payment_policy = policy

	if policy not in VALID_CUSTOMER_POLICIES:
		frappe.throw(
			_("Invalid Glass Factory Payment Policy {0}. Allowed values: {1}.").format(
				frappe.bold(policy), ", ".join(VALID_CUSTOMER_POLICIES)
			)
		)

	if _customer_policy_changed(doc) and not can_manage_customer_payment_policy():
		frappe.throw(
			_(
				"You do not have permission to modify Glass Factory Payment Policy settings on Customer {0}. "
				"Contact a Glass Manager, Accounts Manager, or System Manager."
			).format(doc.name or doc.customer_name or ""),
			frappe.PermissionError,
		)

	if policy == POLICY_INHERIT:
		doc.gf_allow_credit_delivery_exemption = 0
		return

	if policy == POLICY_CUSTOM:
		doc.gf_allow_credit_delivery_exemption = 0
		prod_pct = _parse_percent(
			doc.get("gf_production_payment_percent"),
			_("Customer Production Payment (%)"),
			allow_empty=False,
		)
		deliv_pct = _parse_percent(
			doc.get("gf_delivery_payment_percent"),
			_("Customer Delivery Payment (%)"),
			allow_empty=False,
		)
		if prod_pct > deliv_pct:
			frappe.throw(
				_(
					"Customer Production Payment ({0:g}%) cannot exceed "
					"Customer Delivery Payment ({1:g}%)."
				).format(prod_pct, deliv_pct)
			)
		settings = get_payment_control_settings()
		global_deliv = flt(settings.get("minimum_delivery_payment_percent"))
		if cint(settings.get("enable_payment_controls")) and global_deliv > 0 and deliv_pct < global_deliv:
			frappe.throw(
				_(
					"Customer Custom policy cannot reduce Delivery Payment ({0:g}%) below "
					"the global Minimum Delivery Payment ({1:g}%). Use Approved Credit with "
					"explicit Delivery Exemption or a scoped Glass Payment Override."
				).format(deliv_pct, global_deliv)
			)
		doc.gf_production_payment_percent = prod_pct
		doc.gf_delivery_payment_percent = deliv_pct
		return

	if policy == POLICY_APPROVED_CREDIT:
		# Approved Credit never infers delivery exemption from credit limits or payment terms;
		# delivery exemption requires explicit gf_allow_credit_delivery_exemption = 1.
		doc.gf_allow_credit_delivery_exemption = 1 if cint(doc.get("gf_allow_credit_delivery_exemption")) else 0


def resolve_customer_payment_policy(
	customer: str | None,
	settings: frappe._dict | None = None,
) -> frappe._dict:
	"""Resolve effective production/delivery policy for a Customer from Customer + Global Settings."""
	cfg = settings or get_payment_control_settings()
	global_prod = flt(cfg.get("minimum_production_payment_percent"))
	global_deliv = flt(cfg.get("minimum_delivery_payment_percent"))

	cust_policy = POLICY_INHERIT
	cust_row = frappe._dict()
	if customer and frappe.get_meta("Customer").has_field("gf_payment_policy"):
		cust_row = (
			frappe.db.get_value("Customer", customer, CUSTOMER_POLICY_FIELDS, as_dict=True)
			or frappe._dict()
		)
		cust_policy = (cust_row.get("gf_payment_policy") or POLICY_INHERIT).strip() or POLICY_INHERIT

	if cust_policy == POLICY_CUSTOM:
		prod_pct = _parse_percent(
			cust_row.get("gf_production_payment_percent"),
			_("Customer Production Payment (%)"),
			allow_empty=False,
		)
		deliv_pct = _parse_percent(
			cust_row.get("gf_delivery_payment_percent"),
			_("Customer Delivery Payment (%)"),
			allow_empty=False,
		)
		if prod_pct > deliv_pct:
			frappe.throw(
				_("Customer {0}: Production Payment ({1:g}%) cannot exceed Delivery Payment ({2:g}%).").format(
					customer, prod_pct, deliv_pct
				)
			)
		if cint(cfg.get("enable_payment_controls")) and global_deliv > 0 and deliv_pct < global_deliv:
			frappe.throw(
				_(
					"Customer {0}: Custom policy cannot reduce Delivery Payment ({1:g}%) below "
					"the global Minimum Delivery Payment ({2:g}%). Use Approved Credit with "
					"explicit Delivery Exemption or a scoped Glass Payment Override."
				).format(customer, deliv_pct, global_deliv)
			)
		return frappe._dict(
			policy_source="Customer Custom",
			production_payment_percent=prod_pct,
			delivery_payment_percent=deliv_pct,
			credit_exemption=0,
			credit_delivery_exemption=0,
		)

	if cust_policy == POLICY_APPROVED_CREDIT:
		deliv_exempt = 1 if cint(cust_row.get("gf_allow_credit_delivery_exemption")) else 0
		return frappe._dict(
			policy_source=(
				"Customer Approved Credit (Delivery Exempt)"
				if deliv_exempt
				else "Customer Approved Credit"
			),
			production_payment_percent=0.0,
			delivery_payment_percent=0.0 if deliv_exempt else global_deliv,
			credit_exemption=1,
			credit_delivery_exemption=deliv_exempt,
		)

	return frappe._dict(
		policy_source="Global Settings",
		production_payment_percent=global_prod,
		delivery_payment_percent=global_deliv,
		credit_exemption=0,
		credit_delivery_exemption=0,
	)


# ---------------------------------------------------------------------------
# 3. Sales Order Payment Policy Snapshot
# ---------------------------------------------------------------------------


def _compute_sales_order_policy_fields(doc, settings: frappe._dict | None = None) -> frappe._dict:
	"""Compute authoritative Sales Order policy snapshot fields for a Sales Order doc."""
	cfg = settings or get_payment_control_settings()
	if not cint(cfg.get("enable_payment_controls")):
		return frappe._dict(
			gf_payment_controls_applicable=0,
			gf_payment_policy_source="Not Applicable (Disabled)",
			gf_production_payment_percent=0.0,
			gf_delivery_payment_percent=0.0,
			gf_credit_exemption=0,
			gf_credit_delivery_exemption=0,
		)

	if not sales_order_has_glass_production_items(doc):
		return frappe._dict(
			gf_payment_controls_applicable=0,
			gf_payment_policy_source="Not Applicable (Non-Glass)",
			gf_production_payment_percent=0.0,
			gf_delivery_payment_percent=0.0,
			gf_credit_exemption=0,
			gf_credit_delivery_exemption=0,
		)

	policy = resolve_customer_payment_policy(doc.customer, settings=cfg)
	return frappe._dict(
		gf_payment_controls_applicable=1,
		gf_payment_policy_source=policy.policy_source,
		gf_production_payment_percent=flt(policy.production_payment_percent),
		gf_delivery_payment_percent=flt(policy.delivery_payment_percent),
		gf_credit_exemption=cint(policy.credit_exemption),
		gf_credit_delivery_exemption=cint(policy.credit_delivery_exemption),
	)


def validate_sales_order_payment_policy(doc, method=None) -> None:
	"""Hook on Sales Order.validate: prevent tampering and keep draft policy preview fresh."""
	if doc.doctype != "Sales Order" or not doc.meta.has_field("gf_payment_policy_snapshotted"):
		return

	if cint(doc.docstatus) == 0:
		# Always recompute server-side on draft so client payloads cannot forge policy fields
		# and amended orders always pick up the current policy rather than stale copies.
		fields = _compute_sales_order_policy_fields(doc)
		for key, val in fields.items():
			doc.set(key, val)
		doc.gf_payment_policy_snapshotted = 0
		return

	if cint(doc.docstatus) == 1:
		# Protect submitted snapshot fields from post-submit modification.
		snapshot_keys = (
			"gf_payment_controls_applicable",
			"gf_payment_policy_source",
			"gf_production_payment_percent",
			"gf_delivery_payment_percent",
			"gf_credit_exemption",
			"gf_credit_delivery_exemption",
			"gf_payment_policy_snapshotted",
		)
		existing = frappe.db.get_value("Sales Order", doc.name, snapshot_keys, as_dict=True)
		if existing and cint(existing.get("gf_payment_policy_snapshotted")):
			for key in snapshot_keys:
				old_val = existing.get(key)
				new_val = doc.get(key)
				if key in ("gf_production_payment_percent", "gf_delivery_payment_percent"):
					changed = flt(old_val, 6) != flt(new_val, 6)
				elif key == "gf_payment_policy_source":
					changed = (old_val or "") != (new_val or "")
				else:
					changed = cint(old_val) != cint(new_val)
				if changed:
					frappe.throw(
						_("Sales Order payment policy snapshot cannot be modified after submission."),
						frappe.PermissionError,
					)


def snapshot_sales_order_payment_policy(doc, method=None) -> None:
	"""Hook on Sales Order.before_submit: persist immutable payment policy snapshot."""
	if doc.doctype != "Sales Order" or not doc.meta.has_field("gf_payment_policy_snapshotted"):
		return

	fields = _compute_sales_order_policy_fields(doc)
	for key, val in fields.items():
		doc.set(key, val)
	doc.gf_payment_policy_snapshotted = 1


def handle_sales_order_before_cancel_payment_overrides(doc, method=None) -> None:
	"""Hook on Sales Order.before_cancel: preserve override audit trail and expire unused approvals."""
	if doc.doctype != "Sales Order":
		return
	existing_ignore = list(getattr(doc, "ignore_linked_doctypes", None) or [])
	if "Glass Payment Override" not in existing_ignore:
		existing_ignore.append("Glass Payment Override")
		doc.ignore_linked_doctypes = tuple(existing_ignore)

	if not frappe.db.exists("DocType", "Glass Payment Override"):
		return

	# Expire any unconsumed Approved overrides linked to this cancelled Sales Order
	# while keeping the submitted audit trail intact.
	active_overrides = frappe.get_all(
		"Glass Payment Override",
		filters={
			"sales_order": doc.name,
			"docstatus": 1,
			"status": "Approved",
		},
		pluck="name",
	)
	for ovr_name in active_overrides:
		frappe.db.set_value("Glass Payment Override", ovr_name, "status", "Expired", update_modified=False)


def _effective_sales_order_policy(so_doc, settings: frappe._dict) -> frappe._dict:
	"""Return effective payment policy for a Sales Order without retroactively blocking legacy orders."""
	if not cint(settings.get("enable_payment_controls")):
		return frappe._dict(
			applicable=False,
			policy_source="Not Applicable (Disabled)",
			production_payment_percent=0.0,
			delivery_payment_percent=0.0,
			credit_exemption=0,
			credit_delivery_exemption=0,
			snapshotted=cint(so_doc.get("gf_payment_policy_snapshotted")),
		)

	has_snapshot_field = frappe.get_meta("Sales Order").has_field("gf_payment_policy_snapshotted")
	if cint(so_doc.docstatus) == 0:
		# Live preview on Draft Sales Order
		computed = _compute_sales_order_policy_fields(so_doc, settings=settings)
		return frappe._dict(
			applicable=bool(cint(computed.gf_payment_controls_applicable)),
			policy_source=computed.gf_payment_policy_source,
			production_payment_percent=flt(computed.gf_production_payment_percent),
			delivery_payment_percent=flt(computed.gf_delivery_payment_percent),
			credit_exemption=cint(computed.gf_credit_exemption),
			credit_delivery_exemption=cint(computed.gf_credit_delivery_exemption),
			snapshotted=0,
		)

	# Submitted (or cancelled) Sales Order
	if not has_snapshot_field or not cint(so_doc.get("gf_payment_policy_snapshotted")):
		# Pre-feature historical Sales Order — never retroactively block!
		return frappe._dict(
			applicable=False,
			policy_source="Historical (Pre-Payment Controls)",
			production_payment_percent=0.0,
			delivery_payment_percent=0.0,
			credit_exemption=0,
			credit_delivery_exemption=0,
			snapshotted=0,
		)

	return frappe._dict(
		applicable=bool(cint(so_doc.get("gf_payment_controls_applicable"))),
		policy_source=so_doc.get("gf_payment_policy_source") or "Global Settings",
		production_payment_percent=flt(so_doc.get("gf_production_payment_percent")),
		delivery_payment_percent=flt(so_doc.get("gf_delivery_payment_percent")),
		credit_exemption=cint(so_doc.get("gf_credit_exemption")),
		credit_delivery_exemption=cint(so_doc.get("gf_credit_delivery_exemption")),
		snapshotted=1,
	)


# ---------------------------------------------------------------------------
# 4. Authoritative ERPNext Payment Calculation
# ---------------------------------------------------------------------------


def _convert_to_so_currency(
	amount_in_entry_currency: float,
	entry_currency: str | None,
	*,
	base_amount: float | None,
	so_currency: str,
	company_currency: str,
	conversion_rate: float,
	transaction_date: Any,
) -> float:
	"""Convert a ledger entry amount accurately into the Sales Order's transaction currency."""
	if not amount_in_entry_currency:
		return 0.0

	entry_curr = (entry_currency or company_currency).strip()
	if entry_curr == so_currency:
		return flt(amount_in_entry_currency)

	# Convert to company currency first, then divide by SO/SI conversion_rate into SO currency.
	if entry_curr == company_currency:
		amt_company = flt(amount_in_entry_currency)
	elif base_amount:
		amt_company = flt(base_amount)
	else:
		fx = flt(get_exchange_rate(entry_curr, company_currency, transaction_date))
		if fx <= 0:
			frappe.throw(
				_("Unable to find exchange rate from {0} to {1} on {2} for payment calculation.").format(
					entry_curr, company_currency, transaction_date
				)
			)
		amt_company = flt(amount_in_entry_currency) * fx

	if so_currency == company_currency:
		return amt_company

	rate = flt(conversion_rate)
	if rate <= 0:
		frappe.throw(
			_("Sales Order conversion rate must be greater than zero for currency {0}.").format(so_currency)
		)
	return amt_company / rate


def _to_company_currency(
	amount: float,
	entry_currency: str | None,
	*,
	base_amount: float | None,
	company_currency: str,
	fallback_rate: float,
	transaction_date: Any,
) -> float:
	"""Convert an entry amount into company currency using base_amount or exchange rate."""
	if not amount:
		return 0.0
	if base_amount:
		return flt(base_amount)
	curr = (entry_currency or company_currency).strip()
	if curr == company_currency:
		return flt(amount)
	if flt(fallback_rate) > 0:
		return flt(amount) * flt(fallback_rate)
	fx = flt(get_exchange_rate(curr, company_currency, transaction_date))
	if fx <= 0:
		frappe.throw(
			_("Unable to find exchange rate from {0} to {1} on {2} for payment calculation.").format(
				curr, company_currency, transaction_date
			)
		)
	return flt(amount) * fx


def _load_voucher_cash_context(
	company: str,
	pe_names: list[str],
	je_names: list[str],
) -> frappe._dict:
	"""Batch-load Payment Entry and Journal Entry metadata to eliminate N+1 queries."""
	ctx = frappe._dict(
		exchange_gain_loss_account=frappe.get_cached_value("Company", company, "exchange_gain_loss_account") or "",
		pe_map={},
		pe_refs={},
		pe_deductions={},
		je_map={},
		je_accounts={},
		account_types={},
	)

	if pe_names:
		for pe in frappe.get_all(
			"Payment Entry",
			filters={"name": ["in", pe_names], "company": company},
			fields=[
				"name",
				"payment_type",
				"paid_amount",
				"base_paid_amount",
				"received_amount",
				"base_received_amount",
				"total_allocated_amount",
				"base_total_allocated_amount",
				"unallocated_amount",
			],
		):
			ctx.pe_map[pe.name] = pe

		for ref in frappe.get_all(
			"Payment Entry Reference",
			filters={"parent": ["in", pe_names]},
			fields=["parent", "reference_doctype", "reference_name", "allocated_amount"],
		):
			ctx.pe_refs.setdefault(ref.parent, []).append(ref)

		for ded in frappe.get_all(
			"Payment Entry Deduction",
			filters={"parent": ["in", pe_names]},
			fields=["parent", "account", "amount"],
		):
			ctx.pe_deductions.setdefault(ded.parent, []).append(ded)

	if je_names:
		for je in frappe.get_all(
			"Journal Entry",
			filters={"name": ["in", je_names], "company": company},
			fields=["name", "voucher_type"],
		):
			ctx.je_map[je.name] = je

		acct_names: set[str] = set()
		for row in frappe.get_all(
			"Journal Entry Account",
			filters={"parent": ["in", je_names]},
			fields=[
				"parent",
				"account",
				"party_type",
				"party",
				"reference_type",
				"reference_name",
				"debit",
				"credit",
				"debit_in_account_currency",
				"credit_in_account_currency",
				"account_currency",
			],
		):
			ctx.je_accounts.setdefault(row.parent, []).append(row)
			if row.account:
				acct_names.add(row.account)

		if acct_names:
			for acc in frappe.get_all(
				"Account",
				filters={"name": ["in", sorted(acct_names)]},
				fields=["name", "account_type"],
			):
				ctx.account_types[acc.name] = acc.account_type or ""

	return ctx


def _evaluate_entry_cash_amount(
	*,
	voucher_type: str,
	voucher_no: str,
	target_voucher_type: str,
	target_voucher_name: str,
	customer: str,
	so_name: str,
	signed_amount_in_entry_currency: float,
	entry_currency: str,
	base_amount: float | None,
	so_currency: str,
	company_currency: str,
	conversion_rate: float,
	transaction_date: Any,
	voucher_ctx: frappe._dict,
) -> tuple[float, str | None]:
	"""Return (cash_contribution_in_so_currency, ambiguity_error_or_None) for one APLE/PLE row.

	Positive signed_amount = customer payment received (reduces AR / adds advance).
	Negative signed_amount = cash refund paid back to customer.
	"""
	if not signed_amount_in_entry_currency:
		return 0.0, None

	is_receipt = signed_amount_in_entry_currency > 0
	abs_amt = abs(flt(signed_amount_in_entry_currency))
	settlement_base = abs(
		_to_company_currency(
			abs_amt,
			entry_currency,
			base_amount=abs(flt(base_amount)) if base_amount else None,
			company_currency=company_currency,
			fallback_rate=conversion_rate,
			transaction_date=transaction_date,
		)
	)

	def _as_so_currency(cash_base: float, *, full_ratio: bool = False) -> float:
		if cash_base <= 0:
			return 0.0
		sign = 1.0 if is_receipt else -1.0
		if full_ratio and (entry_currency or company_currency).strip() == so_currency:
			return sign * abs_amt
		return sign * _convert_to_so_currency(
			cash_base,
			company_currency,
			base_amount=cash_base,
			so_currency=so_currency,
			company_currency=company_currency,
			conversion_rate=conversion_rate,
			transaction_date=transaction_date,
		)

	# --- Payment Entry ---
	if voucher_type == "Payment Entry":
		pe = voucher_ctx.pe_map.get(voucher_no)
		if not pe:
			return 0.0, None

		if is_receipt:
			if pe.payment_type != "Receive":
				return 0.0, None
			if flt(pe.paid_amount) <= 0 and flt(pe.received_amount) <= 0:
				return 0.0, None

			deductions = voucher_ctx.pe_deductions.get(voucher_no) or []
			fx_acc = voucher_ctx.exchange_gain_loss_account
			non_fx_deduction_base = sum(
				flt(d.amount) for d in deductions if flt(d.amount) > 0 and (d.account or "") != fx_acc
			)
			if non_fx_deduction_base <= 0.0001:
				return _as_so_currency(settlement_base, full_ratio=True), None

			# Non-cash deduction present (e.g. write-off / bank charge / discount).
			active_refs = [
				r for r in (voucher_ctx.pe_refs.get(voucher_no) or []) if flt(r.allocated_amount) > 0
			]
			distinct_refs = {(r.reference_doctype, r.reference_name) for r in active_refs}
			if len(distinct_refs) > 1:
				return 0.0, _(
					"Payment Entry {0} combines non-cash deductions with multiple references, "
					"so actual cash collected for Sales Order {1} cannot be unambiguously attributed. "
					"Record the cash receipt and write-off/deduction separately."
				).format(voucher_no, so_name)

			base_received = max(0.0, flt(pe.base_received_amount) or flt(pe.received_amount))
			cash_base = max(0.0, min(base_received, settlement_base - non_fx_deduction_base))
			return _as_so_currency(cash_base, full_ratio=False), None

		# Customer refund (negative contribution)
		if pe.payment_type == "Pay":
			base_paid = max(0.0, flt(pe.base_paid_amount) or flt(pe.paid_amount))
			if base_paid <= 0:
				return 0.0, None
			cash_base = min(settlement_base, base_paid)
			return _as_so_currency(cash_base, full_ratio=False), None
		return 0.0, None

	# --- Journal Entry ---
	if voucher_type == "Journal Entry":
		je = voucher_ctx.je_map.get(voucher_no)
		if not je:
			return 0.0, None
		if (je.voucher_type or "").strip() not in ELIGIBLE_JE_VOUCHER_TYPES:
			return 0.0, None

		rows = voucher_ctx.je_accounts.get(voucher_no) or []
		if not rows:
			return 0.0, None

		acct_types = voucher_ctx.account_types
		cash_bank_debits = sum(flt(r.debit) for r in rows if acct_types.get(r.account) in ("Cash", "Bank"))
		cash_bank_credits = sum(flt(r.credit) for r in rows if acct_types.get(r.account) in ("Cash", "Bank"))
		net_cash_inflow = max(0.0, cash_bank_debits - cash_bank_credits)
		net_cash_outflow = max(0.0, cash_bank_credits - cash_bank_debits)
		non_cash_debits = sum(flt(r.debit) for r in rows if acct_types.get(r.account) not in ("Cash", "Bank"))

		def _is_our_row(r) -> bool:
			return (
				(r.reference_type or "") == target_voucher_type
				and (r.reference_name or "") == target_voucher_name
				and (r.party_type or "") == "Customer"
				and (r.party or "") == customer
			)

		if is_receipt:
			if net_cash_inflow <= 0.0001:
				# Pure non-cash adjustment (write-off, discount, bad debt, receivable reclass).
				return 0.0, None

			our_credits_base = sum(flt(r.credit) for r in rows if _is_our_row(r))
			other_credits_base = sum(
				flt(r.credit)
				for r in rows
				if not _is_our_row(r) and acct_types.get(r.account) not in ("Cash", "Bank")
			)
			other_non_receivable_credits = sum(
				flt(r.credit)
				for r in rows
				if not _is_our_row(r) and acct_types.get(r.account) not in ("Cash", "Bank", "Receivable")
			)

			if other_credits_base <= 0.0001:
				# Single customer / single target voucher (may still include a write-off debit!).
				# Recognize strictly min(target settlement, net cash actually received).
				cash_base = min(settlement_base, net_cash_inflow)
				full_ratio = abs(cash_base - settlement_base) <= 0.01
				return _as_so_currency(cash_base, full_ratio=full_ratio), None

			if (
				non_cash_debits <= 0.0001
				and other_non_receivable_credits <= 0.0001
				and net_cash_inflow >= (our_credits_base + other_credits_base) - 0.01
			):
				# Pure 100%-cash multi-invoice receipt (all credits are Receivable backed by cash).
				return _as_so_currency(settlement_base, full_ratio=True), None

			# Journal Entry mixes cash with unrelated non-receivable credits and/or non-cash
			# debits across multiple references/customers: fail safely instead of guessing attribution.
			return 0.0, _(
				"Journal Entry {0} mixes cash/bank movements with unrelated credits or non-cash "
				"adjustments across multiple lines, so actual cash collected for Sales Order {1} "
				"cannot be unambiguously attributed. Post customer receipts separately from "
				"write-offs, discounts, or unrelated income."
			).format(voucher_no, so_name)

		# Refund JE (debiting Receivable against Credit to Cash/Bank)
		if net_cash_outflow > 0.0001:
			cash_base = min(settlement_base, net_cash_outflow)
			full_ratio = abs(cash_base - settlement_base) <= 0.01
			return _as_so_currency(cash_base, full_ratio=full_ratio), None
		return 0.0, None

	return 0.0, None


def _calculate_sales_order_allocated_payments(
	so_doc,
	*,
	company_currency: str,
	so_currency: str,
	precision: int,
) -> frappe._dict:
	"""Compute authoritative net REAL CASH/BANK payments allocated to a Sales Order.

	In ERPNext v16:
	1. Uninvoiced advances allocated directly to a Sales Order live in
	   `Advance Payment Ledger Entry` with `delinked = 0` and `event = 'Submit'`.
	   (When part or all of an SO advance is pulled into a Sales Invoice, ERPNext
	   marks the transferred portion as `event = 'Adjustment'` in APLE and posts a
	   corresponding `Payment Ledger Entry` against the Sales Invoice. Filtering APLE
	   to `event = 'Submit'` avoids double-counting transferred advances.)
	2. Payments settled against submitted non-return Sales Invoices that belong
	   exclusively to this Sales Order live in `Payment Ledger Entry` with
	   `delinked = 0` and `voucher_type in ('Payment Entry', 'Journal Entry')`.
	3. Every APLE/PLE voucher is verified in batched queries via `_load_voucher_cash_context()`
	   and `_evaluate_entry_cash_amount()` so non-cash Journal Entries (Write Off Entry,
	   Exchange Gain Or Loss, Exchange Rate Revaluation, Opening Entry, Credit/Debit Note,
	   discounts/rebates) and non-cash Payment Entry deductions never masquerade as cash
	   collected. Mixed/ambiguous multi-reference entries fail safely.
	"""
	so_name = so_doc.name
	company = so_doc.company
	customer = so_doc.customer
	so_conv_rate = flt(so_doc.get("conversion_rate") or 1.0)
	tx_date = so_doc.get("transaction_date")

	# Component 1: Still-uninvoiced direct advances sitting on the Sales Order
	aple_rows = frappe.get_all(
		"Advance Payment Ledger Entry",
		filters={
			"company": company,
			"against_voucher_type": "Sales Order",
			"against_voucher_no": so_name,
			"delinked": 0,
			"event": "Submit",
			"voucher_type": ["in", list(PAYMENT_VOUCHER_TYPES)],
		},
		fields=["voucher_type", "voucher_no", "amount", "base_amount", "currency"],
	)

	# Component 2: Linked submitted non-return Sales Invoices & their Credit Notes
	linked_si_names = sorted(
		set(
			frappe.get_all(
				"Sales Invoice Item",
				filters={"sales_order": so_name, "docstatus": 1},
				pluck="parent",
			)
		)
	)

	si_map: dict[str, Any] = {}
	orders_by_si: dict[str, set[str]] = {}
	cn_to_si: dict[str, str] = {}
	ple_by_si: dict[str, list[Any]] = {}

	if linked_si_names:
		si_rows = frappe.get_all(
			"Sales Invoice",
			filters={
				"name": ["in", linked_si_names],
				"company": company,
				"docstatus": 1,
				"is_return": 0,
			},
			fields=["name", "currency", "conversion_rate", "is_pos", "paid_amount"],
		)
		si_map = {r.name: r for r in si_rows}

		if si_map:
			valid_si_names = list(si_map.keys())
			orders_by_si = {name: set() for name in valid_si_names}
			for item_row in frappe.get_all(
				"Sales Invoice Item",
				filters={"parent": ["in", valid_si_names]},
				fields=["parent", "sales_order"],
			):
				orders_by_si[item_row.parent].add((item_row.sales_order or "").strip())

			for cn in frappe.get_all(
				"Sales Invoice",
				filters={
					"return_against": ["in", valid_si_names],
					"company": company,
					"docstatus": 1,
					"is_return": 1,
				},
				fields=["name", "return_against"],
			):
				cn_to_si[cn.name] = cn.return_against

			all_voucher_nos = valid_si_names + list(cn_to_si.keys())
			ple_rows = frappe.get_all(
				"Payment Ledger Entry",
				filters={
					"company": company,
					"against_voucher_type": "Sales Invoice",
					"against_voucher_no": ["in", all_voucher_nos],
					"delinked": 0,
					"voucher_type": ["in", list(PAYMENT_VOUCHER_TYPES)],
				},
				fields=[
					"against_voucher_no",
					"voucher_type",
					"voucher_no",
					"amount",
					"account_currency",
					"amount_in_account_currency",
				],
			)
			ple_by_si = {name: [] for name in valid_si_names}
			for ple in ple_rows:
				target_si = cn_to_si.get(ple.against_voucher_no, ple.against_voucher_no)
				if target_si in ple_by_si:
					ple_by_si[target_si].append(ple)

	# Batch-load all referenced Payment Entry & Journal Entry details once (zero N+1!)
	pe_names: set[str] = set()
	je_names: set[str] = set()
	for row in aple_rows:
		if row.voucher_type == "Payment Entry" and row.voucher_no:
			pe_names.add(row.voucher_no)
		elif row.voucher_type == "Journal Entry" and row.voucher_no:
			je_names.add(row.voucher_no)
	for ple_list in ple_by_si.values():
		for ple in ple_list:
			if ple.voucher_type == "Payment Entry" and ple.voucher_no:
				pe_names.add(ple.voucher_no)
			elif ple.voucher_type == "Journal Entry" and ple.voucher_no:
				je_names.add(ple.voucher_no)

	voucher_ctx = _load_voucher_cash_context(company, sorted(pe_names), sorted(je_names))

	direct_advance_paid = 0.0
	invoiced_paid = 0.0
	ambiguous_allocation = False
	ambiguity_error = ""

	for row in aple_rows:
		# Receivable advances carry negative amount in APLE; refunds/reversals carry positive.
		contrib, err = _evaluate_entry_cash_amount(
			voucher_type=row.voucher_type,
			voucher_no=row.voucher_no,
			target_voucher_type="Sales Order",
			target_voucher_name=so_name,
			customer=customer,
			so_name=so_name,
			signed_amount_in_entry_currency=-flt(row.amount),
			entry_currency=row.currency or company_currency,
			base_amount=-flt(row.base_amount) if flt(row.base_amount) else None,
			so_currency=so_currency,
			company_currency=company_currency,
			conversion_rate=so_conv_rate,
			transaction_date=tx_date,
			voucher_ctx=voucher_ctx,
		)
		if err:
			ambiguous_allocation = True
			ambiguity_error = err
			break
		direct_advance_paid += contrib

	if not ambiguous_allocation:
		for si_name, si in si_map.items():
			si_orders = orders_by_si.get(si_name) or set()
			is_unambiguous = si_orders == {so_name}
			si_conv = flt(si.conversion_rate or so_conv_rate or 1.0)
			if si.currency != so_currency:
				si_conv = so_conv_rate

			si_paid = 0.0
			si_err = None
			for ple in ple_by_si.get(si_name, []):
				# Credit to Receivable (payment received) has negative PLE amount;
				# Debit to Receivable (refund) has positive PLE amount.
				if (ple.account_currency or "") == so_currency:
					signed_amt = -flt(ple.amount_in_account_currency)
					entry_curr = so_currency
					base_amt = -flt(ple.amount)
				else:
					signed_amt = -flt(ple.amount)
					entry_curr = company_currency
					base_amt = -flt(ple.amount)

				contrib, err = _evaluate_entry_cash_amount(
					voucher_type=ple.voucher_type,
					voucher_no=ple.voucher_no,
					target_voucher_type="Sales Invoice",
					target_voucher_name=ple.against_voucher_no,
					customer=customer,
					so_name=so_name,
					signed_amount_in_entry_currency=signed_amt,
					entry_currency=entry_curr,
					base_amount=base_amt,
					so_currency=so_currency,
					company_currency=company_currency,
					conversion_rate=si_conv,
					transaction_date=tx_date,
					voucher_ctx=voucher_ctx,
				)
				if err:
					si_err = err
					break
				si_paid += contrib

			if not is_unambiguous:
				if si_err or abs(flt(si_paid, precision)) > 0:
					other_refs = sorted(o or "(Unlinked Line)" for o in si_orders if o != so_name)
					ambiguous_allocation = True
					ambiguity_error = _(
						"Sales Invoice {0} combines items from multiple Sales Orders or unlinked lines ({1}), "
						"so payments on {0} cannot be unambiguously attributed to Sales Order {2}. "
						"Invoice each Sales Order separately or allocate advances directly against {2}."
					).format(si_name, ", ".join(other_refs), so_name)
					break
				continue

			if si_err:
				ambiguous_allocation = True
				ambiguity_error = si_err
				break

			invoiced_paid += si_paid

	net_paid = flt(direct_advance_paid + invoiced_paid, precision)
	return frappe._dict(
		direct_advance_paid=flt(direct_advance_paid, precision),
		invoiced_paid=flt(invoiced_paid, precision),
		net_paid_amount=net_paid,
		paid_amount=max(0.0, net_paid),
		ambiguous_allocation=ambiguous_allocation,
		ambiguity_error=ambiguity_error,
	)


def _sales_order_payable_total(so_doc, precision: int) -> float:
	"""Authoritative Sales Order payable total respecting rounded_total vs grand_total."""
	if cint(so_doc.get("disable_rounded_total")):
		raw_total = flt(so_doc.get("grand_total"))
	else:
		raw_total = flt(so_doc.get("rounded_total")) or flt(so_doc.get("grand_total"))
	return max(0.0, flt(raw_total, precision))


def _find_valid_override(
	sales_order: str,
	stage: str,
	*,
	reference_doctype: str | None,
	reference_document: str | None,
	current_status: dict[str, Any],
	precision: int,
	allow_consumed: bool = False,
	lock_row: bool = False,
) -> tuple[frappe._dict | None, str | None]:
	"""Find and validate a scoped Glass Payment Override for (sales_order, stage, target doc).

	Returns (override_dict_or_None, invalidation_reason_or_None).
	When lock_row=True, acquires a FOR UPDATE lock on the candidate row(s) to prevent
	concurrent consumption races.
	"""
	if not reference_doctype or not reference_document:
		return None, None

	allowed_statuses = ("Approved", "Consumed") if allow_consumed else ("Approved",)
	if lock_row:
		rows = frappe.db.sql(
			"""
			SELECT
				name, status, docstatus, sales_order, override_stage,
				reference_doctype, reference_document, currency,
				sales_order_total, required_payment_percent, required_payment_amount,
				paid_amount_at_approval, shortfall_at_approval,
				approved_by, approved_on, consumed_by_doctype, consumed_by_document, consumed_on
			FROM `tabGlass Payment Override`
			WHERE sales_order = %s
				AND override_stage = %s
				AND reference_doctype = %s
				AND reference_document = %s
				AND docstatus = 1
				AND status IN %s
			ORDER BY approved_on DESC, creation DESC
			FOR UPDATE
			""",
			(sales_order, stage, reference_doctype, reference_document, allowed_statuses),
			as_dict=True,
		)
	else:
		rows = frappe.get_all(
			"Glass Payment Override",
			filters={
				"sales_order": sales_order,
				"override_stage": stage,
				"reference_doctype": reference_doctype,
				"reference_document": reference_document,
				"docstatus": 1,
				"status": ["in", list(allowed_statuses)],
			},
			fields=[
				"name",
				"status",
				"docstatus",
				"sales_order",
				"override_stage",
				"reference_doctype",
				"reference_document",
				"currency",
				"sales_order_total",
				"required_payment_percent",
				"required_payment_amount",
				"paid_amount_at_approval",
				"shortfall_at_approval",
				"approved_by",
				"approved_on",
				"consumed_by_doctype",
				"consumed_by_document",
				"consumed_on",
			],
			order_by="approved_on desc, creation desc",
		)

	if not rows:
		return None, None

	candidate = frappe._dict(rows[0])

	if candidate.status == "Consumed":
		if (
			candidate.consumed_by_doctype != reference_doctype
			or candidate.consumed_by_document != reference_document
		):
			return None, _("Override {0} was already consumed by {1} {2}.").format(
				candidate.name, candidate.consumed_by_doctype, candidate.consumed_by_document
			)

	# Material financial/policy change checks — an override never authorizes greater
	# financial exposure than what the manager approved.
	if cint(current_status.get("docstatus")) != 1:
		return None, _("Override {0} is no longer valid because Sales Order {1} is not submitted.").format(
			candidate.name, sales_order
		)

	if current_status.get("ambiguous_allocation"):
		return None, current_status.get("ambiguity_error")

	if flt(current_status["order_total"], precision) > flt(candidate.sales_order_total, precision):
		return None, _(
			"Override {0} is invalid because the Sales Order total increased from {1} to {2} after approval."
		).format(
			candidate.name,
			fmt_money(candidate.sales_order_total, precision=precision, currency=current_status["currency"]),
			fmt_money(current_status["order_total"], precision=precision, currency=current_status["currency"]),
		)

	req_amt = (
		current_status["production_required_amount"]
		if stage == STAGE_PRODUCTION
		else current_status["delivery_required_amount"]
	)
	shortfall = (
		current_status["production_shortfall"]
		if stage == STAGE_PRODUCTION
		else current_status["delivery_shortfall"]
	)

	if flt(req_amt, precision) > flt(candidate.required_payment_amount, precision):
		return None, _(
			"Override {0} is invalid because the required payment increased from {1} to {2} after approval."
		).format(
			candidate.name,
			fmt_money(candidate.required_payment_amount, precision=precision, currency=current_status["currency"]),
			fmt_money(req_amt, precision=precision, currency=current_status["currency"]),
		)

	if flt(shortfall, precision) > flt(candidate.shortfall_at_approval, precision):
		return None, _(
			"Override {0} is invalid because the unpaid shortfall increased from {1} to {2} after approval "
			"(for example due to a cancelled or reversed payment). Request a new manager approval."
		).format(
			candidate.name,
			fmt_money(candidate.shortfall_at_approval, precision=precision, currency=current_status["currency"]),
			fmt_money(shortfall, precision=precision, currency=current_status["currency"]),
		)

	return candidate, None


def get_sales_order_payment_status(
	sales_order: str,
	*,
	reference_doctype: str | None = None,
	reference_document: str | None = None,
	allow_consumed_override: bool = False,
	lock_override: bool = False,
) -> dict[str, Any]:
	"""Authoritative server-side payment status calculation for a Sales Order."""
	if not sales_order or not frappe.db.exists("Sales Order", sales_order):
		frappe.throw(_("Sales Order {0} was not found.").format(sales_order or ""))

	so_doc = frappe.get_doc("Sales Order", sales_order)
	settings = get_payment_control_settings()
	company_currency = frappe.get_cached_value("Company", so_doc.company, "default_currency") or so_doc.currency
	currency = so_doc.currency or company_currency
	precision = so_doc.precision("grand_total")
	if precision is None:
		precision = 2

	order_total = _sales_order_payable_total(so_doc, precision)
	policy = _effective_sales_order_policy(so_doc, settings)
	payments = _calculate_sales_order_allocated_payments(
		so_doc,
		company_currency=company_currency,
		so_currency=currency,
		precision=precision,
	)

	paid_amount = flt(payments.paid_amount, precision)
	remaining_amount = max(0.0, flt(order_total - paid_amount, precision))
	paid_percentage = 100.0 if order_total <= 0 else flt((paid_amount / order_total) * 100.0, 2)

	prod_req_pct = flt(policy.production_payment_percent, 2)
	deliv_req_pct = flt(policy.delivery_payment_percent, 2)
	prod_req_amt = flt(order_total * prod_req_pct / 100.0, precision)
	deliv_req_amt = flt(order_total * deliv_req_pct / 100.0, precision)
	prod_shortfall = max(0.0, flt(prod_req_amt - paid_amount, precision))
	deliv_shortfall = max(0.0, flt(deliv_req_amt - paid_amount, precision))

	result: dict[str, Any] = {
		"sales_order": so_doc.name,
		"company": so_doc.company,
		"customer": so_doc.customer,
		"docstatus": cint(so_doc.docstatus),
		"currency": currency,
		"precision": precision,
		"payment_controls_enabled": bool(cint(settings.enable_payment_controls)),
		"payment_controls_applicable": bool(policy.applicable),
		"policy_source": policy.policy_source,
		"credit_exemption": bool(cint(policy.credit_exemption)),
		"credit_delivery_exemption": bool(cint(policy.credit_delivery_exemption)),
		"order_total": order_total,
		"paid_amount": paid_amount,
		"direct_advance_paid": payments.direct_advance_paid,
		"invoiced_paid": payments.invoiced_paid,
		"remaining_amount": remaining_amount,
		"paid_percentage": paid_percentage,
		"production_required_percentage": prod_req_pct,
		"production_required_amount": prod_req_amt,
		"production_shortfall": prod_shortfall,
		"delivery_required_percentage": deliv_req_pct,
		"delivery_required_amount": deliv_req_amt,
		"delivery_shortfall": deliv_shortfall,
		"ambiguous_allocation": bool(payments.ambiguous_allocation),
		"ambiguity_error": payments.ambiguity_error or "",
		"production_override": False,
		"production_override_name": None,
		"production_override_invalidation": None,
		"delivery_override": False,
		"delivery_override_name": None,
		"delivery_override_invalidation": None,
	}

	if not policy.applicable:
		result["production_allowed"] = True
		result["delivery_allowed"] = True
		return result

	if payments.ambiguous_allocation:
		result["production_allowed"] = False
		result["delivery_allowed"] = False
		return result

	overrides_enabled = bool(cint(settings.allow_payment_overrides))

	# Evaluate Production override only if payment alone is insufficient and target matches Production
	prod_override_doc = None
	prod_inv = None
	if (
		overrides_enabled
		and prod_shortfall > 0
		and reference_doctype in VALID_STAGE_DOCTYPES[STAGE_PRODUCTION]
		and reference_document
	):
		prod_override_doc, prod_inv = _find_valid_override(
			so_doc.name,
			STAGE_PRODUCTION,
			reference_doctype=reference_doctype,
			reference_document=reference_document,
			current_status=result,
			precision=precision,
			allow_consumed=allow_consumed_override,
			lock_row=lock_override,
		)

	deliv_override_doc = None
	deliv_inv = None
	if (
		overrides_enabled
		and deliv_shortfall > 0
		and reference_doctype in VALID_STAGE_DOCTYPES[STAGE_DELIVERY]
		and reference_document
	):
		deliv_override_doc, deliv_inv = _find_valid_override(
			so_doc.name,
			STAGE_DELIVERY,
			reference_doctype=reference_doctype,
			reference_document=reference_document,
			current_status=result,
			precision=precision,
			allow_consumed=allow_consumed_override,
			lock_row=lock_override,
		)

	result["production_override"] = bool(prod_override_doc)
	result["production_override_name"] = prod_override_doc.name if prod_override_doc else None
	result["production_override_invalidation"] = prod_inv
	result["delivery_override"] = bool(deliv_override_doc)
	result["delivery_override_name"] = deliv_override_doc.name if deliv_override_doc else None
	result["delivery_override_invalidation"] = deliv_inv

	result["production_allowed"] = prod_shortfall <= 0 or bool(prod_override_doc)
	result["delivery_allowed"] = deliv_shortfall <= 0 or bool(deliv_override_doc)
	return result


# ---------------------------------------------------------------------------
# 5. Document Sales Order Extraction & Enforcement Gates
# ---------------------------------------------------------------------------


def collect_document_sales_orders(doc) -> list[str]:
	"""Return ordered distinct Sales Order names linked to Cutting Job / DN / SI / Stock Entry."""
	orders: list[str] = []

	def _add(so_name: str | None) -> None:
		val = (so_name or "").strip()
		if val and val not in orders:
			orders.append(val)

	if doc.doctype == "Sales Order":
		_add(doc.name)
	elif doc.doctype == "Cutting Job":
		for row in doc.get("sales_orders") or []:
			_add(row.get("sales_order"))
		for row in doc.get("pieces") or []:
			_add(row.get("sales_order"))
	elif doc.doctype == "Glass Processing Job":
		for row in doc.get("inputs") or []:
			_add(row.get("sales_order"))
		for row in doc.get("outputs") or []:
			_add(row.get("sales_order"))
		if doc.get("cutting_job") and frappe.db.exists("Cutting Job", doc.cutting_job):
			cj = frappe.get_doc("Cutting Job", doc.cutting_job)
			for so_name in collect_document_sales_orders(cj):
				_add(so_name)
	elif doc.doctype == "Delivery Note":
		for row in doc.get("items") or []:
			_add(row.get("against_sales_order"))
	elif doc.doctype == "Sales Invoice":
		for row in doc.get("items") or []:
			# Lines already backed by a submitted Delivery Note passed delivery gating on the DN.
			if row.get("delivery_note"):
				continue
			_add(row.get("sales_order"))
	elif doc.doctype == "Stock Entry":
		for row in doc.get("items") or []:
			_add(row.get("gf_sales_order"))
		if doc.get("gf_cutting_job") and frappe.db.exists("Cutting Job", doc.gf_cutting_job):
			cj = frappe.get_doc("Cutting Job", doc.gf_cutting_job)
			for so_name in collect_document_sales_orders(cj):
				_add(so_name)
		if doc.get("gf_processing_job") and frappe.db.exists("Glass Processing Job", doc.gf_processing_job):
			gpj = frappe.get_doc("Glass Processing Job", doc.gf_processing_job)
			for so_name in collect_document_sales_orders(gpj):
				_add(so_name)

	return orders


def _format_gate_block_message(status: dict[str, Any], stage: str) -> str:
	currency = status["currency"]
	precision = status["precision"]
	so_name = status["sales_order"]

	if status.get("ambiguous_allocation"):
		return status.get("ambiguity_error") or _(
			"Cannot proceed for Sales Order {0} due to ambiguous invoice payment allocation."
		).format(so_name)

	if stage == STAGE_PRODUCTION:
		invalidation = status.get("production_override_invalidation")
		req_amt = fmt_money(status["production_required_amount"], precision=precision, currency=currency)
		req_pct = f"{flt(status['production_required_percentage'], 2):g}%"
		paid_amt = fmt_money(status["paid_amount"], precision=precision, currency=currency)
		shortfall = fmt_money(status["production_shortfall"], precision=precision, currency=currency)
		msg = _(
			"Production cannot begin for Sales Order {0}.<br><br>"
			"Required advance: {1} ({2})<br>"
			"Received: {3}<br>"
			"Remaining advance: {4}<br><br>"
			"Please record the outstanding payment or request an authorized manager override."
		).format(frappe.bold(so_name), frappe.bold(req_amt), req_pct, paid_amt, frappe.bold(shortfall))
	else:
		invalidation = status.get("delivery_override_invalidation")
		req_amt = fmt_money(status["delivery_required_amount"], precision=precision, currency=currency)
		req_pct = f"{flt(status['delivery_required_percentage'], 2):g}%"
		paid_amt = fmt_money(status["paid_amount"], precision=precision, currency=currency)
		shortfall = fmt_money(status["delivery_shortfall"], precision=precision, currency=currency)
		msg = _(
			"Delivery cannot proceed for Sales Order {0}.<br><br>"
			"Required payment: {1} ({2})<br>"
			"Received: {3}<br>"
			"Remaining payment: {4}<br><br>"
			"Full required payment of the complete Sales Order is required before any delivery. "
			"Please record the outstanding payment or request an authorized manager override."
		).format(frappe.bold(so_name), frappe.bold(req_amt), req_pct, paid_amt, frappe.bold(shortfall))

	if invalidation:
		msg = f"{msg}<br><br>{invalidation}"
	return msg


def _validate_stage_for_document(
	doc,
	stage: str,
	*,
	reference_doctype: str | None = None,
	reference_document: str | None = None,
	allow_consumed_override: bool = False,
	lock_override: bool = True,
) -> list[str]:
	"""Validate all linked Sales Orders independently for Production or Delivery stage.

	Returns list of override document names that should be consumed on_submit.
	"""
	settings = get_payment_control_settings()
	if not cint(settings.get("enable_payment_controls")):
		return []

	ref_dt = reference_doctype or doc.doctype
	ref_dn = reference_document or doc.name
	orders = collect_document_sales_orders(doc)
	overrides_to_consume: list[str] = []

	for so_name in orders:
		status = get_sales_order_payment_status(
			so_name,
			reference_doctype=ref_dt,
			reference_document=ref_dn,
			allow_consumed_override=allow_consumed_override,
			lock_override=lock_override,
		)
		if not status["payment_controls_applicable"]:
			continue

		if stage == STAGE_PRODUCTION:
			if not status["production_allowed"]:
				frappe.throw(_format_gate_block_message(status, STAGE_PRODUCTION))
			if status["production_override"] and status["production_override_name"]:
				overrides_to_consume.append(status["production_override_name"])
		else:
			if not status["delivery_allowed"]:
				frappe.throw(_format_gate_block_message(status, STAGE_DELIVERY))
			if status["delivery_override"] and status["delivery_override_name"]:
				overrides_to_consume.append(status["delivery_override_name"])

	return overrides_to_consume


def _consume_overrides_for_document(doc, stage: str) -> None:
	"""Atomically mark applicable Approved overrides as Consumed after target submit succeeds."""
	settings = get_payment_control_settings()
	if not cint(settings.get("enable_payment_controls")) or not cint(settings.get("allow_payment_overrides")):
		return

	override_names = getattr(doc.flags, "_gf_overrides_to_consume", None)
	if override_names is None:
		# Re-evaluate safely if flags were not populated (should normally be populated in before_submit)
		override_names = _validate_stage_for_document(
			doc,
			stage,
			allow_consumed_override=False,
			lock_override=True,
		)

	if not override_names:
		return

	now_ts = now_datetime()
	for ovr_name in sorted(set(override_names)):
		locked = frappe.db.sql(
			"""
			SELECT name, status, docstatus, reference_doctype, reference_document
			FROM `tabGlass Payment Override`
			WHERE name = %s
			FOR UPDATE
			""",
			(ovr_name,),
			as_dict=True,
		)
		if not locked:
			continue
		row = locked[0]
		if cint(row.docstatus) != 1 or row.status != "Approved":
			frappe.throw(
				_(
					"Glass Payment Override {0} is no longer available for consumption (current status: {1})."
				).format(ovr_name, row.status)
			)
		if row.reference_doctype != doc.doctype or row.reference_document != doc.name:
			frappe.throw(
				_("Glass Payment Override {0} is not scoped to {1} {2}.").format(
					ovr_name, doc.doctype, doc.name
				)
			)
		frappe.db.set_value(
			"Glass Payment Override",
			ovr_name,
			{
				"status": "Consumed",
				"consumed_by_doctype": doc.doctype,
				"consumed_by_document": doc.name,
				"consumed_on": now_ts,
			},
			update_modified=False,
		)


def validate_cutting_job_payment_before_submit(doc, method=None) -> None:
	"""Hook on Cutting Job.before_submit: enforce production advance gate."""
	if doc.doctype != "Cutting Job":
		return
	doc.flags._gf_overrides_to_consume = _validate_stage_for_document(
		doc,
		STAGE_PRODUCTION,
		allow_consumed_override=False,
		lock_override=True,
	)


def consume_cutting_job_payment_overrides(doc, method=None) -> None:
	"""Hook on Cutting Job.on_submit: consume approved Production overrides atomically."""
	if doc.doctype != "Cutting Job":
		return
	_consume_overrides_for_document(doc, STAGE_PRODUCTION)


def validate_processing_job_payment_before_submit(doc, method=None) -> None:
	"""Hook on Glass Processing Job.before_submit: enforce production advance gate."""
	if doc.doctype != "Glass Processing Job":
		return
	settings = get_payment_control_settings()
	if not cint(settings.get("enable_payment_controls")):
		return
	# When linked to a Cutting Job, honor that Cutting Job's already-consumed Production
	# override provided financial exposure has not worsened since approval.
	ref_dt = "Cutting Job" if doc.get("cutting_job") else None
	ref_dn = doc.get("cutting_job") or None
	_validate_stage_for_document(
		doc,
		STAGE_PRODUCTION,
		reference_doctype=ref_dt,
		reference_document=ref_dn,
		allow_consumed_override=bool(ref_dn),
		lock_override=False,
	)


def validate_cutting_stock_entry_payment_before_submit(doc, method=None) -> None:
	"""Hook on Stock Entry.before_submit: block Cutting/Processing Repack bypass when payment was lost."""
	if doc.doctype != "Stock Entry":
		return
	is_cutting_repack = (
		doc.get("gf_glass_stock_flow") == "Raw to Cut WIP"
		or (
			bool(doc.get("gf_cutting_job"))
			and doc.get("stock_entry_type") == GLASS_CUTTING_REPACK_STOCK_ENTRY_TYPE
		)
	)
	is_processing_repack = (
		doc.get("gf_glass_stock_flow") == "Cut WIP to Final"
		or (
			bool(doc.get("gf_processing_job"))
			and doc.get("stock_entry_type") == GLASS_PROCESSING_REPACK_STOCK_ENTRY_TYPE
		)
	)
	if not (is_cutting_repack or is_processing_repack):
		return

	settings = get_payment_control_settings()
	if not cint(settings.get("enable_payment_controls")):
		return

	orders = collect_document_sales_orders(doc)
	if not orders:
		# A cutting or processing repack without any identifiable Sales Order cannot bypass payment controls.
		stage_label = "Cutting" if is_cutting_repack else "Processing"
		frappe.throw(
			_(
				"{0} stock movement {1} has no linked Sales Order. "
				"Production must be linked to an eligible Sales Order while Payment Controls are enabled."
			).format(stage_label, doc.name or "")
		)

	# Re-evaluate against the linked Cutting Job (directly or via Processing Job), allowing its
	# already-consumed Production override as long as the financial exposure has not worsened.
	cutting_job_name = doc.get("gf_cutting_job") or None
	if not cutting_job_name and doc.get("gf_processing_job") and frappe.db.exists("Glass Processing Job", doc.gf_processing_job):
		cutting_job_name = frappe.db.get_value("Glass Processing Job", doc.gf_processing_job, "cutting_job") or None
	ref_dt = "Cutting Job" if cutting_job_name else None
	ref_dn = cutting_job_name or None
	_validate_stage_for_document(
		doc,
		STAGE_PRODUCTION,
		reference_doctype=ref_dt,
		reference_document=ref_dn,
		allow_consumed_override=bool(ref_dn),
		lock_override=False,
	)


def _row_is_glass_delivery_item(row) -> bool:
	if cint(row.get("gf_is_glass_item")) or cint(row.get("gf_from_glass_specification")):
		return True
	item_code = row.get("item_code")
	if not item_code:
		return False
	return item_role(item_code) == "Final"


def validate_delivery_payment_before_submit(doc, method=None) -> None:
	"""Hook on Delivery Note.before_submit and Sales Invoice.before_submit (update_stock=1)."""
	if doc.doctype == "Sales Invoice":
		if not cint(doc.get("update_stock")):
			return
	elif doc.doctype != "Delivery Note":
		return

	if cint(doc.get("is_return")):
		return

	settings = get_payment_control_settings()
	if not cint(settings.get("enable_payment_controls")):
		return

	# Block direct glass delivery without a source Sales Order
	for row in doc.get("items") or []:
		if doc.doctype == "Sales Invoice" and row.get("delivery_note"):
			continue
		so_ref = row.get("against_sales_order") if doc.doctype == "Delivery Note" else row.get("sales_order")
		if not so_ref and _row_is_glass_delivery_item(row):
			frappe.throw(
				_(
					"{0} row {1}: Direct glass delivery of {2} without a linked Sales Order is blocked "
					"while Payment Controls are enabled."
				).format(doc.doctype, row.idx, frappe.bold(row.item_code))
			)

	doc.flags._gf_overrides_to_consume = _validate_stage_for_document(
		doc,
		STAGE_DELIVERY,
		allow_consumed_override=False,
		lock_override=True,
	)


def consume_delivery_payment_overrides(doc, method=None) -> None:
	"""Hook on Delivery Note.on_submit and Sales Invoice.on_submit (update_stock=1)."""
	if doc.doctype == "Sales Invoice" and not cint(doc.get("update_stock")):
		return
	if doc.doctype not in ("Delivery Note", "Sales Invoice"):
		return
	if cint(doc.get("is_return")):
		return
	_consume_overrides_for_document(doc, STAGE_DELIVERY)


# ---------------------------------------------------------------------------
# 6. Permission-Safe API Endpoints & UX Helpers
# ---------------------------------------------------------------------------


def _mask_status_for_user(status: dict[str, Any], *, show_financials: bool) -> dict[str, Any]:
	"""Return a permission-safe copy of payment status for Desk display."""
	out = dict(status)
	out["financial_details_visible"] = show_financials

	if status.get("ambiguous_allocation"):
		out["production_status"] = "Blocked"
		out["delivery_status"] = "Blocked"
		out["indicator"] = "red"
	elif not status["payment_controls_applicable"]:
		out["production_status"] = "Not Applicable"
		out["delivery_status"] = "Not Applicable"
		out["indicator"] = "green"
	else:
		if status["production_shortfall"] <= 0:
			out["production_status"] = "Allowed"
		elif status["production_override"]:
			out["production_status"] = "Authorized Exception"
		else:
			out["production_status"] = "Payment Required"

		if status["delivery_shortfall"] <= 0:
			out["delivery_status"] = "Allowed"
		elif status["delivery_override"]:
			out["delivery_status"] = "Authorized Exception"
		else:
			out["delivery_status"] = "Payment Required"

		if out["delivery_status"] == "Allowed":
			out["indicator"] = "green"
		elif out["production_status"] == "Authorized Exception" or out["delivery_status"] == "Authorized Exception":
			out["indicator"] = "blue"
		else:
			out["indicator"] = "orange"

	if not show_financials:
		for field in (
			"order_total",
			"paid_amount",
			"direct_advance_paid",
			"invoiced_paid",
			"remaining_amount",
			"production_required_amount",
			"production_shortfall",
			"delivery_required_amount",
			"delivery_shortfall",
		):
			out[field] = None
	return out


@frappe.whitelist()
def get_sales_order_payment_status_api(
	sales_order: str,
	reference_doctype: str | None = None,
	reference_document: str | None = None,
) -> dict[str, Any]:
	"""Whitelisted, permission-checked Sales Order payment status endpoint."""
	so_doc = frappe.get_doc("Sales Order", sales_order)
	require_doc_permission(so_doc, "read")
	status = get_sales_order_payment_status(
		sales_order,
		reference_doctype=reference_doctype,
		reference_document=reference_document,
		allow_consumed_override=True,
	)
	return _mask_status_for_user(status, show_financials=can_view_payment_financials())


@frappe.whitelist()
def get_document_payment_status(doctype: str, name: str) -> dict[str, Any]:
	"""Single batched payment-status payload for Sales Order, Cutting Job, or Delivery Note forms."""
	if doctype not in ("Sales Order", "Cutting Job", "Delivery Note"):
		frappe.throw(_("Payment status view is not supported for {0}.").format(doctype))

	doc = frappe.get_doc(doctype, name)
	require_doc_permission(doc, "read")

	settings = get_payment_control_settings()
	enabled = bool(cint(settings.enable_payment_controls))
	show_financials = can_view_payment_financials()
	can_approve = can_approve_payment_override(settings)
	can_request = bool(
		enabled
		and cint(settings.allow_payment_overrides)
		and frappe.has_permission("Glass Payment Override", "create")
	)

	orders = collect_document_sales_orders(doc)
	ref_dt = doctype if doctype in ("Cutting Job", "Delivery Note") else None
	ref_dn = name if ref_dt else None
	stage = STAGE_PRODUCTION if doctype == "Cutting Job" else STAGE_DELIVERY if doctype == "Delivery Note" else None

	statuses: list[dict[str, Any]] = []
	for so_name in orders:
		raw = get_sales_order_payment_status(
			so_name,
			reference_doctype=ref_dt,
			reference_document=ref_dn,
			allow_consumed_override=True,
		)
		statuses.append(_mask_status_for_user(raw, show_financials=show_financials))

	# Fetch existing overrides for this document / its linked Sales Orders in one query
	override_filters: dict[str, Any] = {}
	if ref_dt and ref_dn:
		override_filters = {"reference_doctype": ref_dt, "reference_document": ref_dn}
	elif orders:
		override_filters = {"sales_order": ["in", orders]}

	overrides = []
	if override_filters and frappe.db.exists("DocType", "Glass Payment Override"):
		ovr_rows = frappe.get_all(
			"Glass Payment Override",
			filters=override_filters,
			fields=[
				"name",
				"sales_order",
				"override_stage",
				"reference_doctype",
				"reference_document",
				"status",
				"docstatus",
				"reason",
				"requested_by",
				"approved_by",
				"approved_on",
				"consumed_by_document",
				"shortfall_at_approval",
				"currency",
			],
			order_by="creation desc",
			limit=20,
		)
		for r in ovr_rows:
			entry = dict(r)
			if not show_financials:
				entry["shortfall_at_approval"] = None
			overrides.append(entry)

	applicable = any(s["payment_controls_applicable"] for s in statuses)

	# Compute overall banner indicator
	if not enabled or not applicable:
		overall = "green"
	elif any(s["ambiguous_allocation"] for s in statuses):
		overall = "red"
	elif stage == STAGE_PRODUCTION:
		if any(s["payment_controls_applicable"] and not s["production_allowed"] for s in statuses):
			overall = "orange"
		elif any(s["production_override"] for s in statuses):
			overall = "blue"
		else:
			overall = "green"
	elif stage == STAGE_DELIVERY:
		if any(s["payment_controls_applicable"] and not s["delivery_allowed"] for s in statuses):
			overall = "orange"
		elif any(s["delivery_override"] for s in statuses):
			overall = "blue"
		else:
			overall = "green"
	else:
		# Sales Order view
		s0 = statuses[0] if statuses else None
		overall = s0["indicator"] if s0 else "green"

	return {
		"doctype": doctype,
		"name": name,
		"docstatus": cint(doc.docstatus),
		"enabled": enabled,
		"applicable": applicable,
		"allow_payment_overrides": bool(cint(settings.allow_payment_overrides)),
		"financial_details_visible": show_financials,
		"can_request_override": can_request,
		"can_approve_override": can_approve,
		"stage": stage,
		"overall_indicator": overall,
		"orders": statuses,
		"overrides": overrides,
	}


@frappe.whitelist()
def request_payment_override(
	sales_order: str,
	override_stage: str,
	reference_doctype: str,
	reference_document: str,
	reason: str,
) -> dict[str, Any]:
	"""Create a Draft Glass Payment Override request after validating permissions and target link."""
	settings = get_payment_control_settings()
	if not cint(settings.enable_payment_controls):
		frappe.throw(_("Payment Controls are currently disabled in Glass Factory Settings."))
	if not cint(settings.allow_payment_overrides):
		frappe.throw(_("Manager payment overrides are disabled in Glass Factory Settings."))

	if not frappe.has_permission("Glass Payment Override", "create"):
		frappe.throw(_("You do not have permission to request a payment override."), frappe.PermissionError)

	target = frappe.get_doc(reference_doctype, reference_document)
	require_doc_permission(target, "read")
	so = frappe.get_doc("Sales Order", sales_order)
	require_doc_permission(so, "read")

	ovr = frappe.new_doc("Glass Payment Override")
	ovr.sales_order = sales_order
	ovr.override_stage = override_stage
	ovr.reference_doctype = reference_doctype
	ovr.reference_document = reference_document
	ovr.reason = reason
	ovr.insert()
	return {
		"name": ovr.name,
		"status": ovr.status,
		"message": _("Payment Override request {0} created and awaiting manager approval.").format(ovr.name),
	}


@frappe.whitelist()
def approve_payment_override(override_name: str) -> dict[str, Any]:
	"""Approve (submit) a pending Glass Payment Override as an authorized manager."""
	settings = get_payment_control_settings()
	assert_override_approver(settings)
	ovr = frappe.get_doc("Glass Payment Override", override_name)
	require_doc_permission(ovr, "submit")
	if ovr.docstatus != 0:
		frappe.throw(_("Glass Payment Override {0} is already {1}.").format(ovr.name, ovr.status))
	ovr.submit()
	ovr.reload()
	return {
		"name": ovr.name,
		"status": ovr.status,
		"approved_by": ovr.approved_by,
		"message": _("Payment Override {0} approved.").format(ovr.name),
	}

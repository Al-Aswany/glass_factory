"""Permission checks for Glass Factory mutations.

Stock Entry inserts still use ignore_permissions because cutting and processing
operators are not given Stock Entry DocPerms. That bypass runs only after the
job write permission and an explicit role check succeed.
"""

from __future__ import annotations

import frappe
from frappe import _

from glass_factory.glass_factory.permissions import GLASS_APP_ROLES

CUTTING_STOCK_ROLES = (
	"System Manager",
	"Glass Manager",
	"Glass Stock User",
	"Glass Cutting Operator",
)
PROCESSING_STOCK_ROLES = (
	"System Manager",
	"Glass Manager",
	"Glass Stock User",
	"Glass Processing Operator",
)


COST_VIEW_ROLES = ("System Manager", "Glass Manager", "Glass Production Planner")
OPTIMIZATION_PLANNER_ROLES = ("System Manager", "Glass Manager", "Glass Production Planner")
EXECUTION_OPERATOR_ROLES = (
	"System Manager",
	"Glass Manager",
	"Glass Production Planner",
	"Glass Cutting Operator",
)
EXECUTION_REOPEN_ROLES = ("System Manager", "Glass Manager", "Glass Production Planner")


def can_view_costs() -> bool:
	"""Internal costs and margins are for authorized internal users only."""
	if frappe.session.user == "Administrator":
		return True
	return bool(set(frappe.get_roles()).intersection(COST_VIEW_ROLES))


def can_manage_optimization() -> bool:
	"""Generating, approving, applying, and clearing cutting plans requires planner/manager role."""
	if frappe.session.user == "Administrator":
		return True
	return bool(set(frappe.get_roles()).intersection(OPTIMIZATION_PLANNER_ROLES))


def can_record_execution() -> bool:
	"""Initializing, recording breakage/remnants, and confirming execution."""
	if frappe.session.user == "Administrator":
		return True
	return bool(set(frappe.get_roles()).intersection(EXECUTION_OPERATOR_ROLES))


def can_reopen_execution() -> bool:
	"""Reopening a confirmed cutting execution requires planner/manager role."""
	if frappe.session.user == "Administrator":
		return True
	return bool(set(frappe.get_roles()).intersection(EXECUTION_REOPEN_ROLES))


def require_optimization_planner_access(doc=None, *, ptype: str = "write") -> None:
	"""Require planner/manager role and optional document write permission."""
	if not can_manage_optimization():
		frappe.throw(
			_("You do not have permission to manage cutting optimization plans."),
			frappe.PermissionError,
		)
	if doc is not None:
		require_doc_permission(doc, ptype)


def require_execution_access(doc=None, *, ptype: str = "write") -> None:
	"""Require execution role and optional document write permission."""
	if not can_record_execution():
		frappe.throw(
			_("You do not have permission to record or confirm actual cutting execution."),
			frappe.PermissionError,
		)
	if doc is not None:
		require_doc_permission(doc, ptype)


def require_execution_reopen_access(doc=None, *, ptype: str = "write") -> None:
	"""Require planner/manager role and optional document write permission to reopen execution."""
	if not can_reopen_execution():
		frappe.throw(
			_("You do not have permission to reopen confirmed cutting execution."),
			frappe.PermissionError,
		)
	if doc is not None:
		require_doc_permission(doc, ptype)


def require_cost_access() -> None:
	if not can_view_costs():
		frappe.throw(
			_("You do not have permission to view internal glass costs."),
			frappe.PermissionError,
		)


def require_doc_permission(doc, ptype: str, message: str | None = None) -> None:
	"""Require ptype on this document, including company user permissions."""
	if frappe.has_permission(doc.doctype, ptype, doc=doc):
		return
	frappe.throw(
		message or _("You do not have permission to {0} {1} {2}.").format(ptype, doc.doctype, doc.name),
		frappe.PermissionError,
	)


def require_doctype_permission(doctype: str, ptype: str, *, company: str | None = None, message: str | None = None) -> None:
	probe = frappe.new_doc(doctype)
	if company and probe.meta.has_field("company"):
		probe.company = company
	if frappe.has_permission(doctype, ptype, doc=probe):
		return
	frappe.throw(
		message or _("You do not have permission to {0} {1}.").format(ptype, doctype),
		frappe.PermissionError,
	)


def has_stock_movement_authority(job, flow: str) -> bool:
	"""Return True if the caller may post Glass Factory stock for ``job`` and ``flow``.

	Supports both:
	- Operators/managers with ``write`` permission on the job (e.g. Glass Cutting Operator
	  on Cutting Job, Glass Processing Operator on Glass Processing Job, Glass Manager).
	- Glass Stock User, who holds read-only access on jobs plus real Stock Entry
	  create/submit permissions scoped to the job's company.
	"""
	if frappe.session.user == "Administrator":
		return True
	allowed = set(CUTTING_STOCK_ROLES if flow == "Raw to Cut WIP" else PROCESSING_STOCK_ROLES)
	if not set(frappe.get_roles()).intersection(allowed):
		return False
	if frappe.has_permission(job.doctype, "write", doc=job):
		return True
	if not frappe.has_permission(job.doctype, "read", doc=job):
		return False
	company = job.get("company") if hasattr(job, "get") else getattr(job, "company", None)
	se_probe = None
	if hasattr(frappe, "new_doc"):
		try:
			se_probe = frappe.new_doc("Stock Entry")
			if company and hasattr(se_probe, "meta") and se_probe.meta.has_field("company"):
				se_probe.company = company
		except Exception:
			se_probe = None
	if se_probe is not None:
		return bool(
			frappe.has_permission("Stock Entry", "create", doc=se_probe)
			and frappe.has_permission("Stock Entry", "submit", doc=se_probe)
		)
	return bool(
		frappe.has_permission("Stock Entry", "create")
		and frappe.has_permission("Stock Entry", "submit")
	)


def require_stock_movement_authority(job, flow: str) -> None:
	"""Authorize stock movement creation/submission for a readable job and valid role."""
	require_doc_permission(job, "read")
	if has_stock_movement_authority(job, flow):
		return
	frappe.throw(
		_("You do not have permission to post stock for {0} {1}.").format(job.doctype, job.name),
		frappe.PermissionError,
	)


def require_glass_document_write(doctype: str, name: str):
	doc = frappe.get_doc(doctype, name)
	if cint_docstatus_cancelled(doc):
		frappe.throw(_("{0} {1} is cancelled.").format(doctype, name))
	require_doc_permission(doc, "write")
	return doc


def cint_docstatus_cancelled(doc) -> bool:
	return int(doc.docstatus or 0) == 2


def require_logged_in_glass_user() -> None:
	if frappe.session.user == "Administrator":
		return
	if frappe.session.user in (None, "Guest"):
		frappe.throw(_("Login required."), frappe.PermissionError)
	roles = set(frappe.get_roles())
	if "System Manager" in roles or roles.intersection(GLASS_APP_ROLES):
		return
	frappe.throw(_("You do not have permission to use Glass Factory."), frappe.PermissionError)

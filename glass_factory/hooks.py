app_name = "glass_factory"
app_title = "Glass Factory"
app_publisher = "Mahmoud Hussein"
app_description = "Glass cutting, processing, and inventory for ERPNext"
app_email = "mahmudhussain2001ab@gmail.com"
app_license = "mit"

fixtures = []

# Apps
# ------------------

# required_apps = []

# Each item in the list will be shown as an app in the apps page
add_to_apps_screen = [
	{
		"name": "glass_factory",
		"title": "Glass Factory",
		"route": "/app/glass-factory",
		"has_permission": "glass_factory.glass_factory.permissions.has_app_permission",
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/glass_factory/css/glass_factory.css"
app_include_js = "glass_factory.bundle.js"

# include js, css files in header of web template
# web_include_css = "/assets/glass_factory/css/glass_factory.css"
# web_include_js = "/assets/glass_factory/js/glass_factory.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "glass_factory/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	"Customer": "public/js/customer_glass.js",
	"Delivery Note": "public/js/delivery_note_glass.js",
	"Item": "public/js/item_glass.js",
	"Quotation": "public/js/quotation_glass.js",
	"Sales Order": "public/js/sales_order_glass.js",
	"Stock Entry": "public/js/stock_entry_glass.js",
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "glass_factory/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "glass_factory.utils.jinja_methods",
# 	"filters": "glass_factory.utils.jinja_filters"
# }

# Installation
# ------------

before_install = "glass_factory.install.before_install"
after_install = "glass_factory.install.after_install"
after_migrate = [
	"glass_factory.legacy_reference.ensure_legacy_references",
	"glass_factory.install.sync_glass_report_permissions",
	"glass_factory.install.sync_cancelled_job_statuses",
]

# Uninstallation
# ------------

# before_uninstall = "glass_factory.uninstall.before_uninstall"
# after_uninstall = "glass_factory.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "glass_factory.utils.before_app_install"
# after_app_install = "glass_factory.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "glass_factory.utils.before_app_uninstall"
# after_app_uninstall = "glass_factory.utils.after_app_uninstall"

# Build
# ------------------
# To hook into the build process

# after_build = "glass_factory.build.after_build"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "glass_factory.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# Document Events
# ---------------
# Hook on document methods and events

doc_events = {
	"Customer": {
		"validate": "glass_factory.glass_factory.payment_controls.validate_customer_payment_policy",
	},
	"Glass Product Specification": {
		"on_update": "glass_factory.glass_factory.design_attachments.on_glass_product_specification_save",
		"on_update_after_submit": "glass_factory.glass_factory.design_attachments.on_glass_product_specification_save",
		"on_submit": "glass_factory.glass_factory.design_attachments.on_glass_product_specification_save",
	},
	"Quotation": {
		"before_validate": [
			"glass_factory.glass_factory.selling_validations.resolve_glass_items",
			"glass_factory.glass_factory.selling_uom.snap_area_quantities",
		],
		"validate": [
			"glass_factory.glass_factory.selling_uom.snap_stock_quantities",
			"glass_factory.glass_factory.spec_transaction.mark_transaction_rate_overrides",
			"glass_factory.glass_factory.selling_validations.validate_commercial_glass_rows",
		],
		"before_submit": "glass_factory.glass_factory.selling_validations.validate_glass_selling_document",
		"on_update": "glass_factory.glass_factory.design_attachments.on_document_update_sync_design_attachments",
	},
	"Sales Order": {
		"before_insert": "glass_factory.glass_factory.selling_validations.reset_new_sales_order_production_fields",
		"before_validate": [
			"glass_factory.glass_factory.selling_validations.resolve_glass_items",
			"glass_factory.glass_factory.selling_uom.snap_area_quantities",
		],
		"validate": [
			"glass_factory.glass_factory.selling_validations.resolve_glass_items",
			"glass_factory.glass_factory.selling_uom.snap_stock_quantities",
			"glass_factory.glass_factory.spec_transaction.mark_transaction_rate_overrides",
			"glass_factory.glass_factory.selling_validations.validate_commercial_glass_rows",
			"glass_factory.glass_factory.payment_controls.validate_sales_order_payment_policy",
		],
		"before_submit": [
			"glass_factory.glass_factory.selling_validations.validate_glass_selling_document",
			"glass_factory.glass_factory.payment_controls.snapshot_sales_order_payment_policy",
		],
		"on_cancel": "glass_factory.glass_factory.payment_controls.handle_sales_order_before_cancel_payment_overrides",
		"before_update_after_submit": "glass_factory.glass_factory.payment_controls.validate_sales_order_payment_policy",
		"on_update": "glass_factory.glass_factory.design_attachments.on_document_update_sync_design_attachments",
	},
	"Cutting Job": {
		"before_submit": "glass_factory.glass_factory.payment_controls.validate_cutting_job_payment_before_submit",
		"on_submit": "glass_factory.glass_factory.payment_controls.consume_cutting_job_payment_overrides",
		"on_update": "glass_factory.glass_factory.design_attachments.on_document_update_sync_design_attachments",
	},
	"Glass Processing Job": {
		"before_submit": "glass_factory.glass_factory.payment_controls.validate_processing_job_payment_before_submit",
		"on_update": "glass_factory.glass_factory.design_attachments.on_document_update_sync_design_attachments",
	},
	"Delivery Note": {
		"before_validate": "glass_factory.glass_factory.selling_uom.snap_area_quantities",
		"validate": [
			"glass_factory.glass_factory.selling_uom.snap_stock_quantities",
			"glass_factory.glass_factory.selling_validations.validate_delivery_note",
			"glass_factory.glass_factory.delivery_batch.resolve_delivery_note_glass_batches",
		],
		"before_submit": [
			"glass_factory.glass_factory.delivery_batch.resolve_delivery_note_glass_batches",
			"glass_factory.glass_factory.payment_controls.validate_delivery_payment_before_submit",
		],
		"on_submit": [
			"glass_factory.glass_factory.selling_validations.on_delivery_note_submit",
			"glass_factory.glass_factory.payment_controls.consume_delivery_payment_overrides",
		],
		"on_cancel": "glass_factory.glass_factory.selling_validations.on_delivery_note_submit",
	},
	"Sales Invoice": {
		"before_validate": "glass_factory.glass_factory.selling_uom.snap_area_quantities",
		"validate": [
			"glass_factory.glass_factory.selling_uom.snap_stock_quantities",
			"glass_factory.glass_factory.selling_validations.validate_delivery_note",
		],
		"before_submit": "glass_factory.glass_factory.payment_controls.validate_delivery_payment_before_submit",
		"on_submit": [
			"glass_factory.glass_factory.selling_validations.on_delivery_note_submit",
			"glass_factory.glass_factory.payment_controls.consume_delivery_payment_overrides",
		],
		"on_cancel": "glass_factory.glass_factory.selling_validations.on_delivery_note_submit",
	},
	"Stock Entry": {
		"before_validate": "glass_factory.glass_factory.stock_entry_hooks.prepare_glass_stock_entry",
		"validate": "glass_factory.glass_factory.selling_validations.validate_stock_entry",
		"before_submit": [
			"glass_factory.glass_factory.stock_entry_hooks.before_submit_glass_stock_entry",
			"glass_factory.glass_factory.payment_controls.validate_cutting_stock_entry_payment_before_submit",
		],
		"on_submit": "glass_factory.glass_factory.stock_entry_hooks.on_submit_glass_stock_entry",
		"before_cancel": "glass_factory.glass_factory.stock_entry_hooks.before_cancel_glass_stock_entry",
		"on_cancel": "glass_factory.glass_factory.stock_entry_hooks.on_cancel_glass_stock_entry",
	},
	"Batch": {
		"before_save": "glass_factory.glass_factory.batch_hooks.compute_area",
	},
	"Item": {
		"validate": "glass_factory.glass_factory.item_glass_hooks.validate_glass_item",
	},
}

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"glass_factory.tasks.all"
# 	],
# 	"daily": [
# 		"glass_factory.tasks.daily"
# 	],
# 	"hourly": [
# 		"glass_factory.tasks.hourly"
# 	],
# 	"weekly": [
# 		"glass_factory.tasks.weekly"
# 	],
# 	"monthly": [
# 		"glass_factory.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "glass_factory.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# Glass repack rates are derived from the consumed rows every time ERPNext recalculates the
# Stock Entry (save, posting, and re-valuation after a Landed Cost Voucher).
extend_doctype_class = {
	"Stock Entry": ["glass_factory.glass_factory.stock_valuation.GlassStockEntryMixin"],
}

# Overriding Methods
# ------------------------------
#
override_whitelisted_methods = {
	"frappe.desk.form.linked_with.get_submitted_linked_docs": "glass_factory.glass_factory.manufacturing_cancellation.get_submitted_linked_docs",
	"frappe.desk.form.linked_with.cancel_all_linked_docs": "glass_factory.glass_factory.manufacturing_cancellation.cancel_all_linked_docs",
}
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "glass_factory.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["glass_factory.utils.before_request"]
# after_request = ["glass_factory.utils.after_request"]

# Job Events
# ----------
# before_job = ["glass_factory.utils.before_job"]
# after_job = ["glass_factory.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"glass_factory.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []


import os
from contextlib import contextmanager
from typing import TYPE_CHECKING

import click
import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from payments.types import PSLName

if TYPE_CHECKING:
	from frappe.model.document import Document

	from payments.controllers import PaymentController
	from payments.payments.doctype.payment_session_log.payment_session_log import (
		PaymentSessionLog,
	)

# Key used to identify the payment session on the frappe/erpnext side across its lifecycle
PAYMENT_SESSION_REF_KEY = "s"


def validate_integration_request(docname: str | None):
	if frappe.db.get_value("Integration Request", docname, "status") == "Cancelled":
		frappe.throw(_("Expired Token"))


def get_payment_gateway_controller(payment_gateway: str) -> "Document":
	"""Return the payment gateway controller settings document instance.

	This function always returns a Document **instance** (never a class).

	The returned instance is the settings document for the gateway (e.g., "Stripe Settings"),
	which may or may not inherit from PaymentController:
	- V2 gateways: Instance of a Document subclass that inherits from PaymentController
	- V1 gateways: Instance of a Document subclass that does NOT inherit from PaymentController

	Use `is_v2_gateway()` to check if a gateway implements the PaymentController interface.

	Args:
	        payment_gateway: The name of the Payment Gateway document

	Returns:
	        Document instance of the gateway's settings DocType

	Raises:
	        frappe.ValidationError: If the gateway settings document is not found
	"""
	gateway = frappe.get_doc("Payment Gateway", payment_gateway)
	if gateway.gateway_controller is None:
		try:
			return frappe.get_doc(f"{payment_gateway} Settings")
		except Exception:
			frappe.throw(_("{0} Settings not found").format(payment_gateway))
	else:
		try:
			return frappe.get_doc(gateway.gateway_settings, gateway.gateway_controller)
		except Exception:
			frappe.throw(_("{0} Settings not found").format(payment_gateway))


def is_v2_gateway(payment_gateway: str) -> bool:
	"""Check if a payment gateway implements the PaymentController interface (v2).

	This function safely determines whether a gateway uses the new PaymentController
	architecture (v2) or the legacy architecture (v1). Use this to conditionally
	choose the appropriate payment flow.

	The check is defensive and handles both edge cases:
	- If controller is a class: uses issubclass()
	- If controller is an instance: uses isinstance()

	Note: get_payment_gateway_controller() always returns an instance, but this
	defensive check is maintained for API robustness.

	Args:
	        payment_gateway: The name of the Payment Gateway document

	Returns:
	        True if the gateway implements PaymentController (v2), False otherwise.
	        Returns False if the gateway doesn't exist or PaymentController cannot be imported.
	"""
	if not payment_gateway:
		return False

	try:
		from payments.controllers import PaymentController
	except ImportError:
		return False

	try:
		controller = get_payment_gateway_controller(payment_gateway)
	except Exception:
		return False

	# Defensive check: handle both class and instance (even though the function
	# currently always returns an instance, this ensures API robustness)
	if isinstance(controller, type):
		return issubclass(controller, PaymentController)
	return isinstance(controller, PaymentController)


@frappe.whitelist(allow_guest=True, xss_safe=True)
def get_checkout_url(**kwargs):
	try:
		if kwargs.get("payment_gateway"):
			doc = get_payment_gateway_controller(kwargs.get("payment_gateway"))
			return doc.get_payment_url(**kwargs)
		else:
			raise Exception
	except Exception:
		frappe.respond_as_web_page(
			_("Something went wrong"),
			_(
				"Looks like something is wrong with this site's payment gateway configuration. No payment has been made."
			),
			indicator_color="red",
			http_status_code=frappe.ValidationError.http_status_code,
		)


def create_payment_gateway(gateway, settings=None, controller=None):
	# NOTE: we don't translate Payment Gateway name because it is an internal doctype
	if not frappe.db.exists("Payment Gateway", gateway):
		payment_gateway = frappe.get_doc(
			{
				"doctype": "Payment Gateway",
				"gateway": gateway,
				"gateway_settings": settings,
				"gateway_controller": controller,
			}
		)
		payment_gateway.insert(ignore_permissions=True)


def after_install():
	add_payment_gateway_account_child_columns()
	make_custom_fields()
	make_payments_erpnext_custom_fields()


def add_payment_gateway_account_child_columns():
	# an old ERPNext table has no child columns, and syncing a doctype doesn't add them to an existing table
	frappe.get_doc("DocType", "Payment Gateway Account").add_child_table_fields()
	frappe.db.updatedb("Payment Gateway Account")


def make_custom_fields():
	if not frappe.get_meta("Web Form").has_field("payments_tab"):
		click.secho("* Installing Payment Custom Fields in Web Form")

		create_custom_fields(
			{
				"Web Form": [
					{
						"fieldname": "payments_tab",
						"fieldtype": "Tab Break",
						"label": "Payments",
						"insert_after": "custom_css",
					},
					{
						"default": "0",
						"fieldname": "accept_payment",
						"fieldtype": "Check",
						"label": "Accept Payment",
						"insert_after": "payments",
					},
					{
						"depends_on": "accept_payment",
						"fieldname": "payment_gateway",
						"fieldtype": "Link",
						"label": "Payment Gateway",
						"options": "Payment Gateway",
						"insert_after": "accept_payment",
					},
					{
						"default": "Buy Now",
						"depends_on": "accept_payment",
						"fieldname": "payment_button_label",
						"fieldtype": "Data",
						"label": "Button Label",
						"insert_after": "payment_gateway",
					},
					{
						"depends_on": "accept_payment",
						"fieldname": "payment_button_help",
						"fieldtype": "Text",
						"label": "Button Help",
						"insert_after": "payment_button_label",
					},
					{
						"fieldname": "payments_cb",
						"fieldtype": "Column Break",
						"insert_after": "payment_button_help",
					},
					{
						"default": "0",
						"depends_on": "accept_payment",
						"fieldname": "amount_based_on_field",
						"fieldtype": "Check",
						"label": "Amount Based On Field",
						"insert_after": "payments_cb",
					},
					{
						"depends_on": "eval:doc.accept_payment && doc.amount_based_on_field",
						"fieldname": "amount_field",
						"fieldtype": "Select",
						"label": "Amount Field",
						"insert_after": "amount_based_on_field",
					},
					{
						"depends_on": "eval:doc.accept_payment && !doc.amount_based_on_field",
						"fieldname": "amount",
						"fieldtype": "Currency",
						"label": "Amount",
						"insert_after": "amount_field",
					},
					{
						"depends_on": "accept_payment",
						"fieldname": "currency",
						"fieldtype": "Link",
						"label": "Currency",
						"options": "Currency",
						"insert_after": "amount",
					},
				]
			}
		)

		frappe.clear_cache(doctype="Web Form")


def make_payments_erpnext_custom_fields():
	apps = frappe.get_installed_apps()
	if "erpnext" not in apps or "payments" not in apps:
		return

	custom_fields = get_payments_erpnext_custom_fields()

	for doctype, fields in custom_fields.items():
		click.secho(f"* Installing Payments Custom Fields in {doctype}")

		# these fields need both apps, and uninstalling an app deletes the fields tagged with its module
		module = "Payments" if doctype in ("Subscription Plan", "Payment Request") else "Accounts"
		for field in fields:
			field["module"] = module

	create_custom_fields(custom_fields)


def get_payments_erpnext_custom_fields():
	return {
		"GoCardless Mandate": [
			{
				"fieldname": "customer",
				"fieldtype": "Link",
				"in_list_view": 1,
				"label": "Customer",
				"options": "Customer",
				"reqd": 1,
				"insert_after": "disabled",
			}
		],
		"Payment Gateway Account": [
			{
				"fieldname": "company",
				"fieldtype": "Link",
				"in_list_view": 1,
				"label": "Company",
				"options": "Company",
				"reqd": 1,
				"insert_after": "section_break_1",
			},
			{
				"fieldname": "payment_account",
				"fieldtype": "Link",
				"in_list_view": 1,
				"label": "Payment Account",
				"options": "Account",
				"reqd": 1,
				"insert_after": "company",
			},
		],
		"Payment Gateway": [
			{
				"fieldname": "pga_section",
				"fieldtype": "Section Break",
				"insert_after": "gateway_controller",
			},
			{
				"fieldname": "payment_gateway_account",
				"fieldtype": "Table",
				"label": "Payment Gateway Account",
				"options": "Payment Gateway Account",
				"insert_after": "pga_section",
			},
		],
		"Subscription Plan": [
			{
				"fieldname": "payment_gateway",
				"fieldtype": "Link",
				"label": "Payment Gateway",
				"options": "Payment Gateway",
				"insert_after": "column_break_16",
			},
			{
				"fieldname": "payment_account",
				"fieldtype": "Link",
				"label": "Payment Account",
				"options": "Account",
				"insert_after": "payment_gateway",
			},
		],
		"Payment Request": [
			{
				"fieldname": "payment_details_section",
				"fieldtype": "Section Break",
				"label": "Payment Gateway Details",
				"collapsible": 1,
				"collapsible_depends_on": "doc.payment_gateway",
				"depends_on": "eval: doc.payment_request_type == 'Inward'",
				"insert_after": "mute_email",
			},
			{
				"fieldname": "payment_gateway",
				"fieldtype": "Link",
				"label": "Payment Gateway",
				"options": "Payment Gateway",
				"insert_after": "payment_details_section",
			},
			{
				"fieldname": "payment_account",
				"fieldtype": "Link",
				"label": "Payment Account",
				"options": "Account",
				"mandatory_depends_on": "eval: doc.payment_gateway",
				"insert_after": "payment_gateway",
			},
			{
				"fieldname": "payment_channel",
				"fieldtype": "Select",
				"label": "Payment Channel",
				"options": "\nEmail\nPhone\nOther",
				"depends_on": 'eval: doc.payment_channel=="Phone"',
				"read_only": 1,
				"insert_after": "payment_account",
			},
			{
				"fieldname": "column_break_pnyv",
				"fieldtype": "Column Break",
				"insert_after": "payment_channel",
			},
			{
				"fieldname": "payment_url",
				"fieldtype": "Data",
				"label": "Payment URL",
				"length": 500,
				"options": "URL",
				"read_only": 1,
				"insert_after": "column_break_pnyv",
			},
			{
				"fieldname": "column_break_iiuv",
				"fieldtype": "Column Break",
				"insert_after": "payment_url",
			},
			{
				"fieldname": "phone_number",
				"fieldtype": "Data",
				"label": "Phone Number",
				"insert_after": "column_break_iiuv",
			},
			{
				"fieldname": "payment_session_log",
				"fieldtype": "Link",
				"in_list_view": 1,
				"label": "Payment Session Log",
				"options": "Payment Session Log",
				"read_only": 1,
				"insert_after": "phone_number",
			},
		],
	}


def delete_custom_fields():
	if not frappe.get_meta("Web Form").has_field("payments_tab"):
		return

	click.secho("* Uninstalling Payment Custom Fields from Web Form")

	fieldnames = (
		"payments_tab",
		"accept_payment",
		"payment_gateway",
		"payment_button_label",
		"payment_button_help",
		"payments_cb",
		"amount_field",
		"amount_based_on_field",
		"amount",
		"currency",
	)

	for fieldname in fieldnames:
		frappe.db.delete("Custom Field", {"name": "Web Form-" + fieldname})

	frappe.clear_cache(doctype="Web Form")


def before_install():
	# TODO: remove this
	# This is done for erpnext CI patch test
	#
	# Since we follow a flow like install v14 -> restore v10 site
	# -> migrate to v12, v13 and then v14 again
	#
	# This app fails installing when the site is restored to v10 as
	# a lot of apis don;t exist in v10 and this is a (at the moment) required app for erpnext.
	if not frappe.get_meta("Module Def").has_field("custom"):
		return False


@contextmanager
def erpnext_app_import_guard():
	marketplace_link = '<a href="https://frappecloud.com/marketplace/apps/erpnext">Marketplace</a>'
	github_link = '<a href="https://github.com/frappe/erpnext">GitHub</a>'
	msg = _("erpnext app is not installed. Please install it from {} or {}").format(
		marketplace_link, github_link
	)
	try:
		yield
	except ImportError:
		frappe.throw(msg, title=_("Missing ERPNext App"))


def validate_erpnext_compatibility():
	if "erpnext" not in frappe.get_installed_apps():
		return

	# an older ERPNext still ships Payment Gateway Account
	# check the json, because the folder of a removed doctype can stay behind with its __pycache__
	doctype_json = frappe.get_app_path(
		"erpnext", "accounts", "doctype", "payment_gateway_account", "payment_gateway_account.json"
	)
	if os.path.exists(doctype_json):
		frappe.throw(_("Incompatible ERPNext app version detected. Please update the ERPNext app."))

# Copyright (c) 2024, Frappe Technologies and contributors
# For license information, please see license.txt

import datetime
import json
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.integrations.utils import create_request_log, make_get_request, make_post_request
from frappe.model.document import Document
from frappe.utils import (
	call_hook_method,
	cint,
	convert_utc_to_system_timezone,
	flt,
	get_datetime,
	get_url,
	now_datetime,
)
from frappe.utils.password import (
	get_decrypted_password,
	remove_encrypted_password,
	set_encrypted_password,
)

from payments.utils import create_payment_gateway

TOKEN_REFRESH_BUFFER_SECONDS = 60


class PhonePeSettings(Document):
	supported_currencies = ("INR",)

	def validate(self):
		create_payment_gateway("PhonePe")
		call_hook_method("payment_gateway_enabled", gateway="PhonePe")
		if any(self.has_value_changed(field) for field in ("sandbox", "client_id", "client_secret")):
			self.clear_cached_token()
		if not self.flags.ignore_mandatory:
			self.validate_phonepe_credentials()

	def clear_cached_token(self):
		self.token = None
		self.expire_at = None
		remove_encrypted_password("PhonePe Settings", "PhonePe Settings", fieldname="token")
		frappe.db.set_single_value("PhonePe Settings", "expire_at", None, update_modified=False)

	def validate_phonepe_credentials(self):
		if self.client_id and self.get_password(fieldname="client_secret", raise_exception=False):
			try:
				access_token = get_access_token(self.get_config(), force_refresh=True)
				self.token = access_token
				self.expire_at = frappe.db.get_single_value("PhonePe Settings", "expire_at")
			except Exception:
				frappe.throw(_("Invalid PhonePe Credentials. Please check Client ID and Client Secret."))

	def validate_transaction_currency(self, currency):
		if currency not in self.supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. PhonePe does not support transactions in currency '{0}'"
				).format(currency)
			)

	def get_config(self):
		"""Return PhonePe PG v2 configuration and endpoints."""
		sandbox = cint(self.get("sandbox"))

		if sandbox:
			oauth_url = "https://api-preprod.phonepe.com/apis/pg-sandbox/v1/oauth/token"
			pay_url = "https://api-preprod.phonepe.com/apis/pg-sandbox/checkout/v2/pay"
			status_url = (
				"https://api-preprod.phonepe.com/apis/pg-sandbox/checkout/v2/order/{merchant_order_id}/status"
			)
		else:
			oauth_url = "https://api.phonepe.com/apis/identity-manager/v1/oauth/token"
			pay_url = "https://api.phonepe.com/apis/pg/checkout/v2/pay"
			status_url = "https://api.phonepe.com/apis/pg/checkout/v2/order/{merchant_order_id}/status"

		return {
			"client_id": self.get("client_id"),
			"client_secret": self.get_password(fieldname="client_secret", raise_exception=False),
			"client_version": self.get("client_version") or "1",
			"oauth_url": oauth_url,
			"pay_url": pay_url,
			"status_url": status_url,
		}

	def get_payment_url(self, **kwargs):
		"""Create an Integration Request and return the checkout URL."""
		integration_request = create_request_log(kwargs, service_name="PhonePe")
		return get_url(f"./phonepe_checkout?{urlencode({'token': integration_request.name})}")

	def create_order(self, create_integration_request=True, **kwargs):
		"""Create a PhonePe PG v2 checkout order to be consumed by phonepe.js or checkout page."""
		amount_paise = cint(round(flt(kwargs.get("amount")) * 100))

		if create_integration_request:
			integration_request = create_request_log(kwargs, service_name="PhonePe")
			merchant_order_id = integration_request.name
		else:
			merchant_order_id = kwargs.get("merchant_order_id") or kwargs.get("receipt")
			if not merchant_order_id:
				frappe.throw(_("Merchant Order ID is required when Integration Request is not created."))

		description = kwargs.get("description") or kwargs.get("title")
		try:
			payment_url = initiate_payment(merchant_order_id, amount_paise, description=description)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "PhonePe Order Creation Failed")
			frappe.throw(_("Could not create PhonePe order"))

		order = {
			"id": merchant_order_id,
			"amount_due": amount_paise,
			"currency": kwargs.get("currency", "INR"),
			"redirect_url": payment_url,
		}
		if create_integration_request:
			order["integration_request"] = integration_request.name
		return order

	def create_request(self, data):
		"""Update Integration Request to Queued and authorize the PhonePe payment."""
		self.data = frappe._dict(data)
		token = self.data.get("token") or self.data.get("merchant_order_id")

		try:
			self.integration_request = frappe.get_doc("Integration Request", token)
			self.integration_request.update_status(self.data, "Queued")
			return self.authorize_payment()
		except Exception:
			frappe.log_error(frappe.get_traceback(), "PhonePe Payment Request Error")
			return {
				"redirect_to": frappe.redirect_to_message(
					_("Server Error"),
					_(
						"Seems issue with server's PhonePe config. Don't worry, in case of failure amount will get refunded to your account."
					),
				),
				"status": 401,
			}

	def authorize_payment(self):
		"""Verify PhonePe order status, update Integration Request, and trigger on_payment_authorized."""
		merchant_order_id = _get_merchant_order_id(self.integration_request)
		payment_status_response = check_payment_status(merchant_order_id)
		return _apply_payment_status(self.integration_request, payment_status_response)


def _get_merchant_order_id(request_doc):
	"""Return the merchantOrderId sent to PhonePe (reference docname / initial order_id, else IR name)."""
	transaction_data = json.loads(request_doc.data or "{}")
	return transaction_data.get("order_id") or transaction_data.get("reference_docname") or request_doc.name


def get_phonepe_config():
	"""Return PhonePe PG v2 configuration and endpoints."""
	settings = frappe.get_doc("PhonePe Settings", "PhonePe Settings")
	return settings.get_config()


def _epoch_to_system_datetime(epoch_seconds):
	"""Convert a UTC epoch timestamp (seconds) to a naive datetime in system timezone."""
	utc_dt = datetime.datetime.fromtimestamp(flt(epoch_seconds), tz=datetime.UTC)
	return convert_utc_to_system_timezone(utc_dt).replace(tzinfo=None)


def get_access_token(config, force_refresh=False):
	"""Return a cached OAuth O-Bearer access token or fetch a new one from PhonePe PG v2."""
	if not force_refresh:
		cached_token = get_decrypted_password(
			"PhonePe Settings", "PhonePe Settings", fieldname="token", raise_exception=False
		)
		expire_at = frappe.db.get_single_value("PhonePe Settings", "expire_at")
		if cached_token and expire_at:
			expire_at_dt = get_datetime(expire_at)
			if now_datetime() + datetime.timedelta(seconds=TOKEN_REFRESH_BUFFER_SECONDS) < expire_at_dt:
				return cached_token

	token_data = make_post_request(
		config["oauth_url"],
		headers={"Content-Type": "application/x-www-form-urlencoded"},
		data={
			"client_id": config["client_id"],
			"client_secret": config["client_secret"],
			"client_version": config["client_version"],
			"grant_type": "client_credentials",
		},
		timeout=30,
	)
	access_token = (token_data or {}).get("access_token")
	if not access_token:
		frappe.throw(_("PhonePe OAuth did not return an access token."))

	expires_at = (token_data or {}).get("expires_at")
	expire_at_dt = _epoch_to_system_datetime(expires_at) if expires_at else None
	set_encrypted_password("PhonePe Settings", "PhonePe Settings", access_token, fieldname="token")
	frappe.db.set_single_value("PhonePe Settings", "expire_at", expire_at_dt, update_modified=False)

	return access_token


def initiate_payment(merchant_order_id, amount_paise, description=None, integration_request=None):
	"""Create a PhonePe PG v2 checkout session and return the redirect URL."""
	config = get_phonepe_config()
	access_token = get_access_token(config)

	ir_name = integration_request or merchant_order_id
	request_doc = None
	if frappe.db.exists("Integration Request", ir_name):
		request_doc = frappe.get_doc("Integration Request", ir_name)
		merchant_order_id = _get_merchant_order_id(request_doc)

	redirect_url = get_url(
		"/api/method/payments.payment_gateways.doctype.phonepe_settings.phonepe_settings.process_redirect"
		f"?{urlencode({'token': ir_name, 'merchant_order_id': merchant_order_id})}"
	)

	payload = {
		"merchantOrderId": merchant_order_id,
		"amount": cint(amount_paise),
		"expireAfter": 1200,
		"paymentFlow": {
			"type": "PG_CHECKOUT",
			"message": (description or f"Payment for {merchant_order_id}")[:100],
			"merchantUrls": {
				"redirectUrl": redirect_url,
			},
		},
	}

	try:
		response_data = make_post_request(
			config["pay_url"],
			headers={
				"Content-Type": "application/json",
				"Authorization": f"O-Bearer {access_token}",
			},
			data=json.dumps(payload),
			timeout=30,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "PhonePe Checkout Error")
		if request_doc:
			request_doc.update_status({"pay_payload": payload}, "Failed")
		frappe.throw(_("Could not initiate PhonePe payment."))

	payment_url = (response_data or {}).get("redirectUrl")
	if not payment_url:
		frappe.log_error(title="PhonePe Checkout Error", message=json.dumps(response_data))
		if request_doc:
			request_doc.update_status({"pay_payload": payload}, "Failed")
		frappe.throw(_("PhonePe did not return a checkout redirect URL."))

	if request_doc:
		request_doc.output = json.dumps(response_data, indent=2)
		request_doc.save(ignore_permissions=True)

	return payment_url


@frappe.whitelist(allow_guest=True)
def process_redirect(merchant_order_id=None, token=None, **kwargs):
	"""Handle redirect callback from PhonePe and verify order status."""
	ir_name = token or frappe.form_dict.get("token") or merchant_order_id or frappe.form_dict.get("merchant_order_id")
	if not ir_name:
		frappe.throw(_("Merchant Order ID is missing in the callback request."))

	request_doc = frappe.get_doc("Integration Request", ir_name)
	merchant_order_id = merchant_order_id or frappe.form_dict.get("merchant_order_id") or _get_merchant_order_id(request_doc)
	payment_status = check_payment_status(merchant_order_id)
	finalize_request(ir_name, payment_status)


def check_payment_status(merchant_order_id):
	"""Query PhonePe PG v2 Order Status API."""
	config = get_phonepe_config()
	access_token = get_access_token(config)
	request_url = f"{config['status_url'].format(merchant_order_id=merchant_order_id)}?errorContext=true"

	return make_get_request(
		request_url,
		headers={
			"Content-Type": "application/json",
			"Authorization": f"O-Bearer {access_token}",
		},
		timeout=30,
	)


def _extract_phonepe_transaction_id(payment_status_response):
	"""Return the completed PhonePe transactionId from PG v2 status response."""
	payment_details = payment_status_response.get("paymentDetails") or []
	for detail in payment_details:
		if detail.get("state") == "COMPLETED" and detail.get("transactionId"):
			return detail.get("transactionId")
	if payment_details and isinstance(payment_details[0], dict):
		return payment_details[0].get("transactionId")
	return payment_status_response.get("orderId")


def _apply_payment_status(request_doc, payment_status_response):
	"""Update Integration Request and build redirect response from PhonePe order state."""
	transaction_data = frappe._dict(json.loads(request_doc.data or "{}"))
	redirect_to = transaction_data.get("redirect_to") or None
	redirect_message = transaction_data.get("redirect_message") or None

	if request_doc.status == "Completed":
		redirect_url = (
			f"/payment-success?doctype={transaction_data.reference_doctype}&docname={transaction_data.reference_docname}"
		)
		status_code = 200
	elif payment_status_response.get("state") == "COMPLETED":
		phonepe_order_id = payment_status_response.get("orderId")
		phonepe_payment_id = _extract_phonepe_transaction_id(payment_status_response)
		update_params = {}
		if phonepe_order_id:
			update_params["phonepe_order_id"] = phonepe_order_id
			transaction_data["phonepe_order_id"] = phonepe_order_id
		if phonepe_payment_id:
			update_params["phonepe_payment_id"] = phonepe_payment_id
			transaction_data["phonepe_payment_id"] = phonepe_payment_id

		request_doc.output = json.dumps(payment_status_response, indent=2)
		request_doc.update_status(update_params, "Completed")
		if transaction_data.reference_doctype and transaction_data.reference_docname:
			custom_redirect_to = None
			try:
				frappe.flags.data = transaction_data
				custom_redirect_to = frappe.get_doc(
					transaction_data.reference_doctype, transaction_data.reference_docname
				).run_method("on_payment_authorized", "Completed")
			except Exception:
				frappe.log_error(frappe.get_traceback(), "PhonePe Payment Authorization Error")

			if custom_redirect_to:
				redirect_to = custom_redirect_to

		redirect_url = (
			f"/payment-success?doctype={transaction_data.reference_doctype}&docname={transaction_data.reference_docname}"
		)
		status_code = 200
	elif payment_status_response.get("state") == "PENDING":
		request_doc.output = json.dumps(payment_status_response, indent=2)
		request_doc.update_status({}, "Queued")
		redirect_url = frappe.redirect_to_message(
			_("Payment Pending"),
			_("Your payment is currently being processed by PhonePe. Please check back in a few minutes."),
			indicator_color="orange",
		) or frappe.local.response.get("location")
		return {
			"redirect_to": redirect_url,
			"status": 202,
		}
	else:
		request_doc.output = json.dumps(payment_status_response, indent=2)
		request_doc.update_status({}, "Failed")
		redirect_url = "/payment-failed"
		status_code = 400

	params = {}
	if redirect_to:
		params["redirect_to"] = redirect_to
	if redirect_message:
		params["redirect_message"] = redirect_message
	if params:
		separator = "&" if "?" in redirect_url else "?"
		redirect_url += separator + urlencode(params)

	return {"redirect_to": redirect_url, "status": status_code}


def finalize_request(ir_name, payment_status_response):
	"""Update Integration Request and redirect user based on PhonePe order state (matching Razorpay)."""
	request_doc = frappe.get_doc("Integration Request", ir_name)
	result = _apply_payment_status(request_doc, payment_status_response)

	frappe.db.commit()
	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = result["redirect_to"]


def verify_pending_payments():
	"""Check queued PhonePe Integration Requests and reconcile completed/failed orders."""
	for entry in frappe.get_all(
		"Integration Request",
		filters={"status": "Queued", "integration_request_service": "PhonePe"},
	):
		try:
			doc = frappe.get_doc("Integration Request", entry.name)
			payment_status = check_payment_status(_get_merchant_order_id(doc))
			state = payment_status.get("state")
			if state == "COMPLETED":
				_apply_payment_status(doc, payment_status)
			elif state in ("FAILED", "CANCELLED"):
				doc.output = json.dumps(payment_status, indent=2)
				doc.update_status({}, "Failed")
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"{entry.name} Failed")


@frappe.whitelist(allow_guest=True)
def get_order(doctype, docname):
	"""Order returned to be consumed by phonepe.js."""
	doc = frappe.get_doc(doctype, docname)
	try:
		return doc.get_phonepe_order()
	except AttributeError:
		frappe.log_error(frappe.get_traceback(), _("Controller method get_phonepe_order missing"))
		frappe.throw(_("Could not create PhonePe order. Please contact Administrator"))


@frappe.whitelist(allow_guest=True)
def order_payment_success(integration_request, params=None):
	"""Called by phonepe.js on order payment success to verify and authorize payment."""
	integration = frappe.get_doc("Integration Request", integration_request)
	if params:
		parsed_params = json.loads(params) if isinstance(params, str) else params
		integration.update_status(parsed_params, integration.status)
		integration.reload()

	data = json.loads(integration.data or "{}")
	controller = frappe.get_doc("PhonePe Settings")
	controller.integration_request = integration
	controller.data = frappe._dict(data)
	return controller.authorize_payment()


@frappe.whitelist(allow_guest=True)
def order_payment_failure(integration_request, params=None):
	"""Called by phonepe.js on order payment failure."""
	frappe.log_error(params or "PhonePe Payment Failure", "PhonePe Payment Failure")
	parsed_params = json.loads(params) if isinstance(params, str) else (params or {})
	integration = frappe.get_doc("Integration Request", integration_request)
	integration.update_status(parsed_params, integration.status)


def get_gateway_controller(doctype, docname):
	reference_doc = frappe.get_doc(doctype, docname)
	return frappe.db.get_value(
		"Payment Gateway", reference_doc.payment_gateway, "gateway_controller"
	)

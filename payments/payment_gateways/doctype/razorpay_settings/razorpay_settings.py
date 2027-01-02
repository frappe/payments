# Copyright (c) 2015, Frappe Technologies and contributors
# License: MIT. See LICENSE

"""
# Integrating RazorPay

### Validate Currency

Example:

	from payments.utils import get_payment_gateway_controller

	controller = get_payment_gateway_controller("Razorpay")
	controller().validate_transaction_currency(currency)

### 2. Redirect for payment

Example:

	payment_details = {
		"amount": 600,
		"title": "Payment for bill : 111",
		"description": "payment via cart",
		"reference_doctype": "Payment Request",
		"reference_docname": "PR0001",
		"payer_email": "NuranVerkleij@example.com",
		"payer_name": "Nuran Verkleij",
		"order_id": "111",
		"currency": "INR",
		"payment_gateway": "Razorpay",
		"subscription_details": {
			"plan_id": "plan_12313", # if Required
			"start_date": "2018-08-30",
			"billing_period": "Month" #(Day, Week, Month, Year),
			"billing_frequency": 1,
			"customer_notify": 1,
			"upfront_amount": 1000
		}
	}

	# Redirect the user to this url
	url = controller().get_payment_url(**payment_details)


### 3. On Completion of Payment

Write a method for `on_payment_authorized` in the reference doctype

Example:

	def on_payment_authorized(payment_status):
		# this method will be called when payment is complete


##### Notes:

payment_status - payment gateway will put payment status on callback.
For razorpay payment status is Authorized

"""

import hashlib
import hmac
import json
from contextlib import contextmanager
from urllib.parse import urlencode

import frappe
import razorpay
import requests
from frappe import _
from frappe.integrations.utils import (
	create_request_log,
	make_get_request,
	make_post_request,
)
from frappe.model.document import Document, get_controller
from frappe.rate_limiter import rate_limit
from frappe.utils import call_hook_method, cint, flt, get_timestamp, get_url

from payments.utils import create_payment_gateway


def to_paise(amount: float) -> int:
	"""Razorpay takes amounts as integer paise."""
	return cint(round(flt(amount) * 100))


def from_paise(amount: int) -> float:
	return flt(amount) / 100


@contextmanager
def razorpay_api_call(action: str):
	"""Translate SDK exceptions into messages a Desk user can act on."""
	try:
		yield
	except razorpay.errors.BadRequestError as exception:
		frappe.throw(_("Razorpay rejected the {0} request: {1}").format(action, str(exception)))
	except (razorpay.errors.GatewayError, razorpay.errors.ServerError):
		frappe.log_error(f"Razorpay {action} failed", frappe.get_traceback())
		frappe.throw(_("Razorpay could not process the {0} request. Check the Error Log.").format(action))


class RazorpaySettings(Document):
	supported_currencies = (
		"AED",
		"ALL",
		"AMD",
		"ARS",
		"AUD",
		"AWG",
		"AZN",
		"BAM",
		"BBD",
		"BDT",
		"BGN",
		"BHD",
		"BIF",
		"BMD",
		"BND",
		"BOB",
		"BRL",
		"BSD",
		"BTN",
		"BWP",
		"BZD",
		"CAD",
		"CHF",
		"CLP",
		"CNY",
		"COP",
		"CRC",
		"CUP",
		"CVE",
		"CZK",
		"DJF",
		"DKK",
		"DOP",
		"DZD",
		"EGP",
		"ETB",
		"EUR",
		"FJD",
		"GBP",
		"GHS",
		"GIP",
		"GMD",
		"GNF",
		"GTQ",
		"GYD",
		"HKD",
		"HNL",
		"HRK",
		"HTG",
		"HUF",
		"IDR",
		"ILS",
		"INR",
		"IQD",
		"ISK",
		"JMD",
		"JOD",
		"JPY",
		"KES",
		"KGS",
		"KHR",
		"KMF",
		"KRW",
		"KWD",
		"KYD",
		"KZT",
		"LAK",
		"LKR",
		"LRD",
		"LSL",
		"MAD",
		"MDL",
		"MGA",
		"MKD",
		"MMK",
		"MNT",
		"MOP",
		"MUR",
		"MVR",
		"MWK",
		"MXN",
		"MYR",
		"MZN",
		"NAD",
		"NGN",
		"NIO",
		"NOK",
		"NPR",
		"NZD",
		"OMR",
		"PEN",
		"PGK",
		"PHP",
		"PKR",
		"PLN",
		"PYG",
		"QAR",
		"RON",
		"RSD",
		"RUB",
		"RWF",
		"SAR",
		"SCR",
		"SEK",
		"SGD",
		"SLL",
		"SOS",
		"SSP",
		"SVC",
		"SZL",
		"THB",
		"TND",
		"TRY",
		"TTD",
		"TWD",
		"TZS",
		"UAH",
		"UGX",
		"USD",
		"UYU",
		"UZS",
		"VND",
		"VUV",
		"XAF",
		"XCD",
		"XOF",
		"XPF",
		"YER",
		"ZAR",
		"ZMW",
	)

	def get_client(self) -> razorpay.Client:
		settings = self.get_settings({})
		return razorpay.Client(auth=(settings.api_key, settings.api_secret))

	def init_client(self):
		if self.api_key:
			self.client = self.get_client()

	def validate(self):
		create_payment_gateway("Razorpay")
		call_hook_method("payment_gateway_enabled", gateway="Razorpay")
		if not self.flags.ignore_mandatory:
			self.validate_razorpay_credentails()

	def validate_razorpay_credentails(self):
		if self.api_key and self.api_secret:
			try:
				make_get_request(
					url="https://api.razorpay.com/v1/payments",
					auth=(
						self.api_key,
						self.get_password(fieldname="api_secret", raise_exception=False),
					),
				)
			except Exception:
				frappe.throw(_("Seems API Key or API Secret is wrong !!!"))

	def validate_transaction_currency(self, currency):
		if currency not in self.supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. Razorpay does not support transactions in currency '{0}'"
				).format(currency)
			)

	def setup_addon(self, settings, **kwargs):
		"""
		Addon template:
		{
		        "item": {
		                "name": row.upgrade_type,
		                "amount": row.amount,
		                "currency": currency,
		                "description": "add-on description"
		        },
		        "quantity": 1 (The total amount is calculated as item.amount * quantity)
		}
		"""
		url = "https://api.razorpay.com/v1/subscriptions/{}/addons".format(kwargs.get("subscription_id"))

		try:
			if not frappe.conf.converted_rupee_to_paisa:
				convert_rupee_to_paisa(**kwargs)

			for addon in kwargs.get("addons"):
				resp = make_post_request(
					url,
					auth=(settings.api_key, settings.api_secret),
					data=json.dumps(addon),
					headers={"content-type": "application/json"},
				)
				if not resp.get("id"):
					frappe.log_error(message=str(resp), title="Razorpay Failed while creating subscription")
		except Exception:
			frappe.log_error()
			# failed
			pass

	def setup_subscription(self, settings, **kwargs):
		start_date = (
			get_timestamp(kwargs.get("subscription_details").get("start_date"))
			if kwargs.get("subscription_details").get("start_date")
			else None
		)

		subscription_details = {
			"plan_id": kwargs.get("subscription_details").get("plan_id"),
			"total_count": kwargs.get("subscription_details").get("billing_frequency"),
			"customer_notify": kwargs.get("subscription_details").get("customer_notify"),
		}

		if start_date:
			subscription_details["start_at"] = cint(start_date)

		if kwargs.get("addons"):
			convert_rupee_to_paisa(**kwargs)
			subscription_details.update({"addons": kwargs.get("addons")})

		try:
			resp = make_post_request(
				"https://api.razorpay.com/v1/subscriptions",
				auth=(settings.api_key, settings.api_secret),
				data=json.dumps(subscription_details),
				headers={"content-type": "application/json"},
			)

			if resp.get("status") == "created":
				kwargs["subscription_id"] = resp.get("id")
				frappe.flags.status = "created"
				return kwargs
			else:
				frappe.log_error(message=str(resp), title="Razorpay Failed while creating subscription")

		except Exception:
			frappe.log_error()

	def prepare_subscription_details(self, settings, **kwargs):
		if not kwargs.get("subscription_id"):
			kwargs = self.setup_subscription(settings, **kwargs)

		if frappe.flags.status != "created":
			kwargs["subscription_id"] = None

		return kwargs

	def get_payment_url(self, **kwargs):
		# create a razorpay order unless a valid razorpay order id is already provided
		if not str(kwargs.get("order_id") or "").startswith("order_"):
			kwargs.setdefault("receipt", kwargs.get("order_id"))
			order = self.create_order(**kwargs)
			kwargs.update({"order_id": order.get("id")})

		integration_request = create_request_log(kwargs, service_name="Razorpay")
		return get_url(f"./razorpay_checkout?token={integration_request.name}")

	def create_order(self, **kwargs):
		# Creating Orders https://razorpay.com/docs/api/orders/

		# convert rupees to paisa
		kwargs["amount"] = int(kwargs["amount"] * 100)

		# Create integration log
		integration_request = create_request_log(kwargs, service_name="Razorpay")

		# Setup payment options
		payment_options = {
			"amount": kwargs.get("amount"),
			"currency": kwargs.get("currency", "INR"),
			"receipt": kwargs.get("receipt"),
			"payment_capture": kwargs.get("payment_capture"),
		}
		if self.api_key and self.api_secret:
			try:
				order = make_post_request(
					"https://api.razorpay.com/v1/orders",
					auth=(
						self.api_key,
						self.get_password(fieldname="api_secret", raise_exception=False),
					),
					data=payment_options,
				)
				integration_request.db_set("request_id", order.get("id"))
				order["integration_request"] = integration_request.name
				return order  # Order returned to be consumed by razorpay.js
			except Exception:
				frappe.log(frappe.get_traceback())
				frappe.throw(_("Could not create razorpay order"))

	def create_request(self, data):
		self.data = frappe._dict(data)

		try:
			self.integration_request = get_open_integration_request(self.data.token)
			self.integration_request.update_status(
				{"razorpay_payment_id": self.data.razorpay_payment_id}, "Queued"
			)
			return self.authorize_payment()

		except Exception:
			frappe.log_error(frappe.get_traceback())
			return {
				"redirect_to": frappe.redirect_to_message(
					_("Server Error"),
					_(
						"Seems issue with server's razorpay config. Don't worry, in case of failure amount will get refunded to your account."
					),
				),
				"status": 401,
			}

	def authorize_payment(self):
		"""
		An authorization is performed when user's payment details are successfully authenticated by the bank.
		The money is deducted from the customer's account, but will not be transferred to the merchant's account
		until it is explicitly captured by merchant.
		"""
		data = json.loads(self.integration_request.data)
		settings = self.get_settings(data)
		payment_id = data.get("razorpay_payment_id")
		reference_doctype = self.integration_request.reference_doctype
		reference_docname = self.integration_request.reference_docname

		try:
			resp = make_get_request(
				f"https://api.razorpay.com/v1/payments/{payment_id}",
				auth=(settings.api_key, settings.api_secret),
			)
			payment_status = resp.get("status") if self.is_payment_for_order(resp, payment_id, data) else None

			if payment_status == "authorized":
				self.integration_request.update_status(data, "Authorized")
				self.flags.status_changed_to = "Authorized"

			elif payment_status == "captured":
				self.integration_request.update_status(data, "Completed")
				self.flags.status_changed_to = "Completed"

			elif data.get("subscription_id"):
				if payment_status == "refunded":
					# if subscription start date is in future then
					# razorpay refunds the amount after authorizing the card details
					# thus changing status to Verified

					self.integration_request.update_status(data, "Completed")
					self.flags.status_changed_to = "Verified"

			else:
				frappe.log_error(message=str(resp), title="Razorpay Payment not authorized")

		except Exception:
			frappe.log_error()

		status = frappe.flags.integration_request.status_code

		redirect_to = data.get("redirect_to") or None
		redirect_message = data.get("redirect_message") or None
		if self.flags.status_changed_to in ("Authorized", "Verified", "Completed"):
			if reference_doctype and reference_docname:
				custom_redirect_to = None
				try:
					frappe.flags.data = data
					custom_redirect_to = frappe.get_doc(reference_doctype, reference_docname).run_method(
						"on_payment_authorized", self.flags.status_changed_to
					)

				except Exception:
					frappe.log_error(frappe.get_traceback())

				if custom_redirect_to:
					redirect_to = custom_redirect_to

			redirect_url = f"payment-success?doctype={reference_doctype}&docname={reference_docname}"
		else:
			redirect_url = "payment-failed"

		if redirect_to:
			redirect_url += "&" + urlencode({"redirect_to": redirect_to})
		if redirect_message:
			redirect_url += "&" + urlencode({"redirect_message": redirect_message})

		return {"redirect_to": redirect_url, "status": status}

	def is_payment_for_order(self, payment: dict, payment_id: str | None, data: dict) -> bool:
		order_id = self.integration_request.request_id or data.get("order_id")
		return (
			bool(payment_id and order_id)
			and payment.get("id") == payment_id
			and payment.get("order_id") == order_id
		)

	def get_settings(self, data):
		settings = frappe._dict(
			{
				"api_key": self.api_key,
				"api_secret": self.get_password(fieldname="api_secret", raise_exception=False),
			}
		)

		if cint(data.get("notes", {}).get("use_sandbox")) or data.get("use_sandbox"):
			settings.update(
				{
					"api_key": frappe.conf.sandbox_api_key,
					"api_secret": frappe.conf.sandbox_api_secret,
				}
			)

		return settings

	def fetch_payment(self, payment_id: str) -> dict:
		with razorpay_api_call("payment fetch"):
			return self.get_client().payment.fetch(payment_id)

	def fetch_refund(self, refund_id: str) -> dict:
		with razorpay_api_call("refund fetch"):
			return self.get_client().refund.fetch(refund_id)

	def fetch_refunds(self, payment_id: str) -> list[dict]:
		"""Every refund Razorpay holds against a payment. Amounts are in paise."""
		with razorpay_api_call("refund list"):
			return self.get_client().payment.fetch_multiple_refund(payment_id).get("items", [])

	def refund_payment(self, payment_id: str, amount: float | None = None) -> dict:
		"""`amount` is in major units; None refunds whatever is still refundable.

		The returned refund stays `pending` until Razorpay settles it, so callers
		reconcile via `fetch_refund` or the `refund.processed` webhook.
		"""
		payment = self.fetch_payment(payment_id)

		if payment.get("status") != "captured":
			frappe.throw(_("Only captured payments can be refunded"))

		refundable = from_paise(cint(payment.get("amount")) - cint(payment.get("amount_refunded")))
		amount = refundable if amount is None else flt(amount)

		if amount <= 0 or amount > refundable:
			frappe.throw(
				_("Refund amount must be greater than 0 and at most {0} {1}").format(
					refundable, payment.get("currency") or ""
				)
			)

		with razorpay_api_call("refund"):
			return self.get_client().payment.refund(payment_id, to_paise(amount))

	def cancel_subscription(self, subscription_id):
		settings = self.get_settings({})

		try:
			make_post_request(
				f"https://api.razorpay.com/v1/subscriptions/{subscription_id}/cancel",
				auth=(settings.api_key, settings.api_secret),
			)
		except Exception:
			frappe.log_error(frappe.get_traceback())

	def verify_signature(self, body, signature, key):
		key = bytes(key, "utf-8")
		body = bytes(body, "utf-8")

		dig = hmac.new(key=key, msg=body, digestmod=hashlib.sha256)

		generated_signature = dig.hexdigest()
		result = hmac.compare_digest(generated_signature, signature)

		if not result:
			frappe.throw(_("Razorpay Signature Verification Failed"), exc=frappe.PermissionError)

		return result

	@frappe.whitelist()
	def clear(self):
		self.api_key = self.api_secret = None
		self.redirect_url = None
		self.flags.ignore_mandatory = True
		self.save()


def is_temporary_failure(exception: Exception) -> bool:
	"""No answer from Razorpay, a server error or a rate limit says nothing about the payment."""
	if not isinstance(exception, requests.RequestException):
		return False

	response = exception.response
	return response is None or response.status_code >= 500 or response.status_code == 429


def capture_payment(is_sandbox=False, sanbox_response=None):
	"""
	Verifies the purchase as complete by the merchant.
	After capture, the amount is transferred to the merchant within T+3 days
	where T is the day on which payment is captured.

	Note: Attempting to capture a payment whose status is not authorized will produce an error.
	"""
	controller = frappe.get_doc("Razorpay Settings")

	for doc in frappe.get_all(
		"Integration Request",
		filters={"status": "Authorized", "integration_request_service": "Razorpay"},
		fields=["name", "data"],
	):
		try:
			if is_sandbox:
				resp = sanbox_response
			else:
				data = json.loads(doc.data)
				settings = controller.get_settings(data)

				resp = make_get_request(
					"https://api.razorpay.com/v1/payments/{}".format(data.get("razorpay_payment_id")),
					auth=(settings.api_key, settings.api_secret),
					data={"amount": data.get("amount")},
				)

				if resp.get("status") == "authorized":
					resp = make_post_request(
						"https://api.razorpay.com/v1/payments/{}/capture".format(
							data.get("razorpay_payment_id")
						),
						auth=(settings.api_key, settings.api_secret),
						data={"amount": resp.get("amount")},
					)

			if resp.get("status") == "captured":
				frappe.db.set_value("Integration Request", doc.name, "status", "Completed")

		except Exception as e:
			if is_temporary_failure(e):
				# already logged by make_request; stays Authorized, so the next run tries again
				continue

			doc = frappe.get_doc("Integration Request", doc.name)
			doc.status = "Failed"
			doc.error = frappe.get_traceback()
			doc.save()
			frappe.log_error(doc.error, f"{doc.name} Failed")


@frappe.whitelist(allow_guest=True, methods=["POST"], rate_limit=None)  # nosemgrep: guest-whitelisted-method
def get_api_key():
	controller = frappe.get_doc("Razorpay Settings")
	return controller.api_key


# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=60)
def get_order(doctype: str, docname: str | int):
	# Order returned to be consumed by razorpay.js
	try:
		# Do not use run_method here as it fails silently
		get_razorpay_order = get_controller(doctype).get_razorpay_order
		return get_razorpay_order(frappe.get_doc(doctype, docname))
	except AttributeError:
		frappe.log_error(frappe.get_traceback(), _("Controller method get_razorpay_order missing"))
		frappe.throw(_("Could not create Razorpay order. Please contact Administrator"))


# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=60)
def order_payment_success(integration_request: str, params: str):
	"""Called by razorpay.js on order payment success, the params
	contains razorpay_payment_id, razorpay_order_id, razorpay_signature
	that is updated in the data field of integration request

	Args:
	        integration_request (string): Name for integration request doc
	        params (string): Params to be updated for integration request.
	"""
	params = json.loads(params)
	integration = get_open_integration_request(integration_request)

	# Update integration request
	gateway_response = {
		key: params[key]
		for key in ("razorpay_payment_id", "razorpay_order_id", "razorpay_signature")
		if key in params
	}
	integration.update_status(gateway_response, integration.status)
	integration.reload()

	controller = frappe.get_doc("Razorpay Settings")
	controller.integration_request = integration

	# Authorize payment
	controller.authorize_payment()


# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=60)
def order_payment_failure(integration_request: str, params: str):
	"""Called by razorpay.js on failure

	Args:
	        integration_request (TYPE): Description
	        params (TYPE): error data to be updated
	"""
	frappe.log_error(params, "Razorpay Payment Failure")
	params = json.loads(params)
	integration = get_open_integration_request(integration_request)
	integration.update_status({"error": params.get("error")}, integration.status)


def convert_rupee_to_paisa(**kwargs):
	for addon in kwargs.get("addons"):
		addon["item"]["amount"] *= 100

	frappe.conf.converted_rupee_to_paisa = True


@frappe.whitelist(allow_guest=True, methods=["POST"], rate_limit=None)  # nosemgrep: guest-whitelisted-method
def razorpay_subscription_callback():
	try:
		data = frappe.local.form_dict

		validate_payment_callback(data)

		data.update({"payment_gateway": "Razorpay"})

		doc = frappe.get_doc(
			{
				"data": json.dumps(frappe.local.form_dict),
				"doctype": "Integration Request",
				"request_description": "Subscription Notification",
				"is_remote_request": 1,
				"status": "Queued",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()

		frappe.enqueue(
			method="payments.payment_gateways.doctype.razorpay_settings.razorpay_settings.handle_subscription_notification",
			queue="long",
			timeout=600,
			is_async=True,
			**{"doctype": "Integration Request", "docname": doc.name},
		)

	except frappe.InvalidStatusError:
		pass
	except Exception as e:
		frappe.log(frappe.log_error(title=e))


def validate_payment_callback(data):
	def _throw():
		frappe.throw(_("Invalid Subscription"), exc=frappe.InvalidStatusError)

	subscription_id = data.get("payload").get("subscription").get("entity").get("id")

	if not (subscription_id):
		_throw()

	controller = frappe.get_doc("Razorpay Settings")

	settings = controller.get_settings(data)

	resp = make_get_request(
		f"https://api.razorpay.com/v1/subscriptions/{subscription_id}",
		auth=(settings.api_key, settings.api_secret),
	)

	if resp.get("status") != "active":
		_throw()


def handle_subscription_notification(doctype, docname):
	call_hook_method("handle_subscription_notification", doctype=doctype, docname=docname)


def get_open_integration_request(name):
	integration_request = frappe.get_doc("Integration Request", name)

	if integration_request.integration_request_service != "Razorpay":
		frappe.throw(_("Invalid Token"))

	if integration_request.status in ("Authorized", "Completed"):
		frappe.throw(_("This payment is already complete"))

	return integration_request

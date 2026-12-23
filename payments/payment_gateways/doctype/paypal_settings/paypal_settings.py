# Copyright (c) 2015, Frappe Technologies and contributors
# License: MIT. See LICENSE

"""
# Integrating PayPal

### 1. Validate Currency Support

Example:

	from payments.utils import get_payment_gateway_controller

	controller = get_payment_gateway_controller("PayPal")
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
		"currency": "USD",
		"payment_gateway": "Razorpay",
		"subscription_details": {
			"plan_id": "plan_12313", # if Required
			"start_date": "2018-08-30",
			"billing_period": "Month" #(Day, Week, SemiMonth, Month, Year),
			"billing_frequency": 1,
			"customer_notify": 1,
			"upfront_amount": 1000
		}
	}

	# redirect the user to this url
	url = controller().get_payment_url(**payment_details)


### 3. On Completion of Payment

Write a method for `on_payment_authorized` in the reference doctype

Example:

	def on_payment_authorized(payment_status):
		# your code to handle callback

##### Note:

payment_status - payment gateway will put payment status on callback.
For paypal payment status parameter is one from: [Completed, Cancelled, Failed]


More Details:
<div class="small">For details on how to get your API credentials, follow this link: <a href="https://developer.paypal.com/docs/classic/api/apiCredentials/" target="_blank">https://developer.paypal.com/docs/classic/api/apiCredentials/</a></div>

"""

import json
from urllib.parse import parse_qs, urlencode
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.integrations.utils import create_request_log, make_post_request
from frappe.model.document import Document
from frappe.utils import call_hook_method, cint, escape_html, get_datetime, get_url
from frappe.utils.data import get_system_timezone

from payments.utils import create_payment_gateway

api_path = "/api/method/payments.payment_gateways.doctype.paypal_settings.paypal_settings"


def make_nvp_request(url, data):
	"""POST to PayPal's NVP API and return the reply as a dict of lists.

	PayPal's content type varies by API method. `make_post_request` only parses
	"text/plain; charset=utf-8" and returns other replies, such as
	"application/x-www-form-urlencoded", as a plain string.
	"""
	response = make_post_request(url, data=data)

	if isinstance(response, str):
		response = parse_qs(response)

	if not response or not response.get("ACK"):
		frappe.throw(_("Received an invalid response from PayPal. Please try again."))

	return response


def get_nvp_value(response, key):
	"""Return the first value of `key`, or None if PayPal left it out or sent it blank."""
	return (response.get(key) or [None])[0]


def is_successful(response):
	"""PayPal also carried out the operation when it replies with a warning."""
	return get_nvp_value(response, "ACK") in ("Success", "SuccessWithWarning")


class PayPalSettings(Document):
	supported_currencies = (
		"AUD",
		"BRL",
		"CAD",
		"CZK",
		"DKK",
		"EUR",
		"HKD",
		"HUF",
		"ILS",
		"JPY",
		"MYR",
		"MXN",
		"TWD",
		"NZD",
		"NOK",
		"PHP",
		"PLN",
		"GBP",
		"RUB",
		"SGD",
		"SEK",
		"CHF",
		"THB",
		"TRY",
		"USD",
	)

	def __setup__(self):
		self.use_sandbox = 0

	def setup_sandbox_env(self, token):
		data = json.loads(frappe.db.get_value("Integration Request", token, "data"))
		self.use_sandbox = cint(frappe._dict(data).use_sandbox) or 0

	def validate(self):
		create_payment_gateway("PayPal")
		call_hook_method("payment_gateway_enabled", gateway="PayPal")
		if not self.flags.ignore_mandatory:
			self.validate_paypal_credentails()

	def on_update(self):
		pass

	def validate_transaction_currency(self, currency):
		if currency not in self.supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. PayPal does not support transactions in currency '{0}'"
				).format(currency)
			)

	def get_paypal_params_and_url(self):
		params = {
			"USER": self.api_username,
			"PWD": self.get_password(fieldname="api_password", raise_exception=False),
			"SIGNATURE": self.signature,
			"VERSION": "98",
			"METHOD": "GetPalDetails",
		}

		if hasattr(self, "use_sandbox") and self.use_sandbox:
			params.update(
				{
					"USER": frappe.conf.sandbox_api_username,
					"PWD": frappe.conf.sandbox_api_password,
					"SIGNATURE": frappe.conf.sandbox_signature,
				}
			)

		api_url = (
			"https://api-3t.sandbox.paypal.com/nvp"
			if (self.paypal_sandbox or self.use_sandbox)
			else "https://api-3t.paypal.com/nvp"
		)

		return params, api_url

	def validate_paypal_credentails(self):
		params, url = self.get_paypal_params_and_url()
		params = urlencode(params)

		try:
			res = make_nvp_request(url=url, data=params.encode("utf-8"))

			if not is_successful(res):
				raise Exception

		except Exception:
			frappe.throw(_("Invalid payment gateway credentials"))

	def get_payment_url(self, **kwargs):
		self.use_sandbox = cint(kwargs.get("use_sandbox", 0))

		response = self.execute_set_express_checkout(**kwargs)

		if self.paypal_sandbox or self.use_sandbox:
			return_url = "https://www.sandbox.paypal.com/cgi-bin/webscr?cmd=_express-checkout&token={0}"
		else:
			return_url = "https://www.paypal.com/cgi-bin/webscr?cmd=_express-checkout&token={0}"

		kwargs.update(
			{
				"token": get_nvp_value(response, "TOKEN"),
				"correlation_id": get_nvp_value(response, "CORRELATIONID"),
			}
		)

		create_request_log(kwargs, service_name="PayPal", name=kwargs["token"])

		return return_url.format(kwargs["token"])

	def execute_set_express_checkout(self, **kwargs):
		params, url = self.get_paypal_params_and_url()

		params.update(
			{
				"METHOD": "SetExpressCheckout",
				"returnUrl": get_url(f"{api_path}.get_express_checkout_details"),
				"cancelUrl": get_url("/payment-cancel"),
				"PAYMENTREQUEST_0_PAYMENTACTION": "SALE",
				"PAYMENTREQUEST_0_AMT": kwargs["amount"],
				"PAYMENTREQUEST_0_CURRENCYCODE": kwargs["currency"].upper(),
			}
		)

		if kwargs.get("subscription_details"):
			self.configure_recurring_payments(params, kwargs)

		params = urlencode(params)
		response = make_nvp_request(url, data=params.encode("utf-8"))

		if not is_successful(response) or not get_nvp_value(response, "TOKEN"):
			create_request_log(response, service_name="PayPal", status="Failed")
			frappe.throw(_("Looks like something is wrong with this site's Paypal configuration."))

		return response

	def configure_recurring_payments(self, params, kwargs):
		# removing the params as we have to setup rucurring payments
		for param in (
			"PAYMENTREQUEST_0_PAYMENTACTION",
			"PAYMENTREQUEST_0_AMT",
			"PAYMENTREQUEST_0_CURRENCYCODE",
		):
			del params[param]

		params.update(
			{
				"L_BILLINGTYPE0": "RecurringPayments",  # The type of billing agreement
				"L_BILLINGAGREEMENTDESCRIPTION0": kwargs["description"],
			}
		)


def get_paypal_and_transaction_details(token):
	doc = frappe.get_doc("PayPal Settings")
	doc.setup_sandbox_env(token)
	params, url = doc.get_paypal_params_and_url()

	integration_request = frappe.get_doc("Integration Request", token)
	data = json.loads(integration_request.data)

	return data, params, url


def setup_redirect(data, redirect_url, custom_redirect_to=None, redirect=True):
	redirect_to = data.get("redirect_to") or None
	redirect_message = data.get("redirect_message") or None

	if custom_redirect_to:
		redirect_to = custom_redirect_to

	if redirect_to:
		redirect_url += "&" + urlencode({"redirect_to": redirect_to})
	if redirect_message:
		redirect_url += "&" + urlencode({"redirect_message": redirect_message})

	# this is done so that functions called via hooks can update flags.redirect_to
	if redirect:
		frappe.local.response["type"] = "redirect"
		frappe.local.response["location"] = get_url(redirect_url)


# nosemgrep: guest-whitelisted-method, missing-argument-type-hint
@frappe.whitelist(allow_guest=True, xss_safe=True, methods=["GET"], rate_limit=None)
def get_express_checkout_details(token):
	try:
		doc = frappe.get_doc("PayPal Settings")
		doc.setup_sandbox_env(token)

		params, url = doc.get_paypal_params_and_url()
		params.update({"METHOD": "GetExpressCheckoutDetails", "TOKEN": token})

		response = make_nvp_request(url, data=params)

		payer_id = get_nvp_value(response, "PAYERID")

		if not is_successful(response) or not payer_id:
			frappe.respond_as_web_page(
				_("Something went wrong"),
				_(
					"Looks like something went wrong during the transaction. Since we haven't confirmed the payment, Paypal will automatically refund you this amount. If it doesn't, please send us an email and mention the Correlation ID: {0}."
				).format(get_nvp_value(response, "CORRELATIONID")),
				indicator_color="red",
				http_status_code=frappe.ValidationError.http_status_code,
			)

			return

		doc = frappe.get_doc("Integration Request", token)
		update_integration_request_status(
			token,
			{"payerid": payer_id, "payer_email": get_nvp_value(response, "EMAIL")},
			"Authorized",
			doc=doc,
		)

		frappe.local.response["type"] = "redirect"
		frappe.local.response["location"] = get_redirect_uri(doc, token, payer_id)

	except Exception:
		# PayPal returns the customer with a GET request, which is rolled back when it ends
		frappe.log_error(frappe.get_traceback(), defer_insert=True)


# nosemgrep: guest-whitelisted-method, missing-argument-type-hint
@frappe.whitelist(allow_guest=True, xss_safe=True, methods=["GET"], rate_limit=None)
def confirm_payment(token):
	response = None

	try:
		custom_redirect_to = None
		data, params, url = get_paypal_and_transaction_details(token)

		if is_already_completed(token):
			setup_redirect(data, get_success_url(data))
			return

		params.update(
			{
				"METHOD": "DoExpressCheckoutPayment",
				"PAYERID": data.get("payerid"),
				"TOKEN": token,
				"PAYMENTREQUEST_0_PAYMENTACTION": "SALE",
				"PAYMENTREQUEST_0_AMT": data.get("amount"),
				"PAYMENTREQUEST_0_CURRENCYCODE": data.get("currency").upper(),
			}
		)

		response = make_nvp_request(url, data=params)

		if is_successful(response):
			transaction_id = get_nvp_value(response, "PAYMENTINFO_0_TRANSACTIONID")
			if not transaction_id:
				respond_with_unconfirmed_payment(token, response)
				return

			update_integration_request_status(
				token,
				{
					"transaction_id": transaction_id,
					"correlation_id": get_nvp_value(response, "CORRELATIONID"),
				},
				"Completed",
			)

			if data.get("reference_doctype") and data.get("reference_docname"):
				custom_redirect_to = frappe.get_doc(
					data.get("reference_doctype"), data.get("reference_docname")
				).run_method("on_payment_authorized", "Completed")
				# PayPal returns the customer with a GET request
				frappe.db.commit()  # nosemgrep: whitelisted-side-effect-on-get

			redirect_url = get_success_url(data)
		else:
			redirect_url = "payment-failed"

		setup_redirect(data, redirect_url, custom_redirect_to)

	except Exception:
		respond_with_unconfirmed_payment(token, response)


# nosemgrep: guest-whitelisted-method, missing-argument-type-hint
@frappe.whitelist(allow_guest=True, xss_safe=True, methods=["GET"], rate_limit=None)
def create_recurring_profile(token, payerid):
	response = None

	try:
		custom_redirect_to = None
		updating = False
		data, params, url = get_paypal_and_transaction_details(token)

		if is_already_completed(token):
			setup_redirect(data, get_success_url(data))
			return

		addons = data.get("addons")
		subscription_details = data.get("subscription_details")

		if data.get("subscription_id"):
			if addons:
				updating = True
			manage_recurring_payment_profile_status(data["subscription_id"], "Cancel", params, url)

		params.update(
			{
				"METHOD": "CreateRecurringPaymentsProfile",
				"PAYERID": payerid,
				"TOKEN": token,
				"DESC": data.get("description"),
				"BILLINGPERIOD": subscription_details.get("billing_period"),
				"BILLINGFREQUENCY": subscription_details.get("billing_frequency"),
				"AMT": data.get("subscription_amount"),
				"CURRENCYCODE": data.get("currency").upper(),
				"INITAMT": data.get("upfront_amount"),
			}
		)

		status_changed_to = "Completed" if data.get("starting_immediately") or updating else "Verified"

		starts_at = get_datetime(subscription_details.get("start_date")) or frappe.utils.now_datetime()
		starts_at = starts_at.replace(tzinfo=ZoneInfo(get_system_timezone())).astimezone(ZoneInfo("UTC"))

		# "PROFILESTARTDATE": datetime.utcfromtimestamp(get_timestamp(starts_at)).isoformat()
		params.update({"PROFILESTARTDATE": starts_at.isoformat()})

		response = make_nvp_request(url, data=params)

		if is_successful(response):
			profile_id = get_nvp_value(response, "PROFILEID")
			if not profile_id:
				respond_with_unconfirmed_payment(token, response)
				return

			update_integration_request_status(
				token,
				{
					"profile_id": profile_id,
				},
				"Completed",
			)

			if data.get("reference_doctype") and data.get("reference_docname"):
				data["subscription_id"] = profile_id

				frappe.flags.data = data
				custom_redirect_to = frappe.get_doc(
					data.get("reference_doctype"), data.get("reference_docname")
				).run_method("on_payment_authorized", status_changed_to)
				# PayPal returns the customer with a GET request
				frappe.db.commit()  # nosemgrep: whitelisted-side-effect-on-get

			redirect_url = get_success_url(data)
		else:
			redirect_url = "payment-failed"

		setup_redirect(data, redirect_url, custom_redirect_to)

	except Exception:
		respond_with_unconfirmed_payment(token, response)


def is_already_completed(token):
	"""Whether the payment is recorded, so that a page refresh doesn't charge or book it again."""
	return frappe.db.get_value("Integration Request", token, "status") == "Completed"


def get_success_url(data):
	return "payment-success?doctype={}&docname={}".format(
		data.get("reference_doctype"), data.get("reference_docname")
	)


def respond_with_unconfirmed_payment(token, response=None):
	"""Handle a payment that PayPal may have taken but that we could not record.

	The customer may already be charged, so don't call it a failure and invite a second payment.
	"""
	correlation_id = get_nvp_value(response or {}, "CORRELATIONID")
	details = f"Token: {token}\nCorrelation ID: {correlation_id}\n\n{frappe.get_traceback()}".strip()

	frappe.log_error(
		title="PayPal payment could not be confirmed",
		message=details,
		defer_insert=True,  # a plain insert is rolled back with the GET request
	)
	frappe.respond_as_web_page(
		_("Payment could not be confirmed"),
		_(
			"We could not confirm your payment with PayPal, but you may already have been charged. Please do not pay again. Contact us and mention this reference: {0}."
		).format(escape_html(correlation_id or token)),
		indicator_color="orange",
		http_status_code=frappe.ValidationError.http_status_code,
	)

	# saving the status commits, so first undo what a failed step left behind
	frappe.db.rollback()

	# the deferred log is lost if Redis restarts, so keep a permanent record too
	if frappe.db.exists("Integration Request", token):
		doc = frappe.get_doc("Integration Request", token)
		doc.error = details
		update_integration_request_status(
			token, {"correlation_id": correlation_id} if correlation_id else {}, doc.status, doc=doc
		)


def update_integration_request_status(token, data, status, error=False, doc=None):
	if not doc:
		doc = frappe.get_doc("Integration Request", token)

	doc.update_status(data, status)


def get_redirect_uri(doc, token, payerid):
	data = json.loads(doc.data)

	if data.get("subscription_details"):
		return get_url(f"{api_path}.create_recurring_profile?token={token}&payerid={payerid}")
	else:
		return get_url(f"{api_path}.confirm_payment?token={token}")


def manage_recurring_payment_profile_status(profile_id, action, args, url):
	args.update(
		{
			"METHOD": "ManageRecurringPaymentsProfileStatus",
			"PROFILEID": profile_id,
			"ACTION": action,
		}
	)

	response = make_nvp_request(url, data=args)

	# error code 11556 indicates profile is not in active state(or already cancelled)
	# thus could not cancel the subscription.
	# thus raise an exception only if the error code is not equal to 11556

	if not is_successful(response) and get_nvp_value(response, "L_ERRORCODE0") != "11556":
		frappe.throw(_("Failed while amending subscription"))


@frappe.whitelist(allow_guest=True, methods=["POST"], rate_limit=None)  # nosemgrep: guest-whitelisted-method
def ipn_handler():
	try:
		data = frappe.local.form_dict

		validate_ipn_request(data)

		data.update({"payment_gateway": "PayPal"})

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
			method="payments.payment_gateways.doctype.paypal_settings.paypal_settings.handle_subscription_notification",
			queue="long",
			timeout=600,
			is_async=True,
			**{"doctype": "Integration Request", "docname": doc.name},
		)

	except frappe.InvalidStatusError:
		pass
	except Exception as e:
		frappe.log(frappe.log_error(title=e))


def validate_ipn_request(data):
	def _throw():
		frappe.throw(_("In Valid Request"), exc=frappe.InvalidStatusError)

	if not data.get("recurring_payment_id"):
		_throw()

	doc = frappe.get_doc("PayPal Settings")
	params, url = doc.get_paypal_params_and_url()

	params.update(
		{
			"METHOD": "GetRecurringPaymentsProfileDetails",
			"PROFILEID": data.get("recurring_payment_id"),
		}
	)

	params = urlencode(params)
	res = make_nvp_request(url=url, data=params.encode("utf-8"))

	if not is_successful(res):
		_throw()


def handle_subscription_notification(doctype, docname):
	call_hook_method("handle_subscription_notification", doctype=doctype, docname=docname)

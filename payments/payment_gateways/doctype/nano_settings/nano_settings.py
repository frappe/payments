# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

import json
from urllib.parse import urlencode, urlparse

import frappe
from frappe import _
from frappe.integrations.utils import create_request_log
from frappe.model.document import Document
from frappe.utils import call_hook_method, get_url

from payments.payment_gateways.nano.account import is_valid_account
from payments.payment_gateways.nano.amount import (
	apply_tag,
	decimal_string,
	fiat_to_raw,
	parse_decimal,
	payment_uri,
	raw_to_xno,
	tag_for,
)
from payments.payment_gateways.nano.rpc import NanoRPC, NanoRPCError, find_payments
from payments.utils import create_payment_gateway

SERVICE_NAME = "Nano"


class NanoSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		account: DF.Data
		node_url: DF.Data
		price_currency: DF.Link
		redirect_url: DF.Data | None
		xno_price: DF.Data
	# end: auto-generated types

	def validate(self):
		self.account = (self.account or "").strip()
		self.node_url = (self.node_url or "").strip()
		self.xno_price = (self.xno_price or "").strip()

		if not is_valid_account(self.account):
			frappe.throw(_("Receiving Account is not a valid Nano account"))

		parsed = urlparse(self.node_url)
		if parsed.scheme not in ("http", "https") or not parsed.netloc:
			frappe.throw(_("Node RPC URL must be an http or https URL"))

		try:
			digits, _scale = parse_decimal(self.xno_price)
		except ValueError:
			digits = 0
		if not digits:
			frappe.throw(_("Price of 1 XNO must be a decimal number greater than zero"))

	def on_update(self):
		create_payment_gateway(SERVICE_NAME)
		call_hook_method("payment_gateway_enabled", gateway=SERVICE_NAME)

	def validate_transaction_currency(self, currency):
		if currency != self.price_currency:
			frappe.throw(
				_(
					"Please select another payment method. Nano is set up for payments in {0}, not in '{1}'"
				).format(self.price_currency, currency)
			)

	def get_payment_url(self, **kwargs):
		self.validate_transaction_currency(kwargs.get("currency"))

		integration_request = create_request_log(kwargs, service_name=SERVICE_NAME)
		amount_raw = self.get_amount_raw(kwargs.get("amount"), integration_request.name)

		data = json.loads(integration_request.data)
		data.update({"nano_account": self.account, "nano_amount_raw": str(amount_raw)})
		integration_request.db_set("data", frappe.as_json(data), update_modified=False)

		return get_url(f"./nano_checkout?token={integration_request.name}")

	def get_amount_raw(self, amount, reference: str) -> int:
		"""Exact amount to pay in raw: the converted total plus a tag unique to ``reference``."""
		try:
			raw = fiat_to_raw(decimal_string(amount), self.xno_price)
		except ValueError:
			frappe.throw(_("Invalid amount for a Nano payment"))
		return apply_tag(raw, tag_for(reference))

	def check_payment(self, token: str) -> dict:
		"""Look for the payment of an Integration Request on the node and settle it once.

		Returns ``{"status": "Completed", "redirect_to": ...}`` once paid,
		``{"status": "Pending"}`` while nothing matching has arrived, and
		``{"status": "Error"}`` if the node can't be queried.
		"""
		# lock the request so concurrent checks can't settle it twice
		status = frappe.db.get_value("Integration Request", token, "status", for_update=True)
		integration_request = frappe.get_doc("Integration Request", token)
		if integration_request.integration_request_service != SERVICE_NAME:
			frappe.throw(_("Invalid token"))

		data = frappe._dict(json.loads(integration_request.data))

		if status == "Completed":
			return self.finalize_request(data)
		if status in ("Cancelled", "Failed"):
			frappe.throw(_("This payment request is no longer valid"))

		try:
			rpc = NanoRPC(self.node_url)
			hashes = find_payments(rpc, data.nano_account, int(data.nano_amount_raw))
		except NanoRPCError:
			frappe.log_error(title="Nano node error")
			return {"status": "Error", "message": _("Could not check the payment. Please try again.")}

		block_hash = next((h for h in hashes if not self.is_settled(h)), None)
		if not block_hash:
			return {"status": "Pending"}

		integration_request.db_set(
			{
				"status": "Completed",
				"request_id": block_hash,
				"output": frappe.as_json({"block_hash": block_hash, "amount_raw": data.nano_amount_raw}),
			},
			update_modified=False,
		)

		custom_redirect_to = None
		if data.reference_doctype and data.reference_docname:
			try:
				custom_redirect_to = frappe.get_doc(
					data.reference_doctype, data.reference_docname
				).run_method("on_payment_authorized", "Completed")
			except Exception:
				frappe.log_error(frappe.get_traceback())

		return self.finalize_request(data, custom_redirect_to)

	def is_settled(self, block_hash: str) -> bool:
		"""A block can settle only one payment request."""
		return bool(
			frappe.db.exists(
				"Integration Request",
				{
					"integration_request_service": SERVICE_NAME,
					"status": "Completed",
					"request_id": block_hash,
				},
			)
		)

	def finalize_request(self, data, custom_redirect_to=None) -> dict:
		redirect_to = custom_redirect_to or data.get("redirect_to")
		params = {"doctype": data.get("reference_doctype"), "docname": data.get("reference_docname")}
		if redirect_to:
			params["redirect_to"] = redirect_to
		if data.get("redirect_message"):
			params["redirect_message"] = data.get("redirect_message")

		redirect_url = self.redirect_url or "payment-success?" + urlencode(params)
		return {"status": "Completed", "redirect_to": redirect_url}


def get_checkout_details(token: str) -> frappe._dict:
	"""Details shown on the checkout page for an Integration Request."""
	integration_request = frappe.get_doc("Integration Request", token)
	if integration_request.integration_request_service != SERVICE_NAME:
		raise frappe.ValidationError(_("Invalid token"))

	data = frappe._dict(json.loads(integration_request.data))
	amount_raw = int(data.nano_amount_raw)
	return frappe._dict(
		token=token,
		status=integration_request.status,
		title=data.get("title"),
		description=data.get("description"),
		amount=data.get("amount"),
		currency=data.get("currency"),
		account=data.nano_account,
		amount_raw=str(amount_raw),
		amount_xno=raw_to_xno(amount_raw),
		uri=payment_uri(data.nano_account, amount_raw),
	)

# Copyright (c) 2020, Frappe Technologies and Contributors
# License: MIT. See LICENSE

import json
from unittest.mock import patch
from urllib.parse import parse_qsl, urljoin, urlsplit

import frappe
from frappe.tests import IntegrationTestCase

from payments.payment_gateways.doctype.paytm_settings.paytm_settings import finalize_request
from payments.templates.pages import payment_success


class TestPaytmSettings(IntegrationTestCase):
	def test_completed_order_redirects_from_callback_to_its_confirmation(self):
		gateway = frappe.get_doc({"doctype": "Payment Gateway", "gateway": "Paytm Test & QA"}).insert()
		callback = (
			"/api/method/payments.payment_gateways.doctype.paytm_settings.paytm_settings.verify_transaction"
		)
		reference = {"doctype": gateway.doctype, "docname": gateway.name}
		return_url = "/orders?view=paid&lang=en"
		message = "Thank you + receipt"
		for options in (
			{},
			{"redirect_message": message},
			{"redirect_to": return_url, "redirect_message": message},
		):
			with self.subTest(options=options):
				order = frappe.get_doc(
					{
						"doctype": "Integration Request",
						"data": json.dumps(
							{
								"reference_doctype": gateway.doctype,
								"reference_docname": gateway.name,
								**options,
							}
						),
					}
				).insert()

				with patch.dict(frappe.local.response):
					finalize_request(order.name, {"STATUS": "TXN_SUCCESS"})
					self.assertEqual(frappe.local.response.type, "redirect")
					target = urlsplit(urljoin(callback, frappe.local.response.location))

				self.assertEqual(order.reload().status, "Completed")
				self.assertEqual(target.path, "/payment-success")
				query = dict(parse_qsl(target.query, strict_parsing=True))
				self.assertEqual(query, {**reference, **options})
				with patch.dict(frappe.local.form_dict, query, clear=True):
					context = frappe._dict()
					payment_success.get_context(context)
				self.assertEqual(context.payment_message, "")

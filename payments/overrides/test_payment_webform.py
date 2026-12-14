# Copyright (c) 2026, Frappe Technologies and Contributors
# License: MIT. See LICENSE
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests import IntegrationTestCase
from frappe.website.doctype.web_form.web_form import WebForm

from payments.overrides.payment_webform import PaymentWebForm, accept
from payments.payment_gateways.doctype.paytm_settings.paytm_settings import PaytmSettings
from payments.utils.utils import build_checkout_url


class TestPaymentWebForm(IntegrationTestCase):
	def make_event_web_form(self):
		web_form = frappe.get_doc(
			{
				"doctype": "Web Form",
				"title": "_Test Payments Event Form",
				"route": "test-payments-event-form",
				"doc_type": "Event",
				"module": "Website",
				"published": 1,
				"login_required": 0,
				"web_form_fields": [
					{"fieldname": "subject", "fieldtype": "Data", "label": "Subject", "reqd": 1},
					{"fieldname": "description", "fieldtype": "Text", "label": "Description"},
					{"fieldname": "starts_on", "fieldtype": "Datetime", "label": "Starts On", "reqd": 1},
				],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.delete_doc, "Web Form", web_form.name, force=True, ignore_permissions=True)
		return web_form

	def test_guest_cannot_choose_the_target_doctype(self):
		web_form = self.make_event_web_form()
		subject = "_Test Payments Web Form Target"
		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")

		with patch("frappe.utils.global_search.update_global_search"):
			doc = accept(
				web_form=web_form.name,
				data={
					"doctype": "ToDo",
					"subject": subject,
					"description": "Must be saved only as the configured Event",
					"starts_on": "2030-01-01 10:00:00",
				},
			)

		self.assertEqual(doc.doctype, "Event")
		self.assertEqual(doc.owner, "Guest")
		self.assertTrue(frappe.db.exists("Event", {"subject": subject}))
		self.assertFalse(
			frappe.db.exists("ToDo", {"description": "Must be saved only as the configured Event"})
		)

	@patch("payments.overrides.payment_webform.frappe_web_form_accept")
	def test_payment_redirect_wraps_frappe_accept(self, frappe_accept):
		response_doc = MagicMock()
		saved_doc = MagicMock()
		saved_doc.get.return_value = False
		frappe_accept.return_value = response_doc
		payment_web_form = MagicMock()
		payment_web_form.get.return_value = 1
		payment_web_form.get_payment_gateway_url.return_value = "https://pay.example/checkout"

		with (
			patch.object(frappe, "flags", frappe._dict(web_form_doc=saved_doc)),
			patch.object(frappe, "get_cached_doc", return_value=payment_web_form),
		):
			result = accept(
				web_form="_Test Payment Form",
				data={"doctype": "Event"},
				web_form_request_key="request-key",
				for_payment=False,
			)

		frappe_accept.assert_called_once_with(
			web_form="_Test Payment Form",
			data={"doctype": "Event"},
			web_form_request_key="request-key",
		)
		payment_web_form.get_payment_gateway_url.assert_called_once_with(saved_doc)
		self.assertEqual(result, "https://pay.example/checkout")

	@patch("payments.overrides.payment_webform.frappe_web_form_accept")
	def test_paid_document_skips_payment_redirect(self, frappe_accept):
		response_doc = MagicMock()
		saved_doc = MagicMock()
		saved_doc.get.return_value = True
		frappe_accept.return_value = response_doc
		payment_web_form = MagicMock()
		payment_web_form.get.return_value = 1

		with (
			patch.object(frappe, "flags", frappe._dict(web_form_doc=saved_doc)),
			patch.object(frappe, "get_cached_doc", return_value=payment_web_form),
		):
			result = accept(web_form="_Test Payment Form", data={}, for_payment=True)

		self.assertIs(result, response_doc)
		payment_web_form.get_payment_gateway_url.assert_not_called()

	@patch("payments.overrides.payment_webform.frappe_web_form_accept")
	def test_non_payment_web_form_ignores_client_payment_flag(self, frappe_accept):
		response_doc = MagicMock()
		saved_doc = MagicMock()
		saved_doc.get.return_value = False
		frappe_accept.return_value = response_doc
		payment_web_form = MagicMock()
		payment_web_form.get.return_value = 0

		with (
			patch.object(frappe, "flags", frappe._dict(web_form_doc=saved_doc)),
			patch.object(frappe, "get_cached_doc", return_value=payment_web_form),
		):
			result = accept(web_form="_Test Payment Form", data={}, for_payment=True)

		self.assertIs(result, response_doc)
		payment_web_form.get_payment_gateway_url.assert_not_called()

	def test_payment_validation_runs_during_submission_validation(self):
		web_form = PaymentWebForm({"doctype": "Web Form", "accept_payment": 1})
		doc = MagicMock()
		doc.get.return_value = False
		events = []

		with patch.object(WebForm, "validate_submission", autospec=True) as core_validation:
			core_validation.side_effect = lambda *args, **kwargs: events.append("core")
			doc.run_method.side_effect = lambda *args, **kwargs: events.append("payment")
			web_form.validate_submission(doc, uploaded_fields={"attachment"})

		core_validation.assert_called_once_with(web_form, doc, uploaded_fields={"attachment"})
		doc.run_method.assert_called_once_with("validate_payment")
		self.assertEqual(events, ["core", "payment"])


# The Web Form override is the one production consumer of build_checkout_url.
# Nothing tested the URL it builds, which is how it went unnoticed that the
# kwargs it sends omit `payment_gateway`, a key Stripe's checkout page requires.


def _checkout_expected_keys() -> dict[str, tuple]:
	"""Every checkout page's expected_keys, discovered rather than listed.

	Discovery matters: a hardcoded list silently stops covering a page added
	later, which is the same instance-vs-class mistake this test exists to catch.
	The *_confirmation pages are excluded — they are return-URL handlers, not
	entry points the Web Form builds a URL for.
	"""
	import importlib
	import pathlib

	pages = pathlib.Path(frappe.get_app_path("payments")) / "templates" / "pages"
	found = {}
	for path in sorted(pages.glob("*_checkout.py")):
		module = importlib.import_module(f"payments.templates.pages.{path.stem}")
		keys = getattr(module, "expected_keys", None)
		if keys:
			found[path.stem] = keys
	return found


# Paytm is the v1 gateway used here because its settings doctype is a Single
# (so frappe.get_doc resolves it with no fixture and no credentials) and its
# get_payment_url only builds a URL. Nothing about the defect is Paytm-specific:
# it is the kwargs the Web Form sends, for every v1 gateway.
GATEWAY = "_Test Paytm Gateway"


class TestPaymentWebFormCheckout(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.delete_doc("Payment Gateway", GATEWAY, force=True, ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "Payment Gateway",
				"gateway": GATEWAY,
				"gateway_settings": "Paytm Settings",
				"gateway_controller": "Paytm Settings",
			}
		).insert(ignore_permissions=True)
		cls.web_form = cls._make_web_form()
		cls.doc = frappe.get_doc({"doctype": "ToDo", "description": "web form payment probe"}).insert(
			ignore_permissions=True
		)

	@classmethod
	def _make_web_form(cls):
		frappe.delete_doc("Web Form", "test-payment-webform", force=True, ignore_permissions=True)
		return frappe.get_doc(
			{
				"doctype": "Web Form",
				"title": "test-payment-webform",
				"route": "test-payment-webform",
				"doc_type": "ToDo",
				"module": "Payments",
				"accept_payment": 1,
				"payment_gateway": GATEWAY,
				"amount": 42,
				"currency": "EUR",
				"web_form_fields": [
					{"fieldname": "description", "fieldtype": "Small Text", "label": "Description"}
				],
			}
		).insert(ignore_permissions=True)

	def test_the_override_is_mixed_into_web_form(self):
		"""Everything below depends on hooks.py's extend_doctype_class actually
		taking effect for a Web Form loaded from the database."""
		self.assertTrue(hasattr(self.web_form, "get_payment_gateway_url"))

	def test_the_gateway_name_reaches_the_v1_controller(self):
		"""Stripe's checkout page lists `payment_gateway` in expected_keys and
		redirect_to_message's "someone sent you to an incomplete URL" when any
		expected key is missing — so a Web Form payment through Stripe never
		reached a checkout. The Web Form's payment_details dict has never carried
		the key (it is absent on develop too, where the call was
		`controller.get_payment_url(**payment_details)`).
		"""
		url = self.web_form.get_payment_gateway_url(self.doc)
		query = parse_qs(urlparse(url).query)
		self.assertEqual(query.get("payment_gateway"), [GATEWAY])

	def test_the_webform_sends_every_key_a_v1_checkout_page_expects(self):
		"""The invariant behind the test above, stated where it can catch the next
		omission: whatever the Web Form sends must cover what a v1 checkout page
		requires.

		Asserted against the UNION of every checkout page's expected_keys, not
		Stripe's alone. Neither list is a superset of the other — Stripe requires
		payment_gateway and omits order_id; braintree, gocardless and razorpay do
		the reverse — so pinning one gateway would have missed a regression that
		dropped order_id.
		"""
		pages = _checkout_expected_keys()
		# Without this the test passes vacuously if discovery ever returns nothing.
		self.assertGreaterEqual(len(pages), 4, f"discovery found only {sorted(pages)}")
		required = set()
		for page, keys in pages.items():
			required |= set(keys)
			self.assertTrue(keys, f"{page} declared no expected_keys")
		self.assertIn("payment_gateway", required)
		self.assertIn("order_id", required)

		with patch.object(PaytmSettings, "get_payment_url", return_value="/probe") as sent:
			self.web_form.get_payment_gateway_url(self.doc)
		kwargs = sent.call_args.kwargs
		self.assertEqual(
			required - set(kwargs),
			set(),
			"the Web Form omitted a key a checkout page requires",
		)

	def test_the_builder_passes_the_gateway_name_on_to_a_v1_controller(self):
		"""The same invariant one layer down: build_checkout_url takes
		payment_gateway as a NAMED parameter, so it is no longer part of **kwargs
		and has to be forwarded explicitly."""
		with patch.object(PaytmSettings, "get_payment_url", return_value="/probe") as sent:
			build_checkout_url(payment_gateway=GATEWAY, amount=1, currency="EUR")
		self.assertEqual(sent.call_args.kwargs.get("payment_gateway"), GATEWAY)

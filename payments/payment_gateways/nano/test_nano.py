# Copyright (c) 2026, Frappe Technologies and Contributors
# License: MIT. See LICENSE
from unittest.mock import MagicMock

import requests
from frappe.tests import UnitTestCase

from payments.payment_gateways.nano.account import (
	account_to_public_key,
	is_valid_account,
	public_key_to_account,
)
from payments.payment_gateways.nano.amount import (
	TAG_MODULUS,
	apply_tag,
	decimal_string,
	fiat_to_raw,
	get_tag,
	parse_decimal,
	payment_uri,
	raw_to_xno,
	tag_for,
	xno_to_raw,
)
from payments.payment_gateways.nano.rpc import NanoRPC, NanoRPCError, find_payments

GENESIS = "nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"
GENESIS_KEY = "E89208DD038FBB269987689621D52292AE9C35941A7484756ECCED92A65093BA"
BURN = "nano_1111111111111111111111111111111111111111111111111111hifc8npp"

HASH_A = "A" * 64
HASH_B = "B" * 64
HASH_C = "C" * 64


class TestNanoAccount(UnitTestCase):
	def test_known_accounts_are_valid(self):
		for account in (GENESIS, BURN, "xrb_" + GENESIS[5:], "xrb_" + BURN[5:]):
			self.assertTrue(is_valid_account(account), account)

	def test_decodes_public_key(self):
		self.assertEqual(account_to_public_key(GENESIS).hex().upper(), GENESIS_KEY)
		self.assertEqual(account_to_public_key(BURN), bytes(32))

	def test_encodes_public_key(self):
		self.assertEqual(public_key_to_account(bytes.fromhex(GENESIS_KEY)), GENESIS)
		self.assertEqual(public_key_to_account(bytes(32)), BURN)
		with self.assertRaises(ValueError):
			public_key_to_account(bytes(31))

	def test_rejects_bad_checksum(self):
		bad = GENESIS[:-1] + ("1" if GENESIS[-1] != "1" else "3")
		self.assertFalse(is_valid_account(bad))
		with self.assertRaisesRegex(ValueError, "checksum"):
			account_to_public_key(bad)

	def test_rejects_changed_key(self):
		body = GENESIS[5:]
		changed = body[:10] + ("1" if body[10] != "1" else "3") + body[11:]
		self.assertFalse(is_valid_account("nano_" + changed))

	def test_rejects_malformed_accounts(self):
		for account in (
			"",
			None,
			123,
			"ban_" + GENESIS[5:],
			GENESIS[5:],
			GENESIS[:-1],
			GENESIS + "1",
			GENESIS.upper(),
			GENESIS[:20] + "0" + GENESIS[21:],  # 0 is not in the alphabet
			GENESIS[:20] + "l" + GENESIS[21:],  # neither is l
			"nano_5" + GENESIS[6:],  # first character can only be 1 or 3
		):
			self.assertFalse(is_valid_account(account), account)


class TestNanoAmount(UnitTestCase):
	def test_parse_decimal(self):
		self.assertEqual(parse_decimal("12.50"), (1250, 2))
		self.assertEqual(parse_decimal("7"), (7, 0))
		self.assertEqual(parse_decimal(7), (7, 0))
		self.assertEqual(parse_decimal(" 0.1 "), (1, 1))
		self.assertEqual(parse_decimal("3."), (3, 0))

	def test_parse_decimal_rejects_invalid_input(self):
		for value in ("-1", "1e5", "abc", "", ".5", "1,5", None, 1.5, True):
			with self.assertRaises(ValueError, msg=repr(value)):
				parse_decimal(value)

	def test_xno_raw_round_trip(self):
		self.assertEqual(xno_to_raw("1"), 10**30)
		self.assertEqual(xno_to_raw("0.000001"), 10**24)
		self.assertEqual(xno_to_raw("1.000000000000000000000000000001"), 10**30 + 1)
		self.assertEqual(raw_to_xno(10**30), "1")
		self.assertEqual(raw_to_xno(0), "0")
		self.assertEqual(raw_to_xno(1), "0.000000000000000000000000000001")
		self.assertEqual(raw_to_xno(1_500000_000000000000000000000000), "1.5")
		with self.assertRaises(ValueError):
			xno_to_raw("0.0000000000000000000000000000001")
		with self.assertRaises(ValueError):
			raw_to_xno(-1)

	def test_fiat_to_raw_exact(self):
		# 10.00 at 2.5 per XNO is exactly 4 XNO
		self.assertEqual(fiat_to_raw("10.00", "2.5"), 4 * 10**30)
		self.assertEqual(fiat_to_raw("1", "1"), 10**30)

	def test_fiat_to_raw_rounds_up_to_tag_step(self):
		# 1 / 3 XNO = 0.333333... rounded up to 0.333334
		self.assertEqual(fiat_to_raw("1", "3"), 333334 * 10**24)
		self.assertEqual(fiat_to_raw("1", "3") % TAG_MODULUS, 0)
		# large values stay exact
		self.assertEqual(fiat_to_raw("123456789.12", "0.01"), 12345678912 * 10**30)

	def test_fiat_to_raw_rejects_zero(self):
		with self.assertRaises(ValueError):
			fiat_to_raw("10", "0")
		with self.assertRaises(ValueError):
			fiat_to_raw("0.00", "1")

	def test_decimal_string(self):
		self.assertEqual(decimal_string(10.1), "10.100000000")
		self.assertEqual(decimal_string(" 5.25 "), "5.25")
		self.assertEqual(decimal_string(3), "3")
		self.assertEqual(fiat_to_raw(decimal_string(10.1), "1"), xno_to_raw("10.1"))

	def test_tags(self):
		raw = apply_tag(4 * 10**30, 42)
		self.assertEqual(raw, 4 * 10**30 + 42)
		self.assertEqual(get_tag(raw), 42)
		self.assertEqual(get_tag(str(raw)), 42)
		with self.assertRaises(ValueError):
			apply_tag(4 * 10**30 + 1, 42)
		with self.assertRaises(ValueError):
			apply_tag(10**30, 0)
		with self.assertRaises(ValueError):
			apply_tag(10**30, TAG_MODULUS)

	def test_tag_for_is_stable_and_in_range(self):
		self.assertEqual(tag_for("abc"), tag_for("abc"))
		self.assertNotEqual(tag_for("abc"), tag_for("abd"))
		for reference in ("a", "b", "c", "0123456789"):
			self.assertTrue(0 < tag_for(reference) < TAG_MODULUS)

	def test_payment_uri(self):
		self.assertEqual(payment_uri(GENESIS, 10**30 + 5), f"nano:{GENESIS}?amount={10**30 + 5}")


def make_rpc(responses):
	"""NanoRPC whose HTTP session returns ``responses[action]``."""
	session = MagicMock()

	def post(url, json, timeout):
		response = MagicMock()
		value = responses[json["action"]]
		if isinstance(value, Exception):
			raise value
		response.json.return_value = value
		return response

	session.post.side_effect = post
	return NanoRPC("http://node.test:7076", session=session), session


class TestNanoRPC(UnitTestCase):
	def test_requires_url(self):
		with self.assertRaises(NanoRPCError):
			NanoRPC("")

	def test_receivable_request_and_parsing(self):
		rpc, session = make_rpc(
			{
				"receivable": {
					"blocks": {
						HASH_A: {"amount": "1000", "source": BURN},
						HASH_B: "2000",
						"not-a-hash": {"amount": "1"},
						HASH_C: {"amount": "1.5"},
					}
				}
			}
		)
		self.assertEqual(rpc.receivable(GENESIS, threshold=1000), {HASH_A: 1000, HASH_B: 2000})
		payload = session.post.call_args.kwargs["json"]
		self.assertEqual(payload["action"], "receivable")
		self.assertEqual(payload["account"], GENESIS)
		self.assertEqual(payload["threshold"], "1000")
		self.assertEqual(payload["include_only_confirmed"], "true")

	def test_receivable_empty(self):
		# nodes return an empty string when there is nothing to list
		rpc, _ = make_rpc({"receivable": {"blocks": ""}})
		self.assertEqual(rpc.receivable(GENESIS), {})

	def test_received_uses_source_hash_and_skips_unconfirmed(self):
		rpc, session = make_rpc(
			{
				"account_history": {
					"history": [
						{
							"type": "state",
							"subtype": "receive",
							"link": HASH_A,
							"amount": "5",
							"confirmed": "true",
						},
						{
							"type": "state",
							"subtype": "receive",
							"link": HASH_B,
							"amount": "6",
							"confirmed": "false",
						},
						{
							"type": "state",
							"subtype": "send",
							"link": HASH_C,
							"amount": "7",
							"confirmed": "true",
						},
						{"type": "state", "subtype": "receive", "amount": "8", "confirmed": "true"},
						"garbage",
					]
				}
			}
		)
		self.assertEqual(rpc.received(GENESIS), {HASH_A: 5})
		self.assertEqual(session.post.call_args.kwargs["json"]["raw"], "true")

	def test_received_on_unopened_account(self):
		rpc, _ = make_rpc({"account_history": {"error": "Account not found"}})
		self.assertEqual(rpc.received(GENESIS), {})

	def test_node_errors(self):
		rpc, _ = make_rpc({"receivable": {"error": "Bad account number"}})
		with self.assertRaisesRegex(NanoRPCError, "Bad account number"):
			rpc.receivable(GENESIS)

		rpc, _ = make_rpc({"account_history": {"error": "Internal error"}})
		with self.assertRaises(NanoRPCError):
			rpc.received(GENESIS)

		rpc, _ = make_rpc({"receivable": requests.ConnectionError("refused")})
		with self.assertRaisesRegex(NanoRPCError, "Node request failed"):
			rpc.receivable(GENESIS)

		rpc, _ = make_rpc({"receivable": ["not", "a", "dict"]})
		with self.assertRaises(NanoRPCError):
			rpc.receivable(GENESIS)

		rpc, _ = make_rpc({"receivable": {"blocks": ["x"]}})
		with self.assertRaises(NanoRPCError):
			rpc.receivable(GENESIS)

		rpc, _ = make_rpc({"account_history": {"history": {"x": 1}}})
		with self.assertRaises(NanoRPCError):
			rpc.received(GENESIS)

	def test_http_error(self):
		session = MagicMock()
		session.post.return_value.raise_for_status.side_effect = requests.HTTPError("502")
		with self.assertRaises(NanoRPCError):
			NanoRPC("http://node.test", session=session).receivable(GENESIS)


class TestFindPayments(UnitTestCase):
	def test_matches_exact_amount_only(self):
		expected = 4 * 10**30 + 42
		rpc, _ = make_rpc(
			{
				"receivable": {
					"blocks": {
						HASH_A: {"amount": str(expected - 1)},
						HASH_B: {"amount": str(expected + 1)},
						HASH_C: {"amount": str(expected)},
					}
				},
				"account_history": {"history": ""},
			}
		)
		self.assertEqual(find_payments(rpc, GENESIS, expected), [HASH_C])

	def test_finds_received_payment(self):
		expected = 10**30 + 7
		rpc, _ = make_rpc(
			{
				"receivable": {"blocks": ""},
				"account_history": {
					"history": [
						{"subtype": "receive", "link": HASH_A, "amount": str(expected), "confirmed": "true"},
						{"subtype": "receive", "link": HASH_B, "amount": str(10**30), "confirmed": "true"},
					]
				},
			}
		)
		self.assertEqual(find_payments(rpc, GENESIS, expected), [HASH_A])

	def test_lists_each_hash_once_receivable_first(self):
		expected = 10**30 + 7
		rpc, _ = make_rpc(
			{
				"receivable": {"blocks": {HASH_B: {"amount": str(expected)}}},
				"account_history": {
					"history": [
						{"subtype": "receive", "link": HASH_A, "amount": str(expected)},
						{"subtype": "receive", "link": HASH_B, "amount": str(expected)},
					]
				},
			}
		)
		self.assertEqual(find_payments(rpc, GENESIS, expected), [HASH_B, HASH_A])

	def test_nothing_found(self):
		rpc, _ = make_rpc({"receivable": {"blocks": ""}, "account_history": {"history": ""}})
		self.assertEqual(find_payments(rpc, GENESIS, 10**30), [])

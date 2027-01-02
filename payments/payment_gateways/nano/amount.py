# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

"""Exact amount handling for Nano.

1 XNO is 10^30 raw. All values are handled as integers or decimal strings,
floats are never used.
"""

import re

RAW_PER_XNO = 10**30

# Payment amounts are rounded up to this step (0.000001 XNO). The digits below
# it carry a per payment tag, so every payment request has its own exact amount.
TAG_DIGITS = 24
TAG_MODULUS = 10**TAG_DIGITS

_DECIMAL = re.compile(r"^(\d+)(?:\.(\d*))?$")


def parse_decimal(value) -> tuple[int, int]:
	"""Return ``(digits, scale)`` so that ``value == digits / 10**scale``.

	Accepts ``str`` and ``int``. A ``float`` is rejected, since it cannot be
	converted without losing precision.
	"""
	if isinstance(value, bool) or not isinstance(value, str | int):
		raise ValueError("Amount must be a decimal string")

	text = str(value).strip()
	match = _DECIMAL.match(text)
	if not match:
		raise ValueError(f"Invalid amount: {value!r}")

	whole, fraction = match.group(1), match.group(2) or ""
	return int(whole + fraction), len(fraction)


def xno_to_raw(xno) -> int:
	digits, scale = parse_decimal(xno)
	if scale > 30:
		raise ValueError("XNO amounts have at most 30 decimal places")
	return digits * 10 ** (30 - scale)


def raw_to_xno(raw) -> str:
	raw = int(raw)
	if raw < 0:
		raise ValueError("Raw amount cannot be negative")
	whole, fraction = divmod(raw, RAW_PER_XNO)
	if not fraction:
		return str(whole)
	return f"{whole}.{fraction:030d}".rstrip("0")


def ceil_div(numerator: int, denominator: int) -> int:
	return -(-numerator // denominator)


def fiat_to_raw(amount, xno_price) -> int:
	"""Convert ``amount`` (in the price currency) to raw, rounded up to 0.000001 XNO.

	``xno_price`` is the price of 1 XNO in the same currency.
	"""
	amount_digits, amount_scale = parse_decimal(amount)
	price_digits, price_scale = parse_decimal(xno_price)
	if price_digits == 0:
		raise ValueError("XNO price must be greater than zero")
	if amount_digits == 0:
		raise ValueError("Amount must be greater than zero")

	# raw = amount / price * 10^30
	numerator = amount_digits * 10**price_scale * RAW_PER_XNO
	denominator = price_digits * 10**amount_scale
	units = ceil_div(numerator, denominator * TAG_MODULUS)
	return units * TAG_MODULUS


def apply_tag(raw: int, tag: int) -> int:
	"""Write ``tag`` into the lowest digits of a rounded raw amount."""
	if raw % TAG_MODULUS:
		raise ValueError("Raw amount must be rounded before a tag is applied")
	if not 0 < tag < TAG_MODULUS:
		raise ValueError("Tag is out of range")
	return raw + tag


def get_tag(raw) -> int:
	return int(raw) % TAG_MODULUS


def tag_for(reference: str) -> int:
	"""Derive a stable non-zero tag from a payment reference (an Integration Request name)."""
	import hashlib

	digest = hashlib.sha256(reference.encode()).digest()
	return int.from_bytes(digest, "big") % (TAG_MODULUS - 1) + 1


def payment_uri(account: str, raw: int) -> str:
	return f"nano:{account}?amount={int(raw)}"


def decimal_string(value) -> str:
	"""Return a currency amount as a plain decimal string.

	Frappe currency values are stored with 9 decimal places, so a ``float``
	coming from a document is formatted to 9 places (formatting only, no arithmetic).
	"""
	if isinstance(value, float):
		return f"{value:.9f}"
	return str(value).strip()

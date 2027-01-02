# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

"""Validation of Nano account addresses (``nano_...`` / legacy ``xrb_...``)."""

import hashlib

ALPHABET = "13456789abcdefghijkmnopqrstuwxyz"
PREFIXES = ("nano_", "xrb_")

# 52 characters encode the 256 bit public key (with 4 leading padding bits),
# 8 characters encode the 40 bit checksum.
KEY_CHARS = 52
CHECKSUM_CHARS = 8


def _decode(chars: str) -> int:
	value = 0
	for char in chars:
		value = (value << 5) | ALPHABET.index(char)
	return value


def _encode(value: int, length: int) -> str:
	chars = []
	for _ in range(length):
		chars.append(ALPHABET[value & 0x1F])
		value >>= 5
	return "".join(reversed(chars))


def checksum(public_key: bytes) -> bytes:
	"""Return the 5 byte account checksum: BLAKE2b-40 of the key, byte order reversed."""
	return hashlib.blake2b(public_key, digest_size=5).digest()[::-1]


def public_key_to_account(public_key: bytes, prefix: str = "nano_") -> str:
	if len(public_key) != 32:
		raise ValueError("A Nano public key is 32 bytes")
	key = _encode(int.from_bytes(public_key, "big"), KEY_CHARS)
	check = _encode(int.from_bytes(checksum(public_key), "big"), CHECKSUM_CHARS)
	return prefix + key + check


def account_to_public_key(account: str) -> bytes:
	"""Decode an account and return its public key. Raises ``ValueError`` if it is not valid."""
	if not isinstance(account, str):
		raise ValueError("Account must be a string")

	for prefix in PREFIXES:
		if account.startswith(prefix):
			body = account[len(prefix) :]
			break
	else:
		raise ValueError("Account must start with nano_ or xrb_")

	if len(body) != KEY_CHARS + CHECKSUM_CHARS:
		raise ValueError("Account has the wrong length")
	if any(char not in ALPHABET for char in body):
		raise ValueError("Account contains characters outside the Nano alphabet")
	if body[0] not in "13":
		# the first character only carries 1 bit of the key after 4 padding bits
		raise ValueError("Account has an invalid first character")

	public_key = _decode(body[:KEY_CHARS]).to_bytes(32, "big")
	expected = _decode(body[KEY_CHARS:]).to_bytes(5, "big")
	if checksum(public_key) != expected:
		raise ValueError("Account checksum does not match")

	return public_key


def is_valid_account(account) -> bool:
	try:
		account_to_public_key(account)
	except ValueError:
		return False
	return True

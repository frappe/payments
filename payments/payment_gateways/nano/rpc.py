# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

"""Read-only client for the Nano node RPC.

Only ``receivable`` and ``account_history`` are used. Nothing is ever signed
or sent, so no keys or seeds are needed.
"""

import re

import requests

HASH = re.compile(r"^[0-9A-F]{64}$")
RAW = re.compile(r"^\d{1,40}$")


class NanoRPCError(Exception):
	pass


class NanoRPC:
	def __init__(self, url: str, timeout: int = 10, session=None):
		if not url:
			raise NanoRPCError("Node RPC URL is not set")
		self.url = url
		self.timeout = timeout
		self.session = session or requests

	def call(self, action: str, **params) -> dict:
		payload = {"action": action, **params}
		try:
			response = self.session.post(self.url, json=payload, timeout=self.timeout)
			response.raise_for_status()
			data = response.json()
		except (requests.RequestException, ValueError) as e:
			raise NanoRPCError(f"Node request failed: {e}") from e

		if not isinstance(data, dict):
			raise NanoRPCError("Unexpected response from node")
		if data.get("error"):
			raise NanoRPCError(str(data["error"]))
		return data

	def receivable(self, account: str, threshold: int = 0, count: int = 100) -> dict[str, int]:
		"""Return confirmed blocks sent to ``account`` and not received yet, as ``{hash: raw}``."""
		data = self.call(
			"receivable",
			account=account,
			count=str(count),
			threshold=str(threshold),
			source="true",
			include_only_confirmed="true",
		)
		blocks = data.get("blocks") or {}
		if not isinstance(blocks, dict):
			raise NanoRPCError("Unexpected receivable response from node")

		result = {}
		for block_hash, info in blocks.items():
			amount = info.get("amount") if isinstance(info, dict) else info
			if HASH.match(str(block_hash)) and RAW.match(str(amount)):
				result[block_hash] = int(amount)
		return result

	def received(self, account: str, count: int = 100) -> dict[str, int]:
		"""Return confirmed receive blocks of ``account`` from its recent history, as ``{hash: raw}``.

		The hash is the hash of the send block, so the same payment has the same
		hash before and after it is received.
		"""
		try:
			data = self.call("account_history", account=account, count=str(count), raw="true")
		except NanoRPCError as e:
			if str(e) == "Account not found":
				# an account that has never received anything has no history yet
				return {}
			raise

		history = data.get("history") or []
		if not isinstance(history, list):
			raise NanoRPCError("Unexpected account_history response from node")

		result = {}
		for entry in history:
			if not isinstance(entry, dict):
				continue
			if entry.get("subtype", entry.get("type")) != "receive":
				continue
			if str(entry.get("confirmed", "true")) == "false":
				continue
			# with raw=true the source (send) block is in "link"
			source = str(entry.get("link") or "")
			amount = str(entry.get("amount", ""))
			if HASH.match(source) and RAW.match(amount):
				result[source] = int(amount)
		return result


def find_payments(rpc: NanoRPC, account: str, expected_raw: int) -> list[str]:
	"""Return the hashes of confirmed sends of exactly ``expected_raw`` raw to ``account``.

	Blocks that are still receivable are listed first, then blocks the account
	has already received. Each hash is listed once.
	"""
	expected_raw = int(expected_raw)
	hashes = []
	for blocks in (
		lambda: rpc.receivable(account, threshold=expected_raw),
		lambda: rpc.received(account),
	):
		for block_hash, amount in sorted(blocks().items()):
			if amount == expected_raw and block_hash not in hashes:
				hashes.append(block_hash)
	return hashes

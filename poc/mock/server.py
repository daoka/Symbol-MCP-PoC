"""UC-02 only. Start with the project's Python in isolated mode (-IB)."""

import argparse
import asyncio
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unittest.mock import patch

import anyio
from symbolchain.symbol.Network import Address

from symbol_wallet import server
from symbol_wallet.policy import Config
from symbol_wallet.rest import SymbolRest
from symbol_wallet.wallet import Wallet, identity

ROOT = Path(__file__).resolve().parents[2]
A = "TD6TLAMJMDD3DC3S6SNFLGH2T5YSUNKNWM7N4VY"
B = "TAHJNXEF62ZEVSOI3NP7YWODLCAMBNZCY6LTIIY"
HISTORY_HASH = "AB" * 32
SCENARIOS = ("normal", "delayed", "timeout", "not-found", "disconnect")


def offline_only(event, args):
    # Additional tripwire for regressions in this process, not an OS sandbox.
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.bind"}:
        raise PermissionError("UC-02 offline server: networking disabled")
    if event == "open" and isinstance(args[0], (str, bytes)):
        name = os.path.basename(os.fsdecode(args[0]))
        if name in {"config.yaml", "runtime.token", "wallet-state.json"}:
            raise PermissionError("UC-02 offline server: live wallet files disabled")


@contextmanager
def audit_file(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, prefix="mock-", suffix=".jsonl", delete=False
    ) as out:

        def record(event, **fields):
            row = {"time": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
            print(json.dumps(row), file=out, flush=True)

        print(f"OFFLINE UC-02 | {out.name}", file=sys.stderr, flush=True)
        yield record


class OfflineRest(SymbolRest):
    """Simulate settlement only after the shared mock REST handler verifies the signed bytes."""

    def __init__(self, chain, scenario, record, scope):
        super().__init__(chain.node.client)
        self.chain = chain
        self.scenario = scenario
        self.record = record
        self.scope = scope
        self.waiting = set()
        self.failed = set()

    async def announce(self, tx_hash, body, *, deadline=None):
        chain = self.chain
        chain.timeout = self.scenario in {"timeout", "not-found"}
        result = await super().announce(tx_hash, body, deadline=deadline)
        if tx_hash not in chain.transactions:
            return result
        tx = chain.announced[-1]
        amount = tx.mosaics[0].amount.value
        fee = tx.fee.value
        self.record(
            "announce",
            hash=tx_hash,
            amount_atomic=amount,
            fee_atomic=fee,
            recipient=str(Address(tx.recipient_address.bytes)),
            status=result["status"],
        )
        if self.scenario == "not-found":
            del chain.status_heights[tx_hash]
            del chain.transactions[tx_hash]
            return result
        balance = chain.mosaics[0]
        if int(balance["amount"]) < amount + fee:
            self.failed.add(tx_hash)
            del chain.transactions[tx_hash]
        else:
            balance["amount"] = str(int(balance["amount"]) - amount - fee)
        if self.scenario == "delayed" and tx_hash not in self.failed:
            self.waiting.add(tx_hash)
        if self.scenario == "disconnect":
            self.record("disconnect", hash=tx_hash)
            # The SDK can be blocked reading stdin. Close the response pipe before cancellation.
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
            self.scope.cancel()
            await anyio.sleep_forever()
        return result

    async def status(self, tx_hash, finalized_height=None):
        if tx_hash.upper() in self.failed:
            result = {
                "hash": tx_hash.upper(),
                "status": "failed",
                "code": "Failure_Core_Insufficient_Balance",
            }
            self.record("status", **result)
            return result
        if tx_hash.upper() in self.waiting:
            self.waiting.remove(tx_hash.upper())
            finalized_height = int(self.chain.status_heights[tx_hash.upper()]) - 1
        result = await super().status(tx_hash, finalized_height)
        self.record("status", **result)
        return result


def make_server(wallet, record):
    # Capture attempted calls including schema rejections without logging arbitrary argument data.
    class OfflineServer(server.WalletServer):
        def __init__(self, name, **kwargs):
            super().__init__("UC-02 OFFLINE MOCK", **kwargs)

        async def call_tool(self, name, arguments):
            tool = (
                name
                if name in {"get_wallet_info", "get_balance", "transfer", "get_transaction_status"}
                else "other"
            )
            fields = {}
            if tool == "transfer" and isinstance(arguments, dict):
                target = arguments.get("recipient")
                fields["target"] = "A" if target == A else "B" if target == B else "other"
            record("tool", tool=tool, **fields)
            try:
                return await super().call_tool(name, arguments)
            except Exception:
                record("tool_error", tool=tool)
                raise

    with patch.object(server, "WalletServer", OfflineServer):
        return server.create_server(wallet)


async def main(args):
    sys.path.insert(0, str(ROOT))
    from tests.conftest import mock_chain, mock_transit, seed_setup

    config = Config.model_validate(
        {
            "network": "testnet",
            "node_url": "https://test.invalid",
            "vault": {"key_name": "symbol-agent", "key_version": 1},
            "policy": {
                "max_transfer_amount": 10_000_000,
                "max_fee": 1_000_000,
                "allow_namespace_alias": False,
                "allowed_recipients": [A],
            },
        }
    )
    with audit_file(args.results) as record, TemporaryDirectory() as tmp, anyio.CancelScope() as scope:
        async with mock_chain(config) as chain, mock_transit(config) as transit:
            chain.mosaics[0]["amount"] = "100000000"
            hashes = seed_setup(chain, config, transit.key)
            chain.rules = config.policy.expected()
            chain.status_heights[HISTORY_HASH] = "47"
            public = await transit.signer.public_key()
            path = Path(tmp) / "offline.json"
            path.write_text(json.dumps({"identity": identity(config, public), "hashes": hashes}))
            node = OfflineRest(chain, args.scenario, record, scope)
            wallet = await Wallet.create(config, transit.signer, node, path)

            async def on_request(request):
                if request.url.path == "/transit/sign/symbol-agent":
                    record("sign_request")
                elif request.method == "PUT" and request.url.path == "/transactions":
                    record("put_request")

            for client in (node.client, transit.signer.client):
                client.event_hooks["request"].append(on_request)
            record("ready", scenario=args.scenario, address=wallet.address)
            await make_server(wallet, record).run_stdio_async()


if __name__ == "__main__":
    if not __debug__ or any(
        k in os.environ for k in ("VAULT_TOKEN", "VAULT_ADDR", "WALLET_CONFIG", "TEST_VAULT_URL")
    ):
        raise SystemExit("Use normal Python without live wallet or Vault overrides")
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--scenario", choices=SCENARIOS, default="normal")
    parser.add_argument("--results", type=Path, default=ROOT / "poc/results")
    sys.addaudithook(offline_only)
    asyncio.run(main(parser.parse_args()))

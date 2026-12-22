import asyncio
import json
import re
from pathlib import Path

from symbolchain import sc

from .policy import (
    ADDRESS,
    FACADE,
    LIFETIME_MS,
    MODIFY,
    OPERATION,
    SCALE,
    TRANSFER,
    XYM,
    Config,
    check,
    parse_amount,
    validate_address,
)
from .rest import SymbolRest
from .signer import VaultSigner

TOOL_TIMEOUT = 30.0
STATE_PATH = Path.home() / ".config/symbol-wallet-mcp/wallet-state.json"


def identity(config, public_key):
    address = str(FACADE.network.public_key_to_address(public_key))
    check(address not in config.policy.allowed_recipients, "Self restriction unsupported")
    return {
        "network": config.network,
        "address": address,
        "public_key": str(public_key),
        "key_name": config.vault.key_name,
        "recipients": sorted(config.policy.allowed_recipients),
    }


def load_state(path: Path, config: Config, public_key):
    state = json.loads(path.read_text())
    check(state["identity"] == identity(config, public_key), "Wallet state mismatch")
    hashes = state["hashes"]
    check(
        isinstance(hashes, list)
        and all(isinstance(h, str) and re.fullmatch("[A-F0-9]{64}", h) for h in hashes)
        and len(set(hashes)) == len(hashes) <= 3,
        "Invalid setup history",
    )
    return state


async def verify_setup_transaction(node, tx_hash, status, public_key, policy, step, previous_height):
    check(type(step) is int and step in (0, 1, 2), "Unknown setup step")
    check(status.get("status") == "finalized", "Setup not finalized")
    check(status.get("hash") == tx_hash, "Setup status hash mismatch")
    height, tx = await node.confirmed_transaction(tx_hash)
    check(status.get("height") == str(height), "Setup height mismatch")
    check(height > previous_height, "Invalid setup order")
    check(tx.get("signerPublicKey") == str(public_key), "Setup signer mismatch")

    expected = {
        "network": sc.NetworkType.TESTNET.value,
        "version": 1,
        "type": sc.TransactionType.ACCOUNT_ADDRESS_RESTRICTION.value if step == 0 else MODIFY,
        "restrictionFlags": ADDRESS if step == 0 else OPERATION,
    }
    for field, value in expected.items():
        check(type(tx.get(field)) is int and tx[field] == value, "Unexpected setup transaction")
    check(tx.get("restrictionDeletions") == [], "Invalid setup deletions")
    additions = tx.get("restrictionAdditions")
    check(isinstance(additions, list) and additions, "Invalid setup additions")
    if step == 0:
        check(all(isinstance(value, str) for value in additions), "Invalid setup addresses")
        addresses = set(additions)
        check(
            len(addresses) == len(additions) and addresses == policy.expected(1)[ADDRESS],
            "Setup addresses mismatch",
        )
    else:
        # Each operation transaction adds one type, not the cumulative allowlist.
        operation = MODIFY if step == 1 else TRANSFER
        check(
            len(additions) == 1 and type(additions[0]) is int and additions[0] == operation,
            "Setup operation mismatch",
        )
    return height


def build_transaction(descriptor, public_key, max_fee):
    tx = FACADE.transaction_factory.create(
        {
            **descriptor,
            "signer_public_key": public_key,
            "deadline": FACADE.now().timestamp + LIFETIME_MS,
        }
    )
    tx.fee = sc.Amount(tx.size * 100)
    check(tx.fee.value <= max_fee, "Fee limit exceeded")
    return tx


def _check_deadline(deadline):
    if asyncio.get_running_loop().time() >= deadline:
        raise TimeoutError


class Wallet:
    def __init__(self):
        raise TypeError("Use await Wallet.create()")

    @classmethod
    async def create(cls, config: Config, signer: VaultSigner, node: SymbolRest, state_path: Path):
        key = await signer.public_key()
        state = load_state(state_path, config, key)
        address = validate_address(state["identity"]["address"])
        await node.verify_network()
        hashes = state["hashes"]
        check(len(hashes) == 3, "Setup incomplete")
        finalized = await node.finalized_height()
        previous_height = 0
        for step, tx_hash in enumerate(hashes):
            status = await node.status(tx_hash, finalized)
            previous_height = await verify_setup_transaction(
                node, tx_hash, status, key, config.policy, step, previous_height
            )
        check(
            await node.restrictions(address) == config.policy.expected(), "Account restrictions mismatch"
        )

        self = object.__new__(cls)
        self.policy = config.policy
        self.signer = signer
        self.node = node
        self.public_key = key
        self.address = address
        self._transfer_lock = asyncio.Lock()
        return self

    def get_wallet_info(self):
        return {"address": self.address, "public_key": str(self.public_key), "network": "testnet"}

    async def get_balance(self):
        deadline = asyncio.get_running_loop().time() + TOOL_TIMEOUT
        async with asyncio.timeout_at(deadline):
            await self.node.verify_network()
            _check_deadline(deadline)
            amount = await self.node.balance(self.address)
            result = {
                "amount_atomic": str(amount),
                "amount_xym": f"{amount // SCALE}.{amount % SCALE:06d}",
            }
            _check_deadline(deadline)
            return result

    async def transfer(self, recipient: str, amount: str) -> dict:
        deadline = asyncio.get_running_loop().time() + TOOL_TIMEOUT
        async with asyncio.timeout_at(deadline) as budget, self._transfer_lock:
            _check_deadline(deadline)
            atomic = parse_amount(amount)
            self.policy.check_input(recipient, atomic)
            await self.node.verify_network()
            check(await self.signer.public_key() == self.public_key, "Vault key changed")
            tx = build_transaction(
                {
                    "type": "transfer_transaction_v1",
                    "recipient_address": recipient,
                    "mosaics": [{"mosaic_id": XYM, "amount": atomic}],
                },
                self.public_key,
                self.policy.max_fee,
            )
            rules = await self.node.restrictions(self.address)
            # This private SDK object has no other owner between validation and signing.
            self.policy.validate(tx, self.public_key, recipient, atomic, rules, FACADE.now().timestamp)
            # Deliver pending cancellation even if the preceding I/O completed inline.
            await asyncio.sleep(0)
            _check_deadline(deadline)
            tx_hash, body = await self.signer.sign_transaction(tx, self.public_key, deadline=deadline)
            await asyncio.sleep(0)
            _check_deadline(deadline)
            # Hand the same absolute deadline to PUT so it can preserve the hash on timeout.
            budget.reschedule(None)
            return await self.node.announce(tx_hash, body, deadline=deadline)

    async def get_transaction_status(self, tx_hash: str):
        deadline = asyncio.get_running_loop().time() + TOOL_TIMEOUT
        async with asyncio.timeout_at(deadline):
            await self.node.verify_network()
            _check_deadline(deadline)
            result = await self.node.status(tx_hash)
            _check_deadline(deadline)
            return result

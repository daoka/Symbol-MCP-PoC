"""Explicit, one-shot Testnet checks. Never run as part of pytest discovery."""

import argparse
import asyncio
import time

from symbol_wallet.policy import XYM, Config, Rejected, check, validate_address
from symbol_wallet.rest import SymbolRest, node_client
from symbol_wallet.signer import VaultSigner, runtime_vault
from symbol_wallet.wallet import STATE_PATH, Wallet, build_transaction

PROHIBITED = "Failure_RestrictionAccount_Address_Interaction_Prohibited"


async def check_restriction_conditions(wallet, recipient, stage):
    node = wallet.node
    check(
        await node.restrictions(wallet.address) == wallet.policy.expected(),
        "Sender restrictions mismatch",
    )
    print(f"{stage} sender restrictions matched", flush=True)
    check(await node.restrictions(recipient) == {}, "Recipient must have no account restrictions")
    print(f"{stage} recipient restrictions absent", flush=True)


async def check_transfer(wallet, recipient, negative):
    node = wallet.node
    if negative:
        validate_address(recipient)
        check(
            recipient != wallet.address and recipient not in wallet.policy.allowed_recipients,
            "Use a different, non-allowlisted Testnet account",
        )
        try:
            wallet.policy.check_input(recipient, 1)
        except Rejected as exc:
            check(str(exc) == "Recipient denied", "Unexpected policy rejection")
        else:
            raise Rejected("Policy did not reject the recipient. Stopping.")
        # Only this operator-run negative test bypasses recipient policy. No general payload input.
        await node.verify_network()
        await check_restriction_conditions(wallet, recipient, "Pre-check")
        tx = build_transaction(
            {
                "type": "transfer_transaction_v1",
                "recipient_address": recipient,
                "mosaics": [{"mosaic_id": XYM, "amount": 1}],
            },
            wallet.public_key,
            wallet.policy.max_fee,
        )
        check(await node.balance(wallet.address) >= tx.fee.value + 1, "Insufficient Testnet funds")
        tx_hash, body = await wallet.signer.sign_transaction(tx, wallet.public_key)
        result = await node.announce(tx_hash, body)
    else:
        result = await wallet.transfer(recipient, "0.000001")

    print(result, flush=True)
    end = time.monotonic() + 1800
    while time.monotonic() < end:
        try:
            status = await wallet.get_transaction_status(result["hash"])
        except Exception:
            if not negative:
                raise
            raise Rejected(
                "INCONCLUSIVE: Status unavailable. Check the printed hash. Do not resubmit."
            ) from None
        # Always warn about a finalized transfer, even if the last lookup ran over the deadline.
        if negative and time.monotonic() >= end and status["status"] != "finalized":
            break
        if status["status"] in ("failed", "finalized"):
            print(status, flush=True)
            if not negative:
                check(status["status"] == "finalized", "Expected finality")
                return
            check(status["status"] == "failed", "FAIL: Unexpected finalization. Funds may have moved.")
            check(status.get("code") == PROHIBITED, "FAIL: Unexpected failure code.")
            try:
                await check_restriction_conditions(wallet, recipient, "Post-check")
            except Exception:
                raise Rejected(
                    "INCONCLUSIVE: Post-check failed. Check the printed hash. Do not resubmit."
                ) from None
            print("PASS: Expected address restriction rejection observed.", flush=True)
            return
        await asyncio.sleep(15)
    raise Rejected("INCONCLUSIVE: Status unresolved. Check the printed hash. Do not submit again.")


async def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("mode", choices=["allowed", "blocked"])
    parser.add_argument("recipient")
    parser.add_argument("--send-testnet", action="store_true", required=True)
    args = parser.parse_args()
    recipient = validate_address(args.recipient)
    config = Config.load()
    async with runtime_vault() as vault, node_client(config.node_url) as client:
        wallet = await Wallet.create(
            config, VaultSigner(vault, config.vault), SymbolRest(client), STATE_PATH
        )
        await check_transfer(wallet, recipient, args.mode == "blocked")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Rejected as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit("Test stopped. Inspect status before any further action.") from None

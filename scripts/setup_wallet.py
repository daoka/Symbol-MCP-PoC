"""Local operator only. No admin credentials or operations are passed to MCP."""

import argparse
import asyncio
import fcntl
import getpass
import json
import os
import stat
import sys
import tempfile
from contextlib import ExitStack, contextmanager

import httpx

from symbol_wallet.http_io import stream
from symbol_wallet.policy import Config, Rejected, check
from symbol_wallet.rest import SymbolRest, node_client
from symbol_wallet.signer import KEY_SETTINGS, TOKEN_PATH, VaultSigner, vault_client, vault_json
from symbol_wallet.wallet import (
    STATE_PATH,
    Wallet,
    build_transaction,
    identity,
    load_state,
    verify_setup_transaction,
)


def save_state(path, state):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as output:
        json.dump(state, output, indent=2)
        output.flush()
        os.fsync(output.fileno())
    os.replace(output.name, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


async def initialize(path, config, signer):
    if path.exists():
        return load_state(path, config, await signer.public_key())
    client = signer.client
    mounts = (await vault_json(client, "GET", "sys/mounts"))["data"]
    if "transit/" not in mounts:
        async with stream(client, "POST", "sys/mounts/transit", json={"type": "transit"}) as response:
            response.raise_for_status()
    else:
        check(mounts["transit/"]["type"] == "transit", "Unexpected mount")
    key_path = f"transit/keys/{config.vault.key_name}"
    async with stream(client, "GET", key_path) as response:
        check(response.status_code == 404, "Existing key without state. Restore state first.")
    async with stream(client, "POST", key_path, json=KEY_SETTINGS) as response:
        response.raise_for_status()
    state = {"identity": identity(config, await signer.public_key()), "hashes": []}
    save_state(path, state)
    return state


def _runtime_policy_name(name: str) -> str:
    # Vault lowercases ACL policy names. Preserve case-sensitive Transit names in a separate namespace.
    if name == name.lower():
        return f"symbol-wallet-runtime-{name}"
    return f"symbol-wallet-hex-{name.encode('ascii').hex()}"


async def issue_token(client, name):
    policy = f"""
path "transit/keys/{name}" {{
  capabilities = ["read"]
}}
path "transit/sign/{name}" {{
  capabilities = ["update"]
  required_parameters = ["key_version", "input"]
  allowed_parameters = {{
    "key_version" = ["1"]
    "input" = []
  }}
}}
"""
    policy_name = _runtime_policy_name(name)
    async with stream(
        client, "PUT", f"sys/policies/acl/{policy_name}", json={"policy": policy}
    ) as response:
        response.raise_for_status()
    result = (
        await vault_json(
            client,
            "POST",
            "auth/token/create",
            json={
                "policies": [policy_name],
                "no_default_policy": True,
                "ttl": "1h",
                "renewable": False,
            },
        )
    )["auth"]
    check(result["policies"] == [policy_name], "Unexpected token privileges")
    return result["client_token"]


def write_token(token):
    TOKEN_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=TOKEN_PATH.parent, mode="w", delete=False) as output:
        output.write(token)
    os.replace(output.name, TOKEN_PATH)


async def wait_finalized(node, tx_hash):
    timeout = asyncio.timeout(1800)
    try:
        async with timeout:
            while True:
                status = await node.status(tx_hash)
                if status["status"] == "finalized":
                    return status
                if status["status"] == "failed":
                    print("Failed:", status["code"])
                    raise Rejected("Setup transaction failed. Inspect saved hash. No automatic retry.")
                await asyncio.sleep(15)
    except TimeoutError:
        if not timeout.expired():
            raise
        raise Rejected("Finality timeout. Run restrict again to check saved hash.") from None


async def restrict(path, config, signer, node):
    key = await signer.public_key()
    state = load_state(path, config, key)
    hashes = state["hashes"]
    address = state["identity"]["address"]
    descriptors = [
        {
            "type": "account_address_restriction_transaction_v1",
            "restriction_flags": "address outgoing",
            "restriction_additions": list(config.policy.allowed_recipients),
        },
        # Catapult requires the operation restriction itself first in an empty allowlist.
        *[
            {
                "type": "account_operation_restriction_transaction_v1",
                "restriction_flags": "outgoing transaction_type",
                "restriction_additions": [operation],
            }
            for operation in ("account_operation_restriction", "transfer")
        ],
    ]
    limit = await node.verify_network()
    check(max(len(config.policy.allowed_recipients), 2) <= limit, "Network restriction limit exceeded")
    previous_height = 0
    for index, tx_hash in enumerate(hashes):
        status = await wait_finalized(node, tx_hash)
        previous_height = await verify_setup_transaction(
            node, tx_hash, status, key, config.policy, index, previous_height
        )
    for index in range(len(hashes), len(descriptors)):
        await node.verify_network()
        check(
            await node.restrictions(address) == config.policy.expected(index),
            "Unexpected restrictions. Stopped.",
        )
        check(await signer.public_key() == key, "Key changed")
        tx = build_transaction(descriptors[index], key, config.policy.max_fee)
        check(await node.balance(address) >= tx.fee.value, "Fund Testnet wallet first")
        tx_hash, body = await signer.sign_transaction(tx, key)
        hashes.append(tx_hash)
        save_state(path, state)
        print("Setup", index + 1, tx_hash, flush=True)
        print((await node.announce(tx_hash, body))["status"], flush=True)
        status = await wait_finalized(node, tx_hash)
        previous_height = await verify_setup_transaction(
            node, tx_hash, status, key, config.policy, index, previous_height
        )
    check(await node.restrictions(address) == config.policy.expected(), "Unexpected final restrictions")


@contextmanager
def _wallet_lock(path):
    with ExitStack() as stack:
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, directory)
            info = os.fstat(directory)
            check(
                stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o700,
                "Unsafe wallet state directory",
            )

            flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            lock = os.open(path.name + ".lock", flags, 0o600, dir_fd=directory)
            stack.callback(os.close, lock)
            info = os.fstat(lock)
            check(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600,
                "Unsafe wallet lock file",
            )
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Rejected("Cannot open wallet state directory or acquire wallet lock") from None
        yield


def main():
    asyncio.run(async_main())


async def async_main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("action", choices=["init", "restrict", "token"])
    parser.add_argument("--send-testnet", action="store_true")
    args = parser.parse_args()
    check(args.action != "restrict" or args.send_testnet, "restrict requires --send-testnet")
    check(sys.stdin.isatty(), "Use an interactive terminal")
    config = Config.load()
    path = STATE_PATH
    with _wallet_lock(path):
        token = getpass.getpass("Vault admin token: ")
        async with vault_client(token) as vault, node_client(config.node_url) as client:
            signer = VaultSigner(vault, config.vault)
            node = SymbolRest(client)
            if args.action == "init":
                print(json.dumps((await initialize(path, config, signer))["identity"], indent=2))
            elif args.action == "restrict":
                await restrict(path, config, signer, node)
                print("All restrictions finalized and verified.")
            else:
                await Wallet.create(config, signer, node, path)
                write_token(await issue_token(vault, config.vault.key_name))
                print("Runtime token installed for this OS user (up to 1 hour). Restart MCP.")


if __name__ == "__main__":
    try:
        main()
    except Rejected as exc:
        raise SystemExit(str(exc)) from None
    except httpx.HTTPStatusError as exc:
        raise SystemExit(f"HTTP {exc.response.status_code} on {exc.request.url.path}") from None
    except Exception:
        raise SystemExit("Setup stopped. Check lock, configuration, state, Vault and REST.") from None

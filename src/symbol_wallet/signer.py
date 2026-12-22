import base64
import json
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from symbolchain.CryptoTypes import PublicKey, Signature

from .http_io import HTTP_TIMEOUT, cookie_jar, read_json, stream
from .policy import FACADE, VaultConfig, check

TOKEN_PATH = Path.home() / ".config/symbol-wallet-mcp/runtime.token"
VAULT_URL = "http://127.0.0.1:8200/v1/"
KEY_SETTINGS = {
    "type": "ed25519",
    "derived": False,
    "exportable": False,
    "allow_plaintext_backup": False,
    "auto_rotate_period": 0,
}


def vault_client(token):
    return httpx.AsyncClient(
        base_url=VAULT_URL,
        headers={"X-Vault-Token": token},
        timeout=HTTP_TIMEOUT,
        trust_env=False,
        cookies=cookie_jar(),
    )


@asynccontextmanager
async def runtime_vault():
    check(
        not TOKEN_PATH.is_symlink() and TOKEN_PATH.is_file() and TOKEN_PATH.stat().st_mode & 0o077 == 0,
        "Unsafe token file",
    )
    token = TOKEN_PATH.read_text().strip()
    check(token, "Missing runtime token")
    async with vault_client(token) as vault:
        # A root or default-policy token would be able to look itself up.
        async with stream(vault, "GET", "auth/token/lookup-self") as response:
            check(response.status_code == 403, "Unexpected Vault privileges")
        yield vault


async def vault_json(client, method, path, **kwargs):
    async with stream(client, method, path, **kwargs) as response:
        response.raise_for_status()
        return await read_json(response)


class VaultSigner:
    def __init__(self, client: httpx.AsyncClient, config: VaultConfig):
        self.client = client
        self.config = config

    async def public_key(self):
        data = (await vault_json(self.client, "GET", f"transit/keys/{self.config.key_name}"))["data"]
        expected = {**KEY_SETTINGS, "deletion_allowed": False, "latest_version": self.config.key_version}
        for key, value in expected.items():
            check(type(data[key]) is type(value) and data[key] == value, "Unsafe Vault key")
        check(set(data["keys"]) == {"1"}, "Unexpected key versions")
        raw = base64.b64decode(data["keys"]["1"]["public_key"], validate=True)
        check(any(raw), "Invalid public key")
        return PublicKey(raw)

    async def sign_transaction(self, tx, public_key, *, deadline=None):
        check(
            tx.signer_public_key.bytes == public_key.bytes and not any(tx.signature.bytes),
            "Invalid signer",
        )
        payload = FACADE.extract_signing_payload(tx)
        result = await vault_json(
            self.client,
            "POST",
            f"transit/sign/{self.config.key_name}",
            deadline=deadline,
            json={
                "input": base64.b64encode(payload).decode("ascii"),
                # Match the ACL string literal exactly (tested with Vault 2.2.2).
                "key_version": str(self.config.key_version),
            },
        )
        prefix, version, encoded = result["data"]["signature"].split(":")
        check((prefix, version) == ("vault", "v1"), "Unexpected Vault signature")
        signature = Signature(base64.b64decode(encoded, validate=True))
        check(FACADE.verify_transaction(tx, signature), "Signature verification failed")
        body = json.loads(FACADE.transaction_factory.attach_signature(tx, signature))
        return str(FACADE.hash_transaction(tx)), body

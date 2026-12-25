import asyncio
import json
import os
import re
import stat
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
import yaml
from symbolchain import sc
from symbolchain.CryptoTypes import PublicKey, Signature
from symbolchain.symbol.Network import Address

from symbol_wallet import policy
from symbol_wallet.policy import FACADE, XYM, Config
from symbol_wallet.rest import SymbolRest

RECIPIENT = str(FACADE.network.public_key_to_address(PublicKey(bytes(range(32)))))


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.reads = 0
        self.closed = False
        self.entered = asyncio.Event()

    async def __aiter__(self):
        for chunk in self.chunks:
            self.entered.set()
            self.reads += 1
            if isinstance(chunk, asyncio.Event):
                await chunk.wait()
            else:
                yield chunk

    async def aclose(self):
        self.closed = True


def json_response(status, data):
    return httpx.Response(status, stream=httpx.ByteStream(json.dumps(data).encode()))


@pytest.fixture
def config():
    return Config.model_validate(
        {
            "network": "testnet",
            "node_url": "https://test.invalid",
            "vault": {"key_name": "symbol-agent", "key_version": 1},
            "policy": {
                "max_transfer_amount": 10_000_000,
                "max_fee": 1_000_000,
                "allow_namespace_alias": False,
                "allowed_recipients": [RECIPIENT],
            },
        }
    )


@contextmanager
def config_owners(path, *, directory_uid=0, file_uid=0):
    """Only substitute the owner of these two test inodes."""
    owners = {}
    for entry, uid in [(path.parent, directory_uid), (path, file_uid)]:
        info = entry.stat()
        owners[info.st_dev, info.st_ino] = uid
    fstat = os.fstat

    def with_owner(fd):
        info = fstat(fd)
        key = info.st_dev, info.st_ino
        if key not in owners:
            return info
        fields = list(info)
        fields[stat.ST_UID] = owners[key]
        return os.stat_result(fields)

    with patch.object(os, "fstat", with_owner):
        yield


@pytest.fixture
def config_path(tmp_path, config, monkeypatch):
    path = tmp_path / "etc/symbol-wallet-mcp/config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")))
    path.parent.chmod(0o755)
    path.chmod(0o644)
    monkeypatch.setattr(policy, "CONFIG_PATH", path)
    monkeypatch.delenv("WALLET_CONFIG", raising=False)
    monkeypatch.delenv("VAULT_TOKEN", raising=False)
    return path


@pytest.fixture
def installed_config(config_path):
    with config_owners(config_path):
        yield config_path


@pytest.fixture
async def chain(config):
    async with mock_chain(config) as state:
        yield state


def register_transaction(chain, tx, height):
    tx_hash = str(FACADE.hash_transaction(tx))
    body = {
        "signerPublicKey": str(tx.signer_public_key),
        "network": tx.network.value,
        "version": tx.version,
        "type": tx.type_.value,
    }
    if tx.type_ == sc.TransactionType.TRANSFER:
        body["recipientAddress"] = str(tx.recipient_address)
        body["mosaics"] = [
            {"id": f"{m.mosaic_id.value:016X}", "amount": str(m.amount.value)} for m in tx.mosaics
        ]
    else:
        chain.next_setup_height = max(chain.next_setup_height, height + 1)
        body["restrictionFlags"] = tx.restriction_flags.value
        for name, values in (
            ("restrictionAdditions", tx.restriction_additions),
            ("restrictionDeletions", tx.restriction_deletions),
        ):
            body[name] = [v.value if isinstance(v, sc.TransactionType) else str(v) for v in values]
    chain.transactions[tx_hash] = {"meta": {"hash": tx_hash, "height": str(height)}, "transaction": body}
    chain.status_heights[tx_hash] = str(height)
    return tx_hash


def _seed_transaction(chain, key, height, **descriptor):
    # Fixture signing is independent of the Vault signing API and announce counters.
    tx = FACADE.transaction_factory.create(
        {**descriptor, "signer_public_key": key.public_key, "deadline": 123456789}
    )
    FACADE.transaction_factory.attach_signature(tx, FACADE.sign_transaction(key, tx))
    return register_transaction(chain, tx, height)


def seed_setup(chain, config, key, count=3):
    steps = [
        (
            "account_address_restriction_transaction_v1",
            "address outgoing",
            list(config.policy.allowed_recipients),
        ),
        (
            "account_operation_restriction_transaction_v1",
            "outgoing transaction_type",
            ["account_operation_restriction"],
        ),
        ("account_operation_restriction_transaction_v1", "outgoing transaction_type", ["transfer"]),
    ]
    return [
        _seed_transaction(
            chain, key, height, type=kind, restriction_flags=flags, restriction_additions=values
        )
        for height, (kind, flags, values) in enumerate(steps[:count], start=48)
    ]


def seed_transfer(chain, config, key, height):
    return _seed_transaction(
        chain,
        key,
        height,
        type="transfer_transaction_v1",
        recipient_address=config.policy.allowed_recipients[0],
        mosaics=[{"mosaic_id": XYM, "amount": height}],
    )


def status_hash(request):
    assert request.method == "POST" and request.url.path == "/transactionStatus"
    assert request.headers["content-type"] == "application/json"
    payload = json.loads(request.content)
    (tx_hash,) = payload["hashes"]
    assert payload == {"hashes": [tx_hash]}
    assert re.fullmatch("[0-9A-F]{64}", tx_hash)
    return tx_hash


@asynccontextmanager
async def mock_chain(config, transactions=None):
    transactions = transactions or {}
    state = SimpleNamespace(
        transactions=transactions,
        next_setup_height=48,
        status_queries=[],
        status_codes={},
        status_heights={h: entry["meta"]["height"] for h, entry in transactions.items()},
        confirmed_timeout_at=None,
        requests=[],
        http_statuses={},
        mosaics=[{"id": "72C0212E67A08BCE", "amount": "10001234"}],
        restriction_version=1,
        rules={},
        restriction_queries=[],
        missing_restriction_api=False,
        announced=[],
        timeout=False,
        unavailable=False,
        finalized="50",
        group="confirmed",
        seed="49D6E1CE276A85B70EAFE52349AACCA389302E7A9754BCF1221E79494FC665A4",
    )

    def respond(request):
        path = request.url.path
        state.requests.append((request.method, path))
        last = path.split("/")[-1]
        if path == "/node/info":
            body = {"networkGenerationHashSeed": state.seed, "networkIdentifier": 152}
        elif path == "/network/properties":
            body = {
                "network": {
                    "identifier": "testnet",
                    "epochAdjustment": "1667250467s",
                    "generationHashSeed": state.seed,
                },
                "plugins": {"restrictionaccount": {"maxAccountRestrictionValues": "100"}},
                "chain": {"currencyMosaicId": "0x72C0'212E'67A0'8BCE"},
            }
        elif path.startswith("/accounts/"):
            body = {
                "account": {
                    "address": Address(last).bytes.hex().upper(),
                    "mosaics": state.mosaics,
                }
            }
        elif path == "/restrictions/account":
            assert request.method == "POST"
            assert request.headers["content-type"] == "application/json"
            payload = json.loads(request.content)
            assert set(payload) == {"addresses"} and isinstance(payload["addresses"], list)
            (address,) = payload["addresses"]
            assert str(Address(address)) == address and FACADE.network.is_valid_address(Address(address))
            state.restriction_queries.append(address)
            if state.unavailable:
                raise httpx.ReadTimeout("unavailable")
            if state.missing_restriction_api:
                return httpx.Response(
                    404,
                    json={"code": "ResourceNotFound", "message": "/restrictions/account does not exist"},
                )
            if not state.rules:
                return json_response(200, [])
            body = [
                {
                    "accountRestrictions": {
                        "version": state.restriction_version,
                        "address": Address(address).bytes.hex().upper(),
                        "restrictions": [
                            {"restrictionFlags": k, "values": list(v)} for k, v in state.rules.items()
                        ],
                    }
                }
            ]
            if state.restriction_version is ...:
                del body[0]["accountRestrictions"]["version"]
        elif path == "/chain/info":
            body = {"height": "55", "latestFinalizedBlock": {"height": state.finalized}}
        elif path == "/transactionStatus":
            tx_hash = status_hash(request)
            state.status_queries.append(tx_hash)
            if tx_hash in state.status_codes:
                return json_response(state.status_codes[tx_hash], {"code": "ResourceNotFound"})
            if state.group == "not_found" or tx_hash not in state.status_heights:
                return json_response(200, [])
            body = [
                {
                    "hash": tx_hash,
                    "height": state.status_heights[tx_hash],
                    "group": state.group,
                    "code": "Failure_RestrictionAccount_Address_Interaction_Prohibited"
                    if state.group == "failed"
                    else "Success",
                }
            ]
        elif path.startswith("/transactions/confirmed/"):
            assert request.method == "GET"
            if last not in state.transactions:
                return json_response(404, {"code": "ResourceNotFound"})
            body = state.transactions[last]
            if body["meta"]["height"] == state.confirmed_timeout_at:
                raise httpx.ReadTimeout("detail timeout")
        elif path == "/transactions" and request.method == "PUT":
            tx = sc.TransactionFactory.deserialize(bytes.fromhex(json.loads(request.content)["payload"]))
            assert FACADE.verify_transaction(tx, Signature(tx.signature.bytes))
            state.announced.append(tx)
            height = 50 if tx.type_ == sc.TransactionType.TRANSFER else state.next_setup_height
            register_transaction(state, tx, height)
            if state.timeout:
                raise httpx.ReadTimeout("lost reply")
            if tx.type_ != sc.TransactionType.TRANSFER:
                values = state.rules.setdefault(tx.restriction_flags.value, set())
                for value in tx.restriction_additions:
                    values.add(value.value if isinstance(value, sc.TransactionType) else str(value))
            return httpx.Response(202)
        else:
            pytest.fail(path)
        return json_response(state.http_statuses.get(path, 200), body)

    state.transport = httpx.MockTransport(respond)
    async with httpx.AsyncClient(base_url=config.node_url, transport=state.transport) as client:
        state.node = SymbolRest(client)
        yield state


@pytest.fixture
async def transit(config):
    async with mock_transit(config) as state:
        yield state


@asynccontextmanager
async def mock_transit(config):
    import base64

    from symbolchain.CryptoTypes import PrivateKey
    from symbolchain.symbol.KeyPair import KeyPair

    from symbol_wallet.signer import KEY_SETTINGS, VaultSigner

    # Ephemeral SDK test double only. The application has no private key API.
    key = KeyPair(PrivateKey.random())
    state = SimpleNamespace(
        key=key,
        inputs=[],
        override=None,
        metadata={
            **KEY_SETTINGS,
            "latest_version": 1,
            "deletion_allowed": False,
            "keys": {"1": {"public_key": base64.b64encode(key.public_key.bytes).decode()}},
        },
    )

    def respond(request):
        if request.url.path == "/transit/keys/symbol-agent":
            return json_response(200, {"data": state.metadata})
        assert request.url.path == "/transit/sign/symbol-agent"
        data = json.loads(request.content)
        assert data["key_version"] == "1"
        payload = base64.b64decode(data["input"])
        state.inputs.append(payload)
        signature = "vault:v1:" + base64.b64encode(key.sign(payload).bytes).decode()
        return json_response(200, {"data": {"signature": state.override or signature}})

    state.transport = httpx.MockTransport(respond)
    async with httpx.AsyncClient(base_url="http://vault.invalid", transport=state.transport) as client:
        state.signer = VaultSigner(client, config.vault)
        yield state


@pytest.fixture
async def prepared(tmp_path, config, chain, transit):
    from scripts.setup_wallet import save_state
    from symbol_wallet.wallet import identity

    path = tmp_path / "wallet-state.json"
    save_state(
        path,
        {
            "identity": identity(config, await transit.signer.public_key()),
            "hashes": seed_setup(chain, config, transit.key),
        },
    )
    chain.rules = config.policy.expected()
    return path


@pytest.fixture
async def wallet(config, transit, chain, prepared):
    from symbol_wallet.wallet import Wallet

    return await Wallet.create(config, transit.signer, chain.node, prepared)

import asyncio
import base64
import json
import time
from contextlib import nullcontext
from unittest.mock import Mock

import httpx
import pytest
from conftest import Chunks, seed_setup, seed_transfer
from symbolchain.CryptoTypes import PrivateKey, PublicKey
from symbolchain.symbol.KeyPair import KeyPair

from scripts import setup_wallet
from scripts.setup_wallet import restrict, save_state
from symbol_wallet import http_io, server
from symbol_wallet import wallet as wallet_core
from symbol_wallet.policy import FACADE, Config, Rejected
from symbol_wallet.wallet import Wallet, identity, verify_setup_transaction

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    "reason",
    [
        "recipient",
        "amount",
        "fee",
        "missing",
        "additional",
        "operation",
        "timeout",
        "network",
        "unsafe_key",
        "rotated",
    ],
)
async def test_no_sign_or_announce_on_denial(wallet, transit, chain, reason):
    recipient = wallet.policy.allowed_recipients[0]
    amount = "1"
    match reason:
        case "recipient":
            recipient = wallet.address
        case "amount":
            amount = "10.000001"
        case "fee":
            wallet.policy = wallet.policy.model_copy(update={"max_fee": 1})
        case "missing":
            chain.rules.clear()
        case "additional":
            chain.rules[1] = {"bad"}
        case "operation":
            chain.rules[16388].remove(17232)
        case "timeout":
            chain.unavailable = True
        case "network":
            chain.seed = "A" * 64
        case "unsafe_key":
            transit.metadata["exportable"] = True
        case "rotated":
            transit.metadata["latest_version"] = 2

    match = "Account restrictions mismatch" if reason == "missing" else None
    with pytest.raises(httpx.ReadTimeout if reason == "timeout" else Rejected, match=match):
        await wallet.transfer(recipient, amount)

    assert transit.inputs == []
    assert chain.announced == []


@pytest.mark.parametrize(
    "signature",
    [
        "vault:v1:****",
        "vault:v1:AA==",
        "vault:v2:AA==",
        "other:v1:AA==",
        "malformed",
        "vault:v1:" + base64.b64encode(bytes(64)).decode(),
    ],
)
async def test_invalid_signature_never_announced(wallet, transit, chain, signature):
    transit.override = signature
    with pytest.raises(ValueError):
        await wallet.transfer(wallet.policy.allowed_recipients[0], "1")
    assert len(transit.inputs) == 1
    assert chain.announced == []


@pytest.mark.parametrize(
    "amount,atomic",
    [
        ("9.999999", 9_999_999),
        ("10", 10_000_000),
        ("10.000000", 10_000_000),
        ("10.000001", None),
    ],
)
async def test_loaded_transfer_limit(installed_config, prepared, chain, transit, amount, atomic):
    before = installed_config.read_bytes()
    config = Config.load()
    assert config.policy.max_transfer_amount == 10_000_000
    wallet = await Wallet.create(config, transit.signer, chain.node, prepared)
    recipient = config.policy.allowed_recipients[0]

    if atomic is None:
        with pytest.raises(Rejected, match="Amount denied"):
            await wallet.transfer(recipient, amount)
        assert transit.inputs == chain.announced == []
        assert ("PUT", "/transactions") not in chain.requests
    else:
        result = await wallet.transfer(recipient, amount)
        (tx,) = chain.announced
        assert tx.mosaics[0].amount.value == atomic
        assert result == {"hash": str(FACADE.hash_transaction(tx)), "status": "announced"}
        assert transit.inputs == [FACADE.extract_signing_payload(tx)]
    assert installed_config.read_bytes() == before
    assert wallet.policy.max_transfer_amount == 10_000_000


async def test_unknown_has_original_hash_without_retry(wallet, transit, chain):
    chain.timeout = True
    result = await wallet.transfer(wallet.policy.allowed_recipients[0], "10")
    (tx,) = chain.announced
    assert result == {"hash": str(FACADE.hash_transaction(tx)), "status": "unknown"}
    assert transit.inputs == [FACADE.extract_signing_payload(tx)]
    assert tx.mosaics[0].amount.value == 10_000_000


@pytest.mark.parametrize(
    ("group", "finalized", "expected"),
    [
        ("not_found", "50", {"status": "not_found"}),
        ("unconfirmed", "50", {"status": "unconfirmed"}),
        ("confirmed", "49", {"status": "confirmed", "height": "50"}),
        ("confirmed", "50", {"status": "finalized", "height": "50"}),
        (
            "failed",
            "50",
            {"status": "failed", "code": "Failure_RestrictionAccount_Address_Interaction_Prohibited"},
        ),
    ],
)
async def test_transaction_status(wallet, chain, group, finalized, expected):
    chain.status_heights["D" * 64] = "50"
    chain.group = group
    chain.finalized = finalized
    assert await wallet.get_transaction_status("d" * 64) == {"hash": "D" * 64, **expected}


@pytest.mark.parametrize("last", ["finalized", "failed"])
async def test_wait_finalized(chain, transit, monkeypatch, last):
    tx_hash = "A" * 64
    chain.status_heights[tx_hash] = "50"
    chain.finalized = "49"
    chain.group = "not_found"
    steps = iter(["unconfirmed", "confirmed", "failed" if last == "failed" else "confirmed"])

    async def advance(delay):
        assert delay == 15
        chain.group = next(steps)
        if len(chain.status_queries) == 3:
            chain.finalized = "50"

    with monkeypatch.context() as patch:
        patch.setattr(setup_wallet.asyncio, "sleep", advance)
        if last == "failed":
            with pytest.raises(Rejected, match="Setup transaction failed"):
                await setup_wallet.wait_finalized(chain.node, tx_hash)
        else:
            assert await setup_wallet.wait_finalized(chain.node, tx_hash) == {
                "hash": tx_hash,
                "status": "finalized",
                "height": "50",
            }
    assert chain.status_queries == [tx_hash] * 4
    assert transit.inputs == chain.announced == []


@pytest.mark.parametrize("tool", ["get_balance", "get_transaction_status"])
@pytest.mark.parametrize("offset", [-0.01, 0, 0.01])
async def test_inline_read_deadline(wallet, chain, transit, monkeypatch, tool, offset):
    tx_hash = "D" * 64
    chain.status_heights[tx_hash] = "50"
    if tool == "get_balance":
        args = {}
        expected = {"amount_atomic": "10001234", "amount_xym": "10.001234"}
        final_path = f"/accounts/{wallet.address}"
        interval = 8
    else:
        args = {"tx_hash": tx_hash}
        expected = {"hash": tx_hash, "status": "finalized", "height": "50"}
        final_path = "/transactionStatus"
        interval = 6

    # Three or four inline responses total 24s +/- offset. Each stays below the real 10s limit.
    read = getattr(wallet, tool)
    original = chain.transport.handler
    loop = asyncio.get_running_loop()
    start = now = loop.time()

    def respond(request):
        nonlocal now
        response = original(request)
        now += interval
        if request.url.path == final_path:
            now += offset
        return response

    with monkeypatch.context() as patch:
        patch.setattr(wallet_core, "TOOL_TIMEOUT", 24)
        patch.setattr(loop, "time", lambda: now)
        patch.setattr(chain.transport, "handler", respond)
        if offset < 0:
            assert await read(**args) == expected
        else:
            with pytest.raises(TimeoutError):
                await read(**args)
        assert chain.requests[-1] == ("GET" if tool == "get_balance" else "POST", final_path)
        if tool == "get_transaction_status":
            assert chain.status_queries[-1] == tx_hash
        assert now == start + 24 + offset

    assert await read(**args) == expected
    assert transit.inputs == chain.announced == []


async def test_requires_finalized_setup(prepared, config, transit, chain):
    chain.finalized = "49"
    with pytest.raises(Rejected, match="Setup not finalized"):
        await Wallet.create(config, transit.signer, chain.node, prepared)


@pytest.mark.parametrize(
    "completed", [0, 1, 2], ids=["M1-initial", "M1-28-after-address", "M1-28-after-operation"]
)
async def test_setup_does_not_sign_when_restriction_endpoint_is_missing(
    tmp_path, config, transit, chain, completed
):
    path = tmp_path / "wallet-state.json"
    account = identity(config, await transit.signer.public_key())
    hashes = seed_setup(chain, config, transit.key, completed)
    save_state(path, {"identity": account, "hashes": hashes})
    previous_state = path.read_bytes()
    chain.rules = config.policy.expected(completed)
    chain.missing_restriction_api = True

    with pytest.raises(httpx.HTTPStatusError) as error:
        await restrict(path, config, transit.signer, chain.node)

    response = error.value.response
    assert response.status_code == 404
    assert response.json() == {
        "code": "ResourceNotFound",
        "message": "/restrictions/account does not exist",
    }
    assert chain.restriction_queries == [account["address"]]
    assert transit.inputs == []
    assert chain.announced == []
    assert path.read_bytes() == previous_state
    assert json.loads(path.read_text())["hashes"] == hashes


@pytest.mark.parametrize(
    "completed", [0, 1, 2], ids=["unexpected-existing", "M1-30-address", "M1-30-operation"]
)
async def test_setup_stops_on_unexpected_restriction_state(tmp_path, config, transit, chain, completed):
    path = tmp_path / "wallet-state.json"
    account = identity(config, await transit.signer.public_key())
    save_state(path, {"identity": account, "hashes": seed_setup(chain, config, transit.key, completed)})
    previous_state = path.read_bytes()
    chain.rules = {} if completed else config.policy.expected(1)

    with pytest.raises(Rejected, match="Unexpected restrictions"):
        await restrict(path, config, transit.signer, chain.node)

    assert chain.restriction_queries == [account["address"]]
    assert transit.inputs == []
    assert chain.announced == []
    assert path.read_bytes() == previous_state


async def test_completed_setup_does_not_sign_or_announce_again(tmp_path, config, transit, chain):
    path = tmp_path / "wallet-state.json"
    save_state(path, {"identity": identity(config, await transit.signer.public_key()), "hashes": []})
    await restrict(path, config, transit.signer, chain.node)
    previous_state = path.read_bytes()
    assert chain.rules == config.policy.expected()
    assert len(transit.inputs) == len(chain.announced) == 3
    assert json.loads(previous_state)["hashes"] == [
        str(FACADE.hash_transaction(tx)) for tx in chain.announced
    ]

    await restrict(path, config, transit.signer, chain.node)

    assert len(transit.inputs) == len(chain.announced) == 3
    assert path.read_bytes() == previous_state


@pytest.mark.parametrize("missing_api", [True, False], ids=["M1-31", "M1-32"])
async def test_mcp_requires_current_restrictions(
    prepared, installed_config, transit, chain, monkeypatch, missing_api
):
    chain.missing_restriction_api = missing_api
    chain.rules.clear()
    create_server = Mock()
    monkeypatch.setattr(server, "STATE_PATH", prepared)
    monkeypatch.setattr(server, "runtime_vault", lambda: nullcontext(transit.signer.client))
    monkeypatch.setattr(server, "node_client", lambda url: nullcontext(chain.node.client))
    monkeypatch.setattr(server, "create_server", create_server)

    message = "Startup failed" if missing_api else "Account restrictions mismatch"
    with pytest.raises(SystemExit, match=message):
        await server.async_main()

    assert chain.restriction_queries == [json.loads(prepared.read_text())["identity"]["address"]]
    create_server.assert_not_called()
    assert transit.inputs == []
    assert chain.announced == []


async def test_transfer_stops_when_restriction_endpoint_disappears(wallet, transit, chain):
    chain.missing_restriction_api = True
    with pytest.raises(httpx.HTTPStatusError) as error:
        await wallet.transfer(wallet.policy.allowed_recipients[0], "1")

    assert error.value.response.status_code == 404
    assert error.value.request.url.path == "/restrictions/account"
    assert chain.restriction_queries == [wallet.address, wallet.address]
    assert transit.inputs == []
    assert chain.announced == []


async def test_no_repair_of_changed_restrictions(prepared, config, transit, chain):
    chain.rules.clear()
    with pytest.raises(Rejected, match="Unexpected final restrictions"):
        await restrict(prepared, config, transit.signer, chain.node)
    assert transit.inputs == []


async def test_setup_records_hash_before_uncertain_announce(tmp_path, config, transit, chain):
    path = tmp_path / "state.json"
    save_state(path, {"identity": identity(config, await transit.signer.public_key()), "hashes": []})
    chain.timeout = True
    chain.group = "failed"

    for _ in range(2):
        with pytest.raises(Rejected, match="Setup transaction failed"):
            await restrict(path, config, transit.signer, chain.node)

    (tx,) = chain.announced
    assert json.loads(path.read_text())["hashes"] == [str(FACADE.hash_transaction(tx))]
    assert len(transit.inputs) == 1


@pytest.mark.parametrize("case", ["unknown_key", "recipient_changed", "missing_step", "duplicate_hash"])
async def test_reject_untrusted_setup_history(case, config, transit, chain, prepared):
    state = json.loads(prepared.read_text())
    if case == "unknown_key":
        state["identity"]["public_key"] = "00" * 32
    elif case == "recipient_changed":
        state["identity"]["recipients"] = []
    elif case == "missing_step":
        state["hashes"].pop()
    else:
        state["hashes"][1] = state["hashes"][0]
    save_state(prepared, state)

    with pytest.raises(Rejected):
        await Wallet.create(config, transit.signer, chain.node, prepared)
    assert not transit.inputs


async def test_refuses_to_initialize_new_key_over_existing_state(config, transit, prepared):
    from scripts.setup_wallet import initialize

    previous = prepared.read_bytes()
    transit.metadata["keys"]["1"]["public_key"] = base64.b64encode(bytes([2]) * 32).decode()
    with pytest.raises(Rejected, match="Wallet state mismatch"):
        await initialize(prepared, config, transit.signer)
    assert prepared.read_bytes() == previous


async def test_setup_lookups_only_at_startup(wallet, prepared, chain):
    hashes = json.loads(prepared.read_bytes())["hashes"]
    expected = [("GET", "/node/info"), ("GET", "/network/properties"), ("GET", "/chain/info")]
    for h in hashes:
        expected.extend([("POST", "/transactionStatus"), ("GET", f"/transactions/confirmed/{h}")])
    assert chain.status_queries == hashes
    assert chain.requests == [*expected, ("POST", "/restrictions/account")]

    chain.requests.clear()
    await wallet.transfer(wallet.policy.allowed_recipients[0], "1")
    assert chain.requests == [
        ("GET", "/node/info"),
        ("GET", "/network/properties"),
        ("POST", "/restrictions/account"),
        ("PUT", "/transactions"),
    ]


async def assert_history_rejected(path, config, transit, chain, message):
    before = path.read_bytes()
    assert chain.rules == config.policy.expected()
    with pytest.raises(Rejected, match=message) as error:
        await Wallet.create(config, transit.signer, chain.node, path)
    assert "private-marker" not in str(error.value)
    assert transit.inputs == chain.announced == []
    assert path.read_bytes() == before
    assert chain.restriction_queries == []


@pytest.mark.parametrize(
    "positions", [(0, 1, 2), (0,), (1,), (2,)], ids=["M2-09", "M2-10", "M2-11", "M2-12"]
)
async def test_unrelated_finalized_transfers(prepared, config, transit, chain, positions):
    state = json.loads(prepared.read_bytes())
    for index in positions:
        state["hashes"][index] = seed_transfer(chain, config, transit.key, 48 + index)
    save_state(prepared, state)

    await assert_history_rejected(prepared, config, transit, chain, "Unexpected setup transaction")


async def test_other_wallet_setup(prepared, config, transit, chain):
    state = json.loads(prepared.read_bytes())
    state["hashes"][0] = seed_setup(chain, config, KeyPair(PrivateKey.random()), 1)[0]
    save_state(prepared, state)
    await assert_history_rejected(prepared, config, transit, chain, "Setup signer mismatch")


@pytest.mark.parametrize("order", [(2, 1, 0), (0, 2, 1)], ids=["M2-14", "M2-15"])
async def test_reordered_setup(prepared, config, transit, chain, order):
    state = json.loads(prepared.read_bytes())
    state["hashes"] = [state["hashes"][i] for i in order]
    save_state(prepared, state)
    await assert_history_rejected(
        prepared, config, transit, chain, "Unexpected setup transaction|Setup operation mismatch"
    )


@pytest.mark.parametrize(
    ("height", "status_height", "message"),
    [
        ("48", "48", "Invalid setup order"),
        ("47", "47", "Invalid setup order"),
        ("48", "49", "Setup height mismatch"),
    ],
    ids=["M2-16", "M2-17", "M2-21"],
)
async def test_setup_heights(prepared, config, transit, chain, height, status_height, message):
    second = json.loads(prepared.read_bytes())["hashes"][1]
    chain.transactions[second]["meta"]["height"] = height
    chain.status_heights[second] = status_height
    await assert_history_rejected(prepared, config, transit, chain, message)


async def test_setup_meta_hash(prepared, config, transit, chain):
    first, second, _ = json.loads(prepared.read_bytes())["hashes"]
    chain.transactions[first]["meta"]["hash"] = second
    await assert_history_rejected(
        prepared, config, transit, chain, "Unexpected confirmed transaction hash"
    )


@pytest.mark.parametrize(
    "case", ["as_is", "reverse", "missing", "extra", "duplicate", "alias", "malformed"]
)
async def test_setup_recipients(tmp_path, config, transit, chain, case):
    other = FACADE.network.public_key_to_address(PublicKey(bytes([3]) * 32))
    data = config.model_dump(mode="json")
    data["policy"]["allowed_recipients"].append(str(other))
    config = Config.model_validate(data)
    hashes = seed_setup(chain, config, transit.key)
    account = identity(config, await transit.signer.public_key())
    path = tmp_path / "wallet-state.json"
    save_state(path, {"identity": account, "hashes": hashes})
    chain.rules = config.policy.expected()
    additions = chain.transactions[hashes[0]]["transaction"]["restrictionAdditions"]
    match case:
        case "reverse":
            additions.reverse()
        case "missing":
            additions.pop()
        case "extra":
            extra = FACADE.network.public_key_to_address(PublicKey(bytes([4]) * 32))
            additions.append(extra.bytes.hex().upper())
        case "duplicate":
            additions.append(additions[0])
        case "alias":
            additions[0] = "99" + "01" * 7 + "80" + "00" * 15
        case "malformed":
            additions[0] = "private-marker"

    if case in ("as_is", "reverse"):
        assert (await Wallet.create(config, transit.signer, chain.node, path)).address == account[
            "address"
        ]
        assert chain.restriction_queries == [account["address"]]
    else:
        await assert_history_rejected(path, config, transit, chain, "Setup addresses mismatch")


@pytest.mark.parametrize(
    ("step", "field", "value"),
    [
        (0, "signerPublicKey", "00" * 32),
        (0, "network", 104),
        (1, "version", 2),
        (2, "type", 16720),
        (0, "restrictionFlags", 1),
        (0, "restrictionFlags", 0xC001),
        (1, "restrictionFlags", 0xC004),
        (0, "restrictionAdditions", []),
        (0, "restrictionAdditions", [{}]),
        (1, "restrictionAdditions", [17232, 16724]),
        (2, "restrictionAdditions", [17232, 16724]),
        (2, "restrictionAdditions", [16724, 16724]),
        (2, "restrictionDeletions", [17232]),
        (1, "restrictionDeletions", None),
        (0, "version", True),
        (1, "version", 1.0),
        (0, "network", "152"),
        (0, "network", 152.0),
        (2, "type", 17232.0),
        (1, "restrictionFlags", 16388.0),
        (1, "restrictionAdditions", 17232),
        (1, "restrictionAdditions", ["17232"]),
        (1, "restrictionAdditions", [17232.0]),
        (2, "restrictionAdditions", [True]),
        *[
            (0, name, ...)
            for name in (
                "signerPublicKey",
                "network",
                "version",
                "type",
                "restrictionFlags",
                "restrictionAdditions",
                "restrictionDeletions",
            )
        ],
    ],
)
async def test_setup_fields(prepared, config, transit, chain, step, field, value):
    tx_hash = json.loads(prepared.read_bytes())["hashes"][step]
    tx = chain.transactions[tx_hash]["transaction"]
    if value is ...:
        del tx[field]
    else:
        tx[field] = value
    await assert_history_rejected(prepared, config, transit, chain, "setup|Setup")
    assert chain.requests[-1] == ("GET", f"/transactions/confirmed/{tx_hash}")


@pytest.mark.parametrize("completed", [1, 2])
@pytest.mark.parametrize("valid", [True, False])
async def test_resume_setup(tmp_path, config, transit, chain, completed, valid):
    path = tmp_path / "wallet-state.json"
    hashes = seed_setup(chain, config, transit.key, completed)
    chain.rules = config.policy.expected(completed)
    if not valid:
        hashes[-1] = seed_transfer(chain, config, transit.key, 47 + completed)
    save_state(path, {"identity": identity(config, await transit.signer.public_key()), "hashes": hashes})
    before = path.read_bytes()

    if not valid:
        with pytest.raises(Rejected, match="Unexpected setup transaction"):
            await restrict(path, config, transit.signer, chain.node)
        assert transit.inputs == chain.announced == []
        assert path.read_bytes() == before
        assert chain.rules == config.policy.expected(completed)
        assert chain.requests[-1] == ("GET", f"/transactions/confirmed/{hashes[-1]}")
        return

    await restrict(path, config, transit.signer, chain.node)
    assert len(transit.inputs) == len(chain.announced) == 3 - completed
    assert json.loads(path.read_bytes())["hashes"] == hashes + [
        str(FACADE.hash_transaction(tx)) for tx in chain.announced
    ]
    assert chain.rules == config.policy.expected()


@pytest.mark.parametrize(
    ("completed", "failure"),
    [
        pytest.param(1, "read", id="M2-50"),
        pytest.param(2, "read", id="M2-51"),
        pytest.param(3, "read", id="M2-52"),
        (1, "deadline"),
        (1, "oversized"),
        (1, "duplicate"),
    ],
)
async def test_confirmed_timeout_and_recovery(
    tmp_path, config, transit, chain, completed, failure, monkeypatch
):
    path = tmp_path / "wallet-state.json"
    account = identity(config, await transit.signer.public_key())
    save_state(path, {"identity": account, "hashes": []})
    original = chain.transport.handler

    async def respond(request):
        response = original(request)
        if not request.url.path.startswith("/transactions/confirmed/"):
            return response
        raw = await response.aread()
        if failure == "deadline":
            return httpx.Response(200, stream=Chunks(asyncio.Event(), raw))
        if failure == "oversized":
            return httpx.Response(200, headers={"content-length": "9999999"}, stream=Chunks(raw))
        return httpx.Response(200, stream=Chunks(raw.replace(b'"height":', b'"height":"1","height":')))

    with monkeypatch.context() as patch:
        if failure == "read":
            chain.confirmed_timeout_at = str(47 + completed)
        else:
            patch.setattr(chain.transport, "handler", respond)
            patch.setattr(http_io, "REQUEST_TIMEOUT", 0.1)
        expected = {
            "read": (httpx.ReadTimeout, "detail timeout"),
            "deadline": (TimeoutError, None),
            "oversized": (Rejected, "Response too large"),
            "duplicate": (Rejected, "Duplicate JSON key"),
        }
        error, message = expected[failure]
        with pytest.raises(error, match=message):
            await restrict(path, config, transit.signer, chain.node)

    saved = json.loads(path.read_bytes())["hashes"]
    assert len(transit.inputs) == len(chain.announced) == len(saved) == completed
    assert saved == [str(FACADE.hash_transaction(tx)) for tx in chain.announced]
    assert chain.rules == config.policy.expected(completed)
    assert chain.requests[-1] == ("GET", f"/transactions/confirmed/{saved[-1]}")
    assert len(chain.restriction_queries) == completed

    chain.confirmed_timeout_at = None
    chain.requests.clear()
    chain.status_queries.clear()
    await restrict(path, config, transit.signer, chain.node)

    hashes = json.loads(path.read_bytes())["hashes"]
    assert hashes[:completed] == saved
    assert len(transit.inputs) == len(chain.announced) == len(set(hashes)) == 3
    assert hashes == [str(FACADE.hash_transaction(tx)) for tx in chain.announced]
    assert chain.status_queries == hashes
    for h in hashes:
        assert chain.requests.count(("GET", f"/transactions/confirmed/{h}")) == 1
    assert chain.rules == config.policy.expected()
    assert (await Wallet.create(config, transit.signer, chain.node, path)).address == account["address"]


@pytest.mark.parametrize(
    ("step", "message"), [(3, "Unknown setup step"), (0, "Setup status hash mismatch")]
)
async def test_reject_invalid_verification_context(prepared, config, transit, chain, step, message):
    first, second, _ = json.loads(prepared.read_bytes())["hashes"]
    status = await chain.node.status(second if step == 0 else first)
    before = chain.requests.copy()
    with pytest.raises(Rejected, match=message):
        await verify_setup_transaction(
            chain.node, first, status, await transit.signer.public_key(), config.policy, step, 0
        )
    assert chain.requests == before
    assert transit.inputs == chain.announced == []


@pytest.mark.parametrize("version", [pytest.param(..., id="missing"), 999, True, 1.0, "1"])
async def test_invalid_restriction_version_blocks_transfer(wallet, prepared, chain, transit, version):
    before = prepared.read_bytes()
    assert chain.rules == wallet.policy.expected()
    chain.restriction_version = version

    with pytest.raises(Rejected, match="Invalid restrictions response"):
        await wallet.transfer(wallet.policy.allowed_recipients[0], "1")

    assert chain.restriction_queries == [wallet.address, wallet.address]
    assert transit.inputs == chain.announced == []
    assert prepared.read_bytes() == before


@pytest.mark.parametrize("endpoint", ["chain", "status"])
@pytest.mark.parametrize("code", [201, 202, 206])
async def test_startup_requires_http_200_for_finalization(
    prepared, config, transit, chain, endpoint, code
):
    first = json.loads(prepared.read_bytes())["hashes"][0]
    if endpoint == "chain":
        chain.http_statuses["/chain/info"] = code
        expected = ("GET", "/chain/info")
    else:
        chain.status_codes[first] = code
        expected = ("POST", "/transactionStatus")

    await assert_history_rejected(prepared, config, transit, chain, "Unexpected REST status")
    assert chain.requests[-1] == expected
    assert chain.requests.count(expected) == 1
    assert chain.status_queries == ([] if endpoint == "chain" else [first])


async def test_invalid_mosaic_blocks_setup(tmp_path, config, transit, chain):
    path = tmp_path / "wallet-state.json"
    account = identity(config, await transit.signer.public_key())
    save_state(path, {"identity": account, "hashes": []})
    before = path.read_bytes()
    chain.mosaics = [
        {"id": "72C0212E67A08BCE", "amount": "10000000"},
        {"id": "0000000000000001", "amount": "-1"},
    ]

    with pytest.raises(Rejected, match="Invalid REST integer"):
        await restrict(path, config, transit.signer, chain.node)

    assert chain.requests[-1] == ("GET", f"/accounts/{account['address']}")
    assert chain.rules == {}
    assert transit.inputs == chain.announced == []
    assert path.read_bytes() == before


@pytest.mark.parametrize("endpoint", ["chain", "status"])
async def test_http_206_blocks_setup_resume(tmp_path, config, transit, chain, endpoint):
    path = tmp_path / "wallet-state.json"
    hashes = seed_setup(chain, config, transit.key, 1)
    save_state(path, {"identity": identity(config, await transit.signer.public_key()), "hashes": hashes})
    before = path.read_bytes()
    chain.rules = config.policy.expected(1)
    if endpoint == "chain":
        chain.http_statuses["/chain/info"] = 206
        expected = ("GET", "/chain/info")
    else:
        chain.status_codes[hashes[0]] = 206
        expected = ("POST", "/transactionStatus")

    with pytest.raises(Rejected, match="Unexpected REST status"):
        await restrict(path, config, transit.signer, chain.node)

    assert chain.requests[-1] == expected
    assert chain.requests.count(expected) == 1
    assert chain.status_queries == ([] if endpoint == "chain" else [hashes[0]])
    assert transit.inputs == chain.announced == []
    assert path.read_bytes() == before


@pytest.mark.parametrize("completed", [1, 3], ids=["resume", "complete"])
async def test_setup_restriction_version_recovery(tmp_path, config, transit, chain, completed):
    path = tmp_path / "wallet-state.json"
    account = identity(config, await transit.signer.public_key())
    hashes = seed_setup(chain, config, transit.key, completed)
    save_state(path, {"identity": account, "hashes": hashes})
    before = path.read_bytes()
    chain.rules = config.policy.expected(completed)
    chain.restriction_version = 999

    with pytest.raises(Rejected, match="Invalid restrictions response"):
        await restrict(path, config, transit.signer, chain.node)

    assert chain.restriction_queries == [account["address"]]
    assert transit.inputs == chain.announced == []
    assert path.read_bytes() == before

    chain.restriction_version = 1
    await restrict(path, config, transit.signer, chain.node)

    assert len(transit.inputs) == len(chain.announced) == 3 - completed
    assert json.loads(path.read_bytes())["hashes"] == hashes + [
        str(FACADE.hash_transaction(tx)) for tx in chain.announced
    ]
    assert chain.rules == config.policy.expected()
    assert (await Wallet.create(config, transit.signer, chain.node, path)).address == account["address"]


def test_wallet_cannot_skip_initialization():
    with pytest.raises(TypeError, match="Wallet.create"):
        Wallet()


@pytest.mark.parametrize("versions", [b'"version":999,"version":1', b'"version":1,"version":999'])
async def test_duplicate_restriction_version_blocks_transfer(
    wallet, prepared, transit, chain, monkeypatch, versions
):
    before = prepared.read_bytes()
    original = chain.transport.handler
    assert chain.rules == wallet.policy.expected()

    async def respond(request):
        response = original(request)
        if request.url.path != "/restrictions/account":
            return response
        raw = await response.aread()
        assert raw.count(b'"version": 1') == 1
        return httpx.Response(200, stream=Chunks(raw.replace(b'"version": 1', versions)))

    monkeypatch.setattr(chain.transport, "handler", respond)
    with pytest.raises(Rejected, match="^Duplicate JSON key$"):
        await wallet.transfer(wallet.policy.allowed_recipients[0], "1")
    assert chain.restriction_queries == [wallet.address, wallet.address]
    assert transit.inputs == chain.announced == []
    assert prepared.read_bytes() == before


@pytest.mark.parametrize(
    ("path", "failure"),
    [
        ("/node/info", "timeout"),
        ("/restrictions/account", "timeout"),
        ("/transit/keys/symbol-agent", "timeout"),
        ("/transit/keys/symbol-agent", "size"),
        ("/transit/keys/symbol-agent", "duplicate"),
        ("/transit/sign/symbol-agent", "timeout"),
        ("/transit/sign/symbol-agent", "size"),
        ("/transit/sign/symbol-agent", "duplicate"),
        ("/transit/sign/symbol-agent", "json"),
    ],
)
async def test_failed_io_stops_before_next_side_effect(
    wallet, prepared, transit, chain, monkeypatch, path, failure
):
    before = prepared.read_bytes()
    transport = transit.transport if path.startswith("/transit") else chain.transport
    original = transport.handler
    release = asyncio.Event()
    signing = path.startswith("/transit/sign/")
    key = "signature" if signing else "public_key"
    raw = ('{"data":{"%s":"a","%s":"b"}}' % (key, key)).encode()
    chunks = (
        Chunks(release, b"{}")
        if failure == "timeout"
        else Chunks(raw if failure == "duplicate" else b"{")
    )
    headers = {"Content-Length": "9999999"} if failure == "size" else {}
    requests = []

    def respond(request):
        if request.url.path != path:
            return original(request)
        requests.append(request.url.path)
        assert request.headers["accept-encoding"] == "identity"
        original(request)  # Record the request, including any actual test signing.
        return httpx.Response(200, stream=chunks, headers=headers)

    with monkeypatch.context() as patch:
        patch.setattr(transport, "handler", respond)
        patch.setattr(wallet_core, "TOOL_TIMEOUT", 0.1)
        if failure == "timeout":
            async with asyncio.TaskGroup() as tasks:

                async def transfer():
                    with pytest.raises(TimeoutError):
                        await wallet.transfer(wallet.policy.allowed_recipients[0], "1")

                tasks.create_task(transfer())
                await asyncio.wait_for(chunks.entered.wait(), 1)
        else:
            message = {
                "size": "Response too large",
                "duplicate": "Duplicate JSON key",
                "json": "Invalid JSON response",
            }[failure]
            with pytest.raises(Rejected, match=message):
                await wallet.transfer(wallet.policy.allowed_recipients[0], "1")

    release.set()
    await asyncio.sleep(0)
    assert chunks.closed and requests == [path]
    assert len(transit.inputs) == int(signing)
    assert chain.announced == []
    assert prepared.read_bytes() == before
    result = await wallet.transfer(wallet.policy.allowed_recipients[0], "1")
    assert result["status"] == "announced"
    assert len(chain.announced) == 1 and len(transit.inputs) == 1 + int(signing)


@pytest.mark.parametrize("failure", ["request", "tool", "disconnect", "connect"])
async def test_uncertain_put_preserves_signed_hash(wallet, transit, chain, monkeypatch, failure):
    original = chain.transport.handler
    entered = asyncio.Event()
    release = asyncio.Event()

    async def respond(request):
        response = original(request)
        if request.method == "PUT":
            entered.set()
            if failure == "disconnect":
                raise httpx.ReadError("disconnected")
            if failure == "connect":
                raise httpx.ConnectError("offline")
            await release.wait()
        return response

    monkeypatch.setattr(chain.transport, "handler", respond)
    if failure == "tool":
        monkeypatch.setattr(wallet_core, "TOOL_TIMEOUT", 0.1)
    else:
        monkeypatch.setattr(http_io, "REQUEST_TIMEOUT", 0.1)
    result = await wallet.transfer(wallet.policy.allowed_recipients[0], "1")
    assert entered.is_set()
    release.set()
    await asyncio.sleep(0)
    (tx,) = chain.announced
    assert result == {"hash": str(FACADE.hash_transaction(tx)), "status": "unknown"}
    assert len(transit.inputs) == chain.requests.count(("PUT", "/transactions")) == 1


async def test_expiry_during_hash_computation_blocks_put(wallet, chain, transit, monkeypatch):
    original = FACADE.hash_transaction
    hashes = []

    def slow_hash(tx):
        hashes.append(original(tx))
        time.sleep(0.12)  # Simulate synchronous SDK work that outlasts the tool budget.
        return hashes[-1]

    monkeypatch.setattr(FACADE, "hash_transaction", slow_hash)
    monkeypatch.setattr(wallet_core, "TOOL_TIMEOUT", 0.1)
    with pytest.raises(TimeoutError):
        await wallet.transfer(wallet.policy.allowed_recipients[0], "1")
    assert len(hashes) == len(transit.inputs) == 1
    assert chain.announced == []


@pytest.mark.parametrize("second", ["success", "timeout", "cancel"])
async def test_transfer_lock_and_waiters(wallet, chain, transit, monkeypatch, second):
    original = chain.transport.handler
    entered, release = asyncio.Event(), asyncio.Event()
    active = peak = 0

    async def respond(request):
        nonlocal active, peak
        if request.url.path == "/node/info":
            active += 1
            peak = max(peak, active)
        response = original(request)
        if request.url.path == "/restrictions/account":
            entered.set()
            await release.wait()
        if request.method == "PUT":
            active -= 1
        return response

    monkeypatch.setattr(chain.transport, "handler", respond)
    recipient = wallet.policy.allowed_recipients[0]

    async def waiter():
        if second == "timeout":
            with pytest.raises(TimeoutError):
                await wallet.transfer(recipient, "2")
        else:
            return await wallet.transfer(recipient, "2")

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(wallet.transfer(recipient, "1"))
        await entered.wait()
        if second == "timeout":
            monkeypatch.setattr(wallet_core, "TOOL_TIMEOUT", 0.05)
        pending = tasks.create_task(waiter())
        await asyncio.sleep(0)
        assert not pending.done()
        if second == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        if second == "timeout":
            await pending
            monkeypatch.setattr(wallet_core, "TOOL_TIMEOUT", 30.0)
        assert transit.inputs == chain.announced == []
        release.set()

    assert first.result()["status"] == "announced"
    if second == "success":
        assert pending.result()["status"] == "announced"
    assert peak == 1 and active == 0
    expected = [1000000, 2000000] if second == "success" else [1000000]
    assert [tx.mosaics[0].amount.value for tx in chain.announced] == expected
    assert len(transit.inputs) == len(expected)
    assert (await wallet.transfer(recipient, "3"))["status"] == "announced"
    assert len(transit.inputs) == len(chain.announced) == len(expected) + 1


@pytest.mark.parametrize(
    "path", ["/restrictions/account", "/transit/sign/symbol-agent", "/transactions"]
)
async def test_transfer_external_cancellation(wallet, prepared, transit, chain, monkeypatch, path):
    before = prepared.read_bytes()
    transport = transit.transport if path.startswith("/transit") else chain.transport
    original = transport.handler
    held, release = asyncio.Event(), asyncio.Event()
    chunks = Chunks(release)

    async def respond(request):
        response = original(request)
        if request.url.path != path:
            return response
        if request.method == "PUT":
            held.set()
            await release.wait()
            return response
        return httpx.Response(200, stream=chunks)

    with monkeypatch.context() as patch:
        patch.setattr(transport, "handler", respond)
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(wallet.transfer(wallet.policy.allowed_recipients[0], "1"))
            await (held if path == "/transactions" else chunks.entered).wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        if path != "/transactions":
            assert chunks.closed
    release.set()
    await asyncio.sleep(0)
    assert len(transit.inputs) == int(path != "/restrictions/account")
    assert len(chain.announced) == int(path == "/transactions")
    assert prepared.read_bytes() == before
    assert (await wallet.transfer(wallet.policy.allowed_recipients[0], "2"))["status"] == "announced"

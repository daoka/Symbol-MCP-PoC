"""Exercise the manual runner against an offline node. No Testnet sends."""

import json
from types import SimpleNamespace

import httpx
import pytest
from conftest import Chunks, json_response, status_hash
from symbolchain import sc
from symbolchain.CryptoTypes import PublicKey
from symbolchain.symbol.Network import Address

from symbol_wallet.policy import ADDRESS, FACADE, OPERATION, TRANSFER, XYM, Rejected
from tests import e2e_testnet
from tests.e2e_testnet import PROHIBITED, check_transfer

pytestmark = pytest.mark.anyio
RECIPIENT = str(FACADE.network.public_key_to_address(PublicKey(bytes([1]) * 32)))
PUT = ("PUT", "/transactions")


def restriction_response(flag, value, *, address=RECIPIENT, version=1):
    return json_response(
        200,
        [
            {
                "accountRestrictions": {
                    "version": version,
                    "address": Address(address).bytes.hex().upper(),
                    "restrictions": [{"restrictionFlags": flag, "values": [value]}],
                }
            }
        ],
    )


@pytest.fixture
def probe(wallet, chain, transit, monkeypatch, capsys):
    # Keep the node's normal sender and transaction handling. Vary only the inspected responses.
    original = chain.transport.handler
    chain.requests.clear()
    state = SimpleNamespace(
        queries=[], before_status="", status_queries=[], before=None, after=None, failure=None
    )

    def respond(request):
        path = request.url.path
        if path == "/restrictions/account":
            (address,) = json.loads(request.content)["addresses"]
            state.queries.append((address, len(transit.inputs), chain.requests.count(PUT)))
            if address == RECIPIENT:
                assert request.method == "POST"
                response = state.after if state.status_queries else state.before
                if isinstance(response, Exception):
                    raise response
                return response if response is not None else json_response(200, [])
            if state.status_queries:
                if state.failure == "sender_changed":
                    chain.rules.clear()
                elif state.failure == "sender_error":
                    return httpx.Response(500)
        if path == "/transactionStatus":
            tx_hash = status_hash(request)
            state.status_queries.append(tx_hash)
            state.before_status += capsys.readouterr().out
            if state.failure == "status_error":
                raise httpx.ReadTimeout("private-marker")
            if state.failure == "wrong_code":
                return json_response(
                    200, [{"hash": tx_hash, "group": "failed", "code": "Failure_Other"}]
                )
        return original(request)

    monkeypatch.setattr(chain.transport, "handler", respond)
    return state


@pytest.mark.parametrize("negative", [False, True])
async def test_one_shot_runner(wallet, chain, transit, negative, probe, prepared, capsys):
    before = prepared.read_bytes()
    recipient = wallet.policy.allowed_recipients[0]
    if negative:
        recipient = RECIPIENT
        chain.group = "failed"

    await check_transfer(wallet, recipient, negative)

    (tx,) = chain.announced
    assert len(transit.inputs) == chain.requests.count(PUT) == 1
    assert type(tx) is sc.TransferTransactionV1 and tx.type_ == sc.TransactionType.TRANSFER
    assert tx.version == 1 and tx.network == sc.NetworkType.TESTNET and not tx.message
    assert tx.signer_public_key.bytes == wallet.public_key.bytes
    assert 0 < tx.fee.value <= wallet.policy.max_fee
    assert str(Address(tx.recipient_address.bytes)) == recipient
    assert len(tx.mosaics) == 1 and tx.mosaics[0].mosaic_id.value == XYM
    assert tx.mosaics[0].amount.value == 1
    tx_hash = str(FACADE.hash_transaction(tx))
    assert probe.status_queries == [tx_hash]
    assert tx_hash in probe.before_status and "announced" in probe.before_status
    assert "PASS" not in probe.before_status
    assert prepared.read_bytes() == before
    output = capsys.readouterr().out
    if negative:
        assert probe.queries == [
            (wallet.address, 0, 0),
            (recipient, 0, 0),
            (wallet.address, 1, 1),
            (recipient, 1, 1),
        ]
        assert "Pre-check sender" in probe.before_status and "Pre-check recipient" in probe.before_status
        assert "failed" in output
        assert (
            output.index(PROHIBITED)
            < output.index("Post-check sender")
            < output.index("Post-check recipient")
            < output.index("PASS")
        )
    else:
        assert probe.queries == [(wallet.address, 0, 0)]
        assert "finalized" in output


async def test_negative_runner_refuses_allowed_address(wallet, transit, chain):
    with pytest.raises(Rejected, match="non-allowlisted"):
        await check_transfer(wallet, wallet.policy.allowed_recipients[0], True)
    assert not transit.inputs
    assert PUT not in chain.requests


@pytest.mark.parametrize(
    "case,reason",
    [
        ("self", "non-allowlisted"),
        ("invalid", "Invalid Testnet address"),
        ("sender_changed", "Sender restrictions mismatch"),
        ("sender_empty", "Sender restrictions mismatch"),
        ("policy_accepts", "Policy did not reject"),
        ("wrong_reason", "Unexpected policy rejection"),
    ],
)
async def test_blocked_preconditions(wallet, transit, chain, probe, monkeypatch, case, reason, capsys):
    recipient = wallet.address if case == "self" else RECIPIENT
    if case == "invalid":
        recipient = "invalid"
    elif case == "sender_changed":
        chain.rules[OPERATION].remove(TRANSFER)
    elif case == "sender_empty":
        chain.rules.clear()
    elif case == "policy_accepts":
        monkeypatch.setattr(type(wallet.policy), "check_input", lambda self, address, amount: None)
    elif case == "wrong_reason":

        def reject(self, address, amount):
            raise Rejected("Amount denied")

        monkeypatch.setattr(type(wallet.policy), "check_input", reject)

    with pytest.raises(Rejected, match=reason):
        await check_transfer(wallet, recipient, True)
    assert probe.queries == ([(wallet.address, 0, 0)] if case.startswith("sender") else [])
    assert transit.inputs == chain.announced == []
    assert PUT not in chain.requests and "PASS" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "case,reason",
    [
        ("incoming", "Unexpected restriction"),
        ("block", "Unexpected restriction"),
        ("outgoing", "Recipient must have no"),
        ("operation", "Recipient must have no"),
        ("mosaic", "Unexpected restriction"),
        ("unknown", "Unexpected restriction"),
        ("address", "Invalid restrictions response"),
        ("version", "Invalid restrictions response"),
        ("json", "Invalid restrictions response"),
        ("duplicate", "Duplicate JSON key"),
        ("oversize", "Response too large"),
        ("404", "404"),
        ("500", "500"),
        ("timeout", "timeout"),
    ],
)
async def test_recipient_must_be_unrestricted(
    wallet, transit, chain, prepared, probe, capsys, case, reason
):
    before = prepared.read_bytes()
    chain.group = "failed"
    error = Rejected
    flags = sc.AccountRestrictionFlags
    other = Address(wallet.policy.allowed_recipients[0]).bytes.hex().upper()
    if case in ("404", "500"):
        probe.before = httpx.Response(int(case))
        error = httpx.HTTPStatusError
    elif case == "timeout":
        probe.before = httpx.ReadTimeout("timeout")
        error = httpx.ReadTimeout
    elif case in ("json", "duplicate", "oversize"):
        data = {"json": b"{", "duplicate": b'[{"x":1,"x":1}]', "oversize": b"[]"}[case]
        headers = {"Content-Length": "1048577"} if case == "oversize" else {}
        probe.before = httpx.Response(200, headers=headers, stream=Chunks(data))
    elif case == "block":
        probe.before = restriction_response(
            (flags.ADDRESS | flags.BLOCK).value, Address(wallet.address).bytes.hex().upper()
        )
    elif case == "operation":
        probe.before = restriction_response(OPERATION, TRANSFER)
    else:
        flag = {"incoming": flags.ADDRESS.value, "mosaic": flags.MOSAIC_ID.value, "unknown": 999}.get(
            case, ADDRESS
        )
        probe.before = restriction_response(
            flag,
            f"{XYM:016X}" if case == "mosaic" else other,
            address=wallet.address if case == "address" else RECIPIENT,
            version=2 if case == "version" else 1,
        )

    with pytest.raises(error, match=reason):
        await check_transfer(wallet, RECIPIENT, True)

    assert probe.queries == [(wallet.address, 0, 0), (RECIPIENT, 0, 0)]
    assert transit.inputs == chain.announced == []
    assert PUT not in chain.requests and "PASS" not in capsys.readouterr().out
    assert prepared.read_bytes() == before


@pytest.mark.parametrize(
    "case,reason",
    [
        ("wrong_code", "FAIL: Unexpected failure code"),
        ("finalized", "FAIL: Unexpected finalization. Funds may have moved"),
        ("late_finalized", "FAIL: Unexpected finalization. Funds may have moved"),
        ("sender_changed", "INCONCLUSIVE: Post-check"),
        ("sender_error", "INCONCLUSIVE: Post-check"),
        ("recipient_changed", "INCONCLUSIVE: Post-check"),
        ("recipient_timeout", "INCONCLUSIVE: Post-check"),
        ("status_error", "INCONCLUSIVE: Status unavailable"),
        ("expired", "INCONCLUSIVE: Status unresolved"),
        ("unknown", None),
    ],
)
async def test_blocked_after_announce(
    wallet, transit, chain, prepared, probe, capsys, monkeypatch, case, reason
):
    before = prepared.read_bytes()
    probe.failure = case
    chain.group = "confirmed" if case in ("finalized", "late_finalized") else "failed"
    if case == "recipient_changed":
        probe.after = restriction_response(ADDRESS, Address(wallet.address).bytes.hex().upper())
    elif case == "recipient_timeout":
        probe.after = httpx.ReadTimeout("private-marker")
    elif case == "unknown":
        chain.timeout = True
    elif case in ("expired", "late_finalized"):
        if case == "expired":
            chain.group = "unconfirmed"
        clock = iter([0, 1, 1800])
        monkeypatch.setattr(e2e_testnet, "time", SimpleNamespace(monotonic=clock.__next__))

    if reason:
        with pytest.raises(Rejected, match=reason):
            await check_transfer(wallet, RECIPIENT, True)
    else:
        await check_transfer(wallet, RECIPIENT, True)

    (tx,) = chain.announced
    tx_hash = str(FACADE.hash_transaction(tx))
    assert len(transit.inputs) == chain.requests.count(PUT) == 1
    assert probe.status_queries == [tx_hash]
    assert tx_hash in probe.before_status and "PASS" not in probe.before_status
    assert ("unknown" if case == "unknown" else "announced") in probe.before_status
    output = capsys.readouterr().out
    assert ("PASS" in output) == (case == "unknown")
    assert "private-marker" not in output + probe.before_status
    expected = [(wallet.address, 0, 0), (RECIPIENT, 0, 0)]
    if case.startswith(("sender", "recipient")) or case == "unknown":
        assert PROHIBITED in output
        expected.append((wallet.address, 1, 1))
        if not case.startswith("sender"):
            expected.append((RECIPIENT, 1, 1))
    assert probe.queries == expected
    assert prepared.read_bytes() == before
